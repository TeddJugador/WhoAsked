"""Payments end to end on moto: record -> posting worker (in-memory ledger) -> allocation;
account credit on the next invoice; statements; the overdue job."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest

from finance.ledger.accounts import chart_of_accounts
from finance.ledger.memory import InMemoryLedger
from finance.ledger.port import Transfer, TransferOutcome
from finance.overdue import OverdueJob
from finance.payments import Payments
from finance.posting_worker import PostingWorker
from finance.postings import Posting, PostingStatus
from finance.store import account_pk, from_item, query_all
from tests.unit.finance.finance_harness import AUDIT_TABLE, FINANCE_TABLE, NOW, FinanceHarness
from tests.unit.finance.test_fees_service import ANN, SID, School

DUE = "2027-03-03"  # NOW + the school's 30 days


@pytest.fixture
def school(fh: FinanceHarness) -> School:
    return School(fh)


class Desk:
    """The school with a ledger and a posting worker wired to allocation."""

    def __init__(self, school: School, ledger: Any = None) -> None:
        self.school = school
        self.ledger = ledger or InMemoryLedger()
        if isinstance(self.ledger, InMemoryLedger):
            for account in chart_of_accounts(SID, ()):
                self.ledger.open_account(account.account_id, account.opening_balance_major)
        self.payments = Payments(school.fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, now=lambda: NOW)
        self.worker = PostingWorker(
            dynamodb=school.fh.dynamodb,
            table_name=FINANCE_TABLE,
            ledger=self.ledger,
            metrics=school.fh.metrics,
            logger=school.fh.logger,
            now=lambda: NOW,
            on_settled=self.payments.on_posting_settled,
        )

    def pay(
        self, amount: int, reference: str = "RCPT-1", method: str = "CASH", student: str = ANN
    ) -> str:
        status, body = self.school.call(
            "POST /fees/payments",
            {
                "studentId": student,
                "method": method,
                "amountMinor": amount,
                "receivedOn": "2027-02-01",
                "externalReference": reference,
            },
        )
        assert status == 202, body
        return str(body["paymentId"])

    def post(self, payment_id: str) -> PostingStatus:
        return self.worker.process(SID, f"{SID}:payment:{payment_id}")

    def payment(self, payment_id: str, student: str = ANN) -> dict[str, Any]:
        return from_item(
            self.school.fh.item(FINANCE_TABLE, account_pk(SID, student), f"PAYMENT#{payment_id}")
        )  # type: ignore[arg-type]

    def invoices(self, student: str = ANN) -> list[dict[str, Any]]:
        return query_all(
            self.school.fh.dynamodb, FINANCE_TABLE, account_pk(SID, student), "INVOICE#"
        )

    def balance(self, student: str = ANN) -> int:
        return int(self.school.account(student)["balanceMinor"])

    def events(self, detail_type: str) -> list[dict[str, Any]]:
        return [
            json.loads(i["detail"]["S"])["data"]
            for i in self.school.fh.outbox()
            if i["detailType"]["S"] == detail_type
        ]

    def invariant(self, student: str = ANN) -> None:
        """Open invoices' outstanding amounts add up to the balance (zero when in credit)."""
        assert sum(i["outstandingMinor"] for i in self.invoices(student)) == max(
            self.balance(student), 0
        )


def _billed(school: School, term: str = "2027-T1") -> str:
    """Ann (Grade 4: R12,000 tuition + R1,000 levy) billed for a term."""
    if not school.call("GET /fees/schedules/{termCode}", path={"termCode": term})[1]["versions"]:
        version = school.publish_fees(term)
    run_id = school.run(term, version)
    school.issue(run_id)
    return run_id


@pytest.fixture
def desk(school: School) -> Desk:
    school.enrol(ANN, "4", "GRD-1")
    _billed(school)
    return Desk(school)


# --- a payment's journey ------------------------------------------------------------------


def test_cash_payment_is_posted_then_allocated(desk: Desk) -> None:
    payment_id = desk.pay(500_000)
    assert desk.payment(payment_id)["paymentStatus"] == "PENDING_LEDGER"
    assert desk.balance() == 1_300_000  # nothing changes until the ledger has it

    assert desk.post(payment_id) is PostingStatus.POSTED
    payment = desk.payment(payment_id)
    assert (payment["paymentStatus"], payment["creditMinor"]) == ("ALLOCATED", 0)
    assert desk.balance() == 800_000
    (invoice,) = desk.invoices()
    assert (invoice["outstandingMinor"], invoice["invoiceStatus"]) == (800_000, "OPEN")
    transaction = desk.ledger.transactions[f"{SID}:payment:{payment_id}"]
    assert (transaction.amount, transaction.source_account, transaction.destination_account) == (
        "5000.00",
        f"{SID}:EXTERNAL",
        f"{SID}:CASH",
    )
    (settled,) = desk.events("PaymentSettled")
    assert settled == {
        "paymentId": payment_id,
        "accountId": f"ACC-{ANN}",
        "studentId": ANN,
        "amountCents": 500_000,
        "currency": "ZAR",
        "method": "CASH",
        "provider": None,
        "providerReference": None,
        "balanceAfterCents": 800_000,
    }
    desk.invariant()


@pytest.mark.parametrize(
    ("method", "account"), [("BANK_DEPOSIT", "BANK:OPERATING"), ("MOBILE_MONEY", "BANK:OPERATING")]
)
def test_bank_and_mobile_money_land_in_the_bank(desk: Desk, method: str, account: str) -> None:
    payment_id = desk.pay(100_000, method=method)
    desk.post(payment_id)
    assert (
        desk.ledger.transactions[f"{SID}:payment:{payment_id}"].destination_account
        == f"{SID}:{account}"
    )


def test_paying_in_full_closes_the_invoice(desk: Desk) -> None:
    desk.post(desk.pay(1_300_000))
    (invoice,) = desk.invoices()
    assert (invoice["outstandingMinor"], invoice["invoiceStatus"]) == (0, "PAID")
    assert "GSI1PK" not in invoice  # out of the overdue index
    desk.invariant()


def test_overpayment_becomes_credit_for_the_next_invoice(desk: Desk) -> None:
    desk.post(desk.pay(1_700_000))  # R4,000 more than term 1
    assert desk.balance() == -400_000
    assert desk.events("PaymentSettled")[0]["balanceAfterCents"] == -400_000
    desk.invariant()

    _billed(desk.school, "2027-T2")  # term 2: R13,000, of which R4,000 is already paid
    term2 = next(i for i in desk.invoices() if i["termCode"] == "2027-T2")
    assert (term2["amountMinor"], term2["outstandingMinor"]) == (1_300_000, 900_000)
    assert desk.balance() == 900_000
    credit = from_item(
        desk.school.fh.item(
            FINANCE_TABLE, account_pk(SID, ANN), f"ALLOCATION#CREDIT#{term2['invoiceId']}"
        )
    )  # type: ignore[arg-type]
    assert (credit["amountMinor"], credit["source"]) == (400_000, "CREDIT")
    desk.invariant()


def test_oldest_invoice_is_paid_first(desk: Desk) -> None:
    _billed(desk.school, "2027-T2")
    desk.post(desk.pay(1_500_000))
    outstanding = {i["termCode"]: i["outstandingMinor"] for i in desk.invoices()}
    assert outstanding == {"2027-T1": 0, "2027-T2": 1_100_000}
    desk.invariant()


# --- the awkward cases --------------------------------------------------------------------


def test_references_are_unique_per_method(desk: Desk) -> None:
    desk.pay(100_000, reference="DEP-77", method="BANK_DEPOSIT")
    status, body = desk.school.call(
        "POST /fees/payments",
        {
            "studentId": ANN,
            "method": "BANK_DEPOSIT",
            "amountMinor": 100_000,
            "receivedOn": "2027-02-01",
            "externalReference": "DEP-77",
        },
    )
    assert (status, body) == (409, {"error": "DUPLICATE_REFERENCE"})
    desk.pay(100_000, reference="DEP-77", method="CASH")  # another method: a different receipt book


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"method": "SALARY_DEDUCTION"}, "INVALID_METHOD"),  # only payroll records these
        ({"amountMinor": 0}, "INVALID_AMOUNT"),
        ({"amountMinor": 12.5}, "INVALID_AMOUNT"),
        ({"receivedOn": "2027-02-02"}, "INVALID_DATE"),  # tomorrow
        ({"externalReference": ""}, "INVALID_REFERENCE"),
        ({"studentId": "STU-2026-99999"}, "UNKNOWN_ACCOUNT"),
    ],
)
def test_payment_validation(desk: Desk, body: dict[str, Any], error: str) -> None:
    payload = {
        "studentId": ANN,
        "method": "CASH",
        "amountMinor": 100,
        "receivedOn": "2027-02-01",
        "externalReference": "R-1",
    } | body
    assert desk.school.call("POST /fees/payments", payload)[1] == {"error": error}


def test_redelivery_allocates_once(desk: Desk) -> None:
    payment_id = desk.pay(500_000)
    desk.post(payment_id)
    desk.post(payment_id)  # the SQS message again
    assert desk.balance() == 800_000
    assert len(desk.events("PaymentSettled")) == 1


def test_a_crash_after_posting_is_finished_by_the_retry(desk: Desk) -> None:
    payment_id = desk.pay(500_000)
    crashing = PostingWorker(
        dynamodb=desk.school.fh.dynamodb,
        table_name=FINANCE_TABLE,
        ledger=desk.ledger,
        metrics=desk.school.fh.metrics,
        logger=desk.school.fh.logger,
        now=lambda: NOW,
        on_settled=lambda p, s: (_ for _ in ()).throw(RuntimeError("crash")),
    )
    with pytest.raises(RuntimeError):
        crashing.process(SID, f"{SID}:payment:{payment_id}")  # posted, then died before allocating
    assert desk.payment(payment_id)["paymentStatus"] == "PENDING_LEDGER"
    desk.post(payment_id)  # SQS redelivers: the posting is already POSTED, allocation completes
    assert desk.payment(payment_id)["paymentStatus"] == "ALLOCATED"
    assert len(desk.ledger.transactions) == 1


def test_a_ledger_rejection_is_recorded(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")

    class Refusing:
        def transfer(self, transfer: Transfer) -> TransferOutcome:
            return TransferOutcome.VALIDATION_FAILED

    desk = Desk(school, Refusing())
    payment_id = desk.pay(500_000)
    assert desk.post(payment_id) is PostingStatus.REJECTED
    payment = desk.payment(payment_id)
    assert (payment["paymentStatus"], payment["rejectionReason"]) == (
        "LEDGER_REJECTED",
        "VALIDATION_FAILED",
    )
    assert desk.events("PaymentSettled") == []
    assert desk.balance() == 0


def test_concurrent_allocations_both_count(desk: Desk) -> None:
    """Payment B allocates between payment A's read and A's write: A must retry."""
    first, second = desk.pay(300_000, "R-A"), desk.pay(200_000, "R-B")
    desk.post(second)  # nothing races yet: B posts (balance 1,100,000)
    client = desk.school.fh.dynamodb
    original = client.transact_write_items
    raced = {"done": False}

    def racing(**kwargs: Any) -> Any:
        if not raced["done"] and any(
            "ALLOCATION#" in json.dumps(i) for i in kwargs["TransactItems"]
        ):
            raced["done"] = True
            desk.school.fh.dynamodb.update_item(  # someone else's payment lands first
                TableName=FINANCE_TABLE,
                Key={"PK": {"S": account_pk(SID, ANN)}, "SK": {"S": "META"}},
                UpdateExpression="SET balanceMinor = :b",
                ExpressionAttributeValues={":b": {"N": "1100001"}},
            )
        return original(**kwargs)

    client.transact_write_items = racing
    try:
        desk.post(first)
    finally:
        client.transact_write_items = original
    assert raced["done"]
    assert desk.balance() == 1_100_001 - 300_000  # A re-read and applied on top, nothing lost


# --- statements ---------------------------------------------------------------------------


def test_statement(desk: Desk) -> None:
    desk.post(desk.pay(500_000))
    status, body = desk.school.call(
        "GET /fees/accounts/{studentId}/statement", path={"studentId": ANN}
    )
    assert status == 200
    assert (body["balanceMinor"], body["creditMinor"], body["final"]) == (800_000, 0, False)
    assert [e["type"] for e in body["entries"]] == ["INVOICE", "PAYMENT", "ALLOCATION"]
    assert (
        desk.school.call(
            "GET /fees/accounts/{studentId}/statement",
            path={"studentId": ANN},
            groups="[finance_approver]",
        )[0]
        == 200
    )
    assert (
        desk.school.call(
            "GET /fees/accounts/{studentId}/statement", path={"studentId": ANN}, groups="[parent]"
        )[0]
        == 403
    )
    assert (
        desk.school.call(
            "GET /fees/accounts/{studentId}/statement", path={"studentId": ANN}, school="SCH-002"
        )[0]
        == 404
    )


def test_a_withdrawn_students_statement_is_final(desk: Desk) -> None:
    desk.school.event(
        "StudentWithdrawn",
        {"studentId": ANN, "effectiveDate": "2027-03-31", "reasonCode": "TRANSFER"},
    )
    body = desk.school.call("GET /fees/accounts/{studentId}/statement", path={"studentId": ANN})[1]
    assert (body["final"], body["balanceMinor"]) == (True, 1_300_000)


def test_recording_is_audited(desk: Desk) -> None:
    desk.pay(500_000)
    assert "PAYMENT_RECORDED" in {from_item(a)["action"] for a in desk.school.fh.scan(AUDIT_TABLE)}


# --- overdue reminders --------------------------------------------------------------------


def _job(school: School, days_after_due: int) -> OverdueJob:
    """The overdue job as it runs ``days_after_due`` days after the invoices' due date."""
    when = datetime.combine(
        date.fromisoformat(DUE) + timedelta(days=days_after_due), time(5, 0), UTC
    )
    return OverdueJob(school.fh.dynamodb, FINANCE_TABLE, now=lambda: when)


def test_reminders_only_on_the_configured_days(desk: Desk) -> None:
    for days in (6, 7, 8, 14, 30):
        _job(desk.school, days).run()
    assert sorted(e["daysOverdue"] for e in desk.events("InvoiceOverdue")) == [
        7,
        14,
        30,
    ]  # [7, 14, 30] configured
    first = next(e for e in desk.events("InvoiceOverdue") if e["daysOverdue"] == 7)
    assert set(first) == {
        "invoiceId",
        "accountId",
        "studentId",
        "outstandingCents",
        "currency",
        "daysOverdue",
    }
    assert first["outstandingCents"] == 1_300_000


def test_reminders_are_sent_once(desk: Desk) -> None:
    assert _job(desk.school, 7).run() == {"remindersSent": 1}
    assert _job(desk.school, 7).run() == {"remindersSent": 0}


def test_paid_invoices_are_never_reminded(desk: Desk) -> None:
    desk.post(desk.pay(1_300_000))
    assert _job(desk.school, 7).run() == {"remindersSent": 0}


def test_part_paid_invoices_are_reminded_of_what_is_left(desk: Desk) -> None:
    desk.post(desk.pay(500_000))
    _job(desk.school, 7).run()
    assert desk.events("InvoiceOverdue")[0]["outstandingCents"] == 800_000


def test_unused_posting_context_is_harmless() -> None:
    plain = Posting(
        school_id=SID,
        posting_id=f"{SID}:other-income:I1",
        amount_minor=1,
        currency="ZAR",
        source=f"{SID}:EXTERNAL",
        destination=f"{SID}:CASH",
    )
    assert (
        Payments(None, FINANCE_TABLE, AUDIT_TABLE).on_posting_settled(plain, PostingStatus.POSTED)
        == "not-a-payment"
    )
