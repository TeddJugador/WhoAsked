"""Reconciliation against a ledger with FinancialLedgerAPI's real item shapes; credit notes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from finance.ledger.money import to_major
from finance.ledger.port import Transfer, TransferOutcome
from finance.payments import Payments
from finance.posting_worker import PostingWorker
from finance.reconciliation import Reconciler
from finance.store import account_pk, from_item, query_all, to_item
from tests.unit.finance.finance_harness import (
    AUDIT_TABLE,
    FINANCE_TABLE,
    LEDGER_TABLE,
    NOW,
    FinanceHarness,
)
from tests.unit.finance.test_fees_service import ANN, SID, School


class MotoLedger:
    """Applies transfers exactly as FinancialLedgerAPI's ingestion Lambda does: an EVENT#
    item indexed by GSI1 (STATUS#COMPLETED / TS#<epoch>) and conditional balance updates."""

    def __init__(self, fh: FinanceHarness, clock: list[datetime]) -> None:
        self.fh, self.clock = fh, clock

    def transfer(self, transfer: Transfer) -> TransferOutcome:
        if self.fh.item(
            LEDGER_TABLE, f"EVENT#{transfer.posting_id}", f"EVENT#{transfer.posting_id}"
        ):
            return TransferOutcome.ALREADY_APPLIED
        amount = to_major(transfer.amount_minor, transfer.currency)
        timestamp = int(self.clock[0].timestamp())
        self.fh.dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": LEDGER_TABLE,
                        "Item": {
                            "PK": {"S": f"EVENT#{transfer.posting_id}"},
                            "SK": {"S": f"EVENT#{transfer.posting_id}"},
                            "GSI1PK": {"S": "STATUS#COMPLETED"},
                            "GSI1SK": {"S": f"TS#{timestamp}"},
                            "status": {"S": "COMPLETED"},
                            "timestamp": {"N": str(timestamp)},
                            "amount": {"N": amount},
                            "currency": {"S": transfer.currency},
                            "source_account": {"S": transfer.source},
                            "destination_account": {"S": transfer.destination},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": LEDGER_TABLE,
                        "Key": {"PK": {"S": f"ACCOUNT#{transfer.source}"}, "SK": {"S": "METADATA"}},
                        "UpdateExpression": "SET balance = balance - :a",
                        "ConditionExpression": "balance >= :a",
                        "ExpressionAttributeValues": {":a": {"N": amount}},
                    }
                },
                {
                    "Update": {
                        "TableName": LEDGER_TABLE,
                        "Key": {
                            "PK": {"S": f"ACCOUNT#{transfer.destination}"},
                            "SK": {"S": "METADATA"},
                        },
                        "UpdateExpression": "SET balance = balance + :a",
                        "ExpressionAttributeValues": {":a": {"N": amount}},
                    }
                },
            ]
        )
        return TransferOutcome.APPLIED


class Books:
    def __init__(self, fh: FinanceHarness) -> None:
        self.school = School(fh)  # onboards SCH-001: its ledger accounts exist in the moto ledger
        self.fh = fh
        self.clock = [NOW]
        self.ledger = MotoLedger(fh, self.clock)
        payments = Payments(fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, now=lambda: self.clock[0])
        self.worker = PostingWorker(
            dynamodb=fh.dynamodb,
            table_name=FINANCE_TABLE,
            ledger=self.ledger,
            metrics=fh.metrics,
            logger=fh.logger,
            now=lambda: self.clock[0],
            on_settled=payments.on_posting_settled,
        )
        self.reports: dict[str, Any] = {}
        self.reconciler = Reconciler(
            fh.dynamodb,
            FINANCE_TABLE,
            LEDGER_TABLE,
            lambda k, body: self.reports.__setitem__(k, json.loads(body)),
            fh.metrics,
            now=lambda: self.clock[0],
        )
        self.school.enrol(ANN, "4", "GRD-1")

    def cash(self, amount: int, ref: str) -> str:
        status, body = self.school.call(
            "POST /fees/payments",
            {
                "studentId": ANN,
                "method": "CASH",
                "amountMinor": amount,
                "receivedOn": "2027-02-01",
                "externalReference": ref,
            },
        )
        assert status == 202, body
        self.worker.process(SID, f"{SID}:payment:{body['paymentId']}")
        return f"{SID}:payment:{body['paymentId']}"

    def reconcile(self, day: str = "2027-02-01") -> dict[str, Any]:
        self.reconciler.reconcile(SID, datetime.fromisoformat(day).date())
        return self.reports[f"reconciliation/{SID}/{day}.json"]  # type: ignore[no-any-return]


@pytest.fixture
def books(fh: FinanceHarness) -> Books:
    return Books(fh)


# --- reconciliation -----------------------------------------------------------------------


def test_a_clean_day_has_no_mismatches(books: Books) -> None:
    books.cash(500_000, "R-1")
    report = books.reconcile()
    assert (report["mismatches"], report["checked_postings"]) == (0, 1)
    assert ("ReconciliationMismatch", {}) not in books.fh.metrics.counts


def test_money_moved_in_the_ledger_directly_is_caught(books: Books) -> None:
    books.cash(500_000, "R-1")
    rogue = Transfer(f"{SID}:other-income:ROGUE", 100_000, "ZAR", f"{SID}:EXTERNAL", f"{SID}:CASH")
    books.ledger.transfer(rogue)  # someone used the ledger API without this service
    report = books.reconcile()
    assert report["missing_here"] == [rogue.posting_id]
    assert {b["account"] for b in report["balances"]} == {f"{SID}:EXTERNAL", f"{SID}:CASH"}
    assert ("ReconciliationMismatch", {}) in books.fh.metrics.counts


def test_a_posting_the_ledger_never_got_is_caught(books: Books) -> None:
    posting_id = books.cash(500_000, "R-1")
    books.fh.dynamodb.delete_item(
        TableName=LEDGER_TABLE,
        Key=to_item({"PK": f"EVENT#{posting_id}", "SK": f"EVENT#{posting_id}"}),
    )
    report = books.reconcile()
    assert report["missing_in_ledger"] == [posting_id]


def test_a_different_amount_is_caught(books: Books) -> None:
    posting_id = books.cash(500_000, "R-1")
    books.fh.dynamodb.update_item(
        TableName=LEDGER_TABLE,
        Key=to_item({"PK": f"EVENT#{posting_id}", "SK": f"EVENT#{posting_id}"}),
        UpdateExpression="SET amount = :a",
        ExpressionAttributeValues={":a": {"N": "4999.99"}},
    )
    (different,) = books.reconcile()["different"]
    assert (different["ours"]["amount_minor"], different["ledger"]["amount_minor"]) == (
        500_000,
        499_999,
    )


def test_the_midnight_straddle_is_not_a_mismatch(books: Books) -> None:
    books.clock[0] = datetime(2027, 2, 1, 23, 59, 59, tzinfo=UTC)
    posting_id = books.cash(500_000, "R-1")
    books.fh.dynamodb.update_item(  # the ledger applied it a few seconds later: the next day
        TableName=LEDGER_TABLE,
        Key=to_item({"PK": f"EVENT#{posting_id}", "SK": f"EVENT#{posting_id}"}),
        UpdateExpression="SET GSI1SK = :t, #ts = :n",
        ExpressionAttributeNames={"#ts": "timestamp"},
        ExpressionAttributeValues={
            ":t": {"S": f"TS#{int(datetime(2027, 2, 2, 0, 0, 3, tzinfo=UTC).timestamp())}"},
            ":n": {"N": "0"},
        },
    )
    assert books.reconcile("2027-02-01")["mismatches"] == 0
    assert books.reconcile("2027-02-02")["mismatches"] == 0


def test_other_schools_transactions_are_ignored(books: Books) -> None:
    books.cash(500_000, "R-1")
    for account in ("SCH-002:EXTERNAL", "SCH-002:CASH"):
        books.fh.dynamodb.put_item(
            TableName=LEDGER_TABLE,
            Item={
                "PK": {"S": f"ACCOUNT#{account}"},
                "SK": {"S": "METADATA"},
                "balance": {"N": "1000"},
            },
        )
    books.ledger.transfer(
        Transfer("SCH-002:other-income:X", 100, "ZAR", "SCH-002:EXTERNAL", "SCH-002:CASH")
    )
    assert books.reconcile()["mismatches"] == 0


def test_every_onboarded_school_is_reconciled_daily(books: Books) -> None:
    books.cash(500_000, "R-1")
    books.clock[0] = NOW + timedelta(days=1)
    assert books.reconciler.run() == {"mismatches": 0}
    assert f"reconciliation/{SID}/2027-02-01.json" in books.reports


# --- credit notes -------------------------------------------------------------------------


def _billed(books: Books, term: str = "2027-T1") -> str:
    school = books.school
    versions = school.call("GET /fees/schedules/{termCode}", path={"termCode": term})[1]["versions"]
    version = school.publish_fees(term) if not versions else versions[-1]["version"]
    school.issue(school.run(term, version))
    return next(
        i["invoiceId"]
        for i in query_all(books.fh.dynamodb, FINANCE_TABLE, account_pk(SID, ANN), "INVOICE#")
        if i["termCode"] == term
    )


def _invariant(books: Books) -> None:
    invoices = query_all(books.fh.dynamodb, FINANCE_TABLE, account_pk(SID, ANN), "INVOICE#")
    assert sum(i["outstandingMinor"] for i in invoices) == max(
        books.school.account(ANN)["balanceMinor"], 0
    )


def _note(books: Books, invoice_id: str, amount: int, sub: str = "USR-bursar-1") -> tuple[int, Any]:
    return books.school.call(
        "POST /fees/credit-notes",
        {
            "studentId": ANN,
            "invoiceId": invoice_id,
            "reason": "sibling enrolled late",
            "lines": [{"itemCode": "TUITION", "amountMinor": amount}],
        },
        sub=sub,
    )


def test_credit_notes_need_another_persons_approval_by_default(books: Books) -> None:
    invoice_id = _billed(books)
    status, body = _note(books, invoice_id, 200_000)
    assert (status, body["status"]) == (
        201,
        "PENDING_APPROVAL",
    )  # threshold 0: everything is approved
    assert books.school.account(ANN)["balanceMinor"] == 1_300_000
    route = "POST /fees/credit-notes/{creditNoteId}/approve"
    assert (
        books.school.call(
            route, path={"creditNoteId": body["creditNoteId"]}, groups="[finance_approver]"
        )[1]["error"]
        == "SELF_APPROVAL"
    )
    assert (
        books.school.call(
            route,
            path={"creditNoteId": body["creditNoteId"]},
            groups="[finance_approver]",
            sub="USR-approver-1",
        )[1]["status"]
        == "ISSUED"
    )
    assert books.school.account(ANN)["balanceMinor"] == 1_100_000
    (issued,) = [
        json.loads(i["detail"]["S"])["data"]
        for i in books.fh.outbox()
        if i["detailType"]["S"] == "CreditNoteIssued"
    ]
    assert issued == {
        "creditNoteId": body["creditNoteId"],
        "invoiceId": invoice_id,
        "accountId": f"ACC-{ANN}",
        "studentId": ANN,
        "amountCents": 200_000,
        "currency": "ZAR",
    }
    _invariant(books)


def test_small_credit_notes_apply_at_once_under_a_threshold(books: Books) -> None:
    config = from_item(books.fh.item(FINANCE_TABLE, f"SCHOOL#{SID}", "CONFIG#v1"))  # type: ignore[arg-type]
    books.fh.dynamodb.put_item(
        TableName=FINANCE_TABLE,
        Item=to_item(
            config
            | {"SK": "CONFIG#v2", "version": 2, "manualAdjustmentApprovalThresholdMinor": 50_000}
        ),
    )
    invoice_id = _billed(books)
    assert _note(books, invoice_id, 50_000)[1]["status"] == "ISSUED"
    assert _note(books, invoice_id, 50_001)[1]["status"] == "PENDING_APPROVAL"


def test_never_more_than_was_invoiced(books: Books) -> None:
    invoice_id = _billed(books)
    assert _note(books, invoice_id, 1_300_001)[1]["error"] == "EXCEEDS_INVOICE"
    note = _note(books, invoice_id, 1_000_000)[1]
    books.school.call(
        "POST /fees/credit-notes/{creditNoteId}/approve",
        path={"creditNoteId": note["creditNoteId"]},
        groups="[finance_approver]",
        sub="USR-approver-1",
    )
    assert _note(books, invoice_id, 300_001)[1]["error"] == "EXCEEDS_INVOICE"  # cumulative


def test_crediting_a_paid_invoice_reduces_other_invoices_then_becomes_credit(books: Books) -> None:
    term1 = _billed(books)
    books.cash(1_300_000, "R-T1")  # term 1 paid in full
    _billed(books, "2027-T2")  # term 2 open: R13,000
    note = _note(books, term1, 300_000)[1]
    books.school.call(
        "POST /fees/credit-notes/{creditNoteId}/approve",
        path={"creditNoteId": note["creditNoteId"]},
        groups="[finance_approver]",
        sub="USR-approver-1",
    )
    outstanding = {
        i["termCode"]: i["outstandingMinor"]
        for i in query_all(books.fh.dynamodb, FINANCE_TABLE, account_pk(SID, ANN), "INVOICE#")
    }
    assert outstanding == {"2027-T1": 0, "2027-T2": 1_000_000}
    _invariant(books)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"reason": " "}, "REASON_REQUIRED"),
        ({"lines": []}, "INVALID_CREDIT_NOTE"),
        ({"lines": [{"itemCode": "tuition", "amountMinor": 5}]}, "INVALID_CREDIT_NOTE"),
        ({"invoiceId": "INV-NOPE"}, "UNKNOWN_INVOICE"),
    ],
)
def test_credit_note_validation(books: Books, body: dict[str, Any], error: str) -> None:
    invoice_id = _billed(books)
    payload = {
        "studentId": ANN,
        "invoiceId": invoice_id,
        "reason": "r",
        "lines": [{"itemCode": "TUITION", "amountMinor": 5}],
    } | body
    assert books.school.call("POST /fees/credit-notes", payload)[1]["error"] == error


def test_parents_cannot_issue_credit_notes(books: Books) -> None:
    assert books.school.call("POST /fees/credit-notes", {}, groups="[parent]")[0] == 403


def test_credit_notes_dont_touch_the_ledger(books: Books) -> None:
    invoice_id = _billed(books)
    note = _note(books, invoice_id, 100_000)[1]
    books.school.call(
        "POST /fees/credit-notes/{creditNoteId}/approve",
        path={"creditNoteId": note["creditNoteId"]},
        groups="[finance_approver]",
        sub="USR-approver-1",
    )
    assert not any(
        i.get("itemType", {}).get("S") == "POSTING" for i in books.fh.scan(FINANCE_TABLE)
    )
    assert (
        Decimal(
            str(
                from_item(books.fh.item(LEDGER_TABLE, f"ACCOUNT#{SID}:CASH", "METADATA"))["balance"]
            )
        )
        == 0
    )  # type: ignore[arg-type]
