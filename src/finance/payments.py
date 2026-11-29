"""Payments (spec 5.6): recorded -> posted to the ledger -> allocated.

- Manual payments (cash, bank deposit, mobile money) are recorded by a bursar with an
  external reference, unique per (method, reference) in the school. Recording writes the
  payment (PENDING_LEDGER), the uniqueness marker, its ledger posting and an audit record
  in one transaction.
- When the posting is POSTED, the posting worker hands the payment back here: it is
  allocated to the oldest outstanding invoices, the account balance drops, and
  PaymentSettled is published, all in one transaction (ALLOCATED). Every balance and
  invoice update is conditional on the value read, so concurrent allocations can't
  overwrite each other; the loser re-reads and retries.
- The account balance is signed: invoices minus payments. Negative is credit, which the
  next invoice uses automatically (billing_runs.py).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.fees.allocation import OpenInvoice, allocate
from finance.ledger.accounts import bank_operating, cash, external
from finance.outbox import new_event, outbox_put
from finance.postings import Posting, PostingStatus, new_posting_put, payment_posting_id
from finance.store import (
    DynamoClient,
    account_id,
    account_pk,
    audit_put,
    get,
    key,
    latest_config,
    new_id,
    query_all,
    to_item,
)

# Where each manually recorded method's money lands (spec 7.2's posting rules).
MANUAL_METHODS: dict[str, Callable[[str], str]] = {
    "CASH": cash,
    "BANK_DEPOSIT": bank_operating,
    "MOBILE_MONEY": bank_operating,
}
REFERENCE = re.compile(r"^[A-Za-z0-9 ._/-]{1,64}$")
MAX_ATTEMPTS = 5


class PaymentError(ValueError):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code, self.status = code, status


class ConcurrentUpdateError(RuntimeError):
    """Another allocation changed the account first, five times running: retry later."""


@dataclass
class Payments:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    # --- recording ----------------------------------------------------------------------

    def record_manual(
        self,
        sid: str,
        student_id: str,
        *,
        method: str,
        amount_minor: int,
        received_on: str,
        external_reference: str,
        actor: str,
    ) -> str:
        if method not in MANUAL_METHODS:
            raise PaymentError("INVALID_METHOD")
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise PaymentError("INVALID_AMOUNT")
        if not isinstance(external_reference, str) or not REFERENCE.fullmatch(external_reference):
            raise PaymentError("INVALID_REFERENCE")
        try:
            received = date.fromisoformat(received_on)
        except (TypeError, ValueError):
            raise PaymentError("INVALID_DATE") from None
        now = self.now()
        if received > now.date():
            raise PaymentError("INVALID_DATE")
        if get(self.dynamodb, self.table, account_pk(sid, student_id), "META") is None:
            raise PaymentError("UNKNOWN_ACCOUNT", 404)
        currency = latest_config(self.dynamodb, self.table, sid)["currency"]
        payment_id = new_id("PAY")
        posting = Posting(
            school_id=sid,
            posting_id=payment_posting_id(sid, payment_id),
            amount_minor=amount_minor,
            currency=currency,
            source=external(sid),
            destination=MANUAL_METHODS[method](sid),
            payment_id=payment_id,
            student_id=student_id,
        )
        payment = {
            "paymentId": payment_id,
            "studentId": student_id,
            "method": method,
            "amountMinor": amount_minor,
            "currency": currency,
            "receivedOn": received.isoformat(),
            "externalReference": external_reference,
            "paymentStatus": "PENDING_LEDGER",
            "postingId": posting.posting_id,
            "recordedBy": actor,
            "recordedAt": iso_ms(now),
        }
        items = [
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {
                        **key(f"SCHOOL#{sid}#PAYMENT_REFS", f"{method}#{external_reference}"),
                        **to_item({"paymentId": payment_id}),
                    },
                    # (method, reference) is unique per school.
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {
                        **key(account_pk(sid, student_id), f"PAYMENT#{payment_id}"),
                        **to_item(payment),
                    },
                }
            },
            new_posting_put(self.table, posting, now),
            audit_put(
                self.audit_table,
                sid,
                actor=actor,
                action="PAYMENT_RECORDED",
                target=f"payment:{payment_id}",
                before=None,
                after=payment,
                now=now,
            ),
        ]
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise PaymentError("DUPLICATE_REFERENCE", 409) from None
            raise
        return payment_id

    # --- after the ledger: allocation ---------------------------------------------------

    def on_posting_settled(self, posting: Posting, status: PostingStatus) -> str:
        """Idempotent: called on every delivery of the posting's message."""
        if posting.payment_id is None or posting.student_id is None:
            return "not-a-payment"
        return self._settle(
            posting.school_id, posting.student_id, posting.payment_id, status, posting
        )

    def allocate_without_ledger(self, sid: str, student_id: str, payment_id: str) -> str:
        """A salary deduction moves no cash, so there is no posting: allocate at once."""
        return self._settle(sid, student_id, payment_id, PostingStatus.POSTED, None)

    def _settle(
        self,
        sid: str,
        student_id: str,
        payment_id: str,
        status: PostingStatus,
        posting: Posting | None,
    ) -> str:
        for _ in range(MAX_ATTEMPTS):
            payment = get(
                self.dynamodb, self.table, account_pk(sid, student_id), f"PAYMENT#{payment_id}"
            )
            if payment is None:
                raise LookupError(f"payment {payment_id} is missing")
            if payment["paymentStatus"] != "PENDING_LEDGER":
                return str(payment["paymentStatus"])  # already handled
            if status is PostingStatus.POSTED:
                items = self._allocation(sid, payment)
            else:
                assert posting is not None  # rejections only come from the ledger
                items = self._rejection(sid, payment, posting)
            try:
                self.dynamodb.transact_write_items(TransactItems=items)
                return "ALLOCATED" if status is PostingStatus.POSTED else "LEDGER_REJECTED"
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
                # A concurrent change (another payment, an invoice): re-read and retry.
        raise ConcurrentUpdateError(payment_id)

    def _rejection(
        self, sid: str, payment: dict[str, Any], posting: Posting
    ) -> list[dict[str, Any]]:
        return [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(
                        account_pk(sid, payment["studentId"]), f"PAYMENT#{payment['paymentId']}"
                    ),
                    "UpdateExpression": "SET paymentStatus = :rejected, rejectionReason = :reason",
                    "ConditionExpression": "paymentStatus = :pending",
                    "ExpressionAttributeValues": to_item(
                        {
                            ":rejected": "LEDGER_REJECTED",
                            ":reason": posting.reason_code or "REJECTED",
                            ":pending": "PENDING_LEDGER",
                        }
                    ),
                }
            }
        ]

    def _allocation(self, sid: str, payment: dict[str, Any]) -> list[dict[str, Any]]:
        student_id, payment_id, amount = (
            payment["studentId"],
            payment["paymentId"],
            payment["amountMinor"],
        )
        pk = account_pk(sid, student_id)
        account = get(self.dynamodb, self.table, pk, "META") or {}
        balance = int(account.get("balanceMinor", 0))
        invoices = [
            i
            for i in query_all(self.dynamodb, self.table, pk, "INVOICE#")
            if i.get("outstandingMinor", 0) > 0
        ]
        allocations, credit = allocate(
            amount,
            [
                OpenInvoice(i["invoiceId"], i["dueDate"], i["issuedAt"], i["outstandingMinor"])
                for i in invoices
            ],
        )
        now = self.now()
        stamp = iso_ms(now)
        by_id = {i["invoiceId"]: i for i in invoices}
        items: list[dict[str, Any]] = []
        for allocation in allocations:
            invoice = by_id[allocation.invoice_id]
            left = invoice["outstandingMinor"] - allocation.amount_minor
            expression = "SET outstandingMinor = :left"
            values: dict[str, Any] = {":left": left, ":seen": invoice["outstandingMinor"]}
            if left == 0:
                expression += (
                    ", invoiceStatus = :paid REMOVE GSI1PK, GSI1SK"  # out of the overdue index
                )
                values[":paid"] = "PAID"
            items.append(
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(pk, f"INVOICE#{allocation.invoice_id}"),
                        "UpdateExpression": expression,
                        "ConditionExpression": "outstandingMinor = :seen",
                        "ExpressionAttributeValues": to_item(values),
                    }
                }
            )
            items.append(
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(pk, f"ALLOCATION#{payment_id}#{allocation.invoice_id}"),
                            **to_item(
                                {
                                    "paymentId": payment_id,
                                    "invoiceId": allocation.invoice_id,
                                    "amountMinor": allocation.amount_minor,
                                    "source": "PAYMENT",
                                    "createdAt": stamp,
                                }
                            ),
                        },
                        # Allocations are never edited.
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
        new_balance = balance - amount
        items.append(
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(pk, "META"),
                    "UpdateExpression": "SET balanceMinor = :new",
                    "ConditionExpression": "balanceMinor = :seen",
                    "ExpressionAttributeValues": to_item({":new": new_balance, ":seen": balance}),
                }
            }
        )
        items.append(
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(pk, f"PAYMENT#{payment_id}"),
                    "UpdateExpression": (
                        "SET paymentStatus = :allocated, allocatedAt = :now, creditMinor = :credit"
                    ),
                    "ConditionExpression": "paymentStatus = :pending",
                    "ExpressionAttributeValues": to_item(
                        {
                            ":allocated": "ALLOCATED",
                            ":now": stamp,
                            ":credit": credit,
                            ":pending": "PENDING_LEDGER",
                        }
                    ),
                }
            }
        )
        event = new_event(
            "PaymentSettled",
            school_id=sid,
            correlation_id=payment_id,
            data={
                "paymentId": payment_id,
                "accountId": account_id(student_id),
                "studentId": student_id,
                "amountCents": amount,
                "currency": payment["currency"],
                "method": payment["method"],
                "provider": payment.get("provider"),
                "providerReference": payment.get("providerReference"),
                "balanceAfterCents": new_balance,
            },
            now=now,
        )
        items.append(outbox_put(self.table, event, now))
        return items
