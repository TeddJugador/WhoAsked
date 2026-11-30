"""Credit notes (spec 5.5): reduce what a family owes, for a stated reason.

- References an invoice; has lines (fee item codes and amounts) and a reason. Together, an
  invoice's credit notes never exceed what it invoiced.
- Above the school's manualAdjustmentApprovalThresholdMinor it waits for a finance
  approver who is not its creator (maker-checker); at or below, it applies at once.
- Applying reduces the account balance by the credit: first the referenced invoice's
  outstanding amount, then other open invoices oldest first (the payment allocation
  rule), then account credit. CreditNoteIssued is published (no reason: never in events).
  No cash moves, so there is no ledger posting.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.fees.allocation import OpenInvoice, allocate
from finance.fees.model import ITEM
from finance.outbox import new_event, outbox_put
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

MAX_ATTEMPTS = 5


class CreditNoteError(ValueError):
    def __init__(self, code: str, status: int = 400, detail: str | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail


def notes_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#CREDIT_NOTES"


@dataclass
class CreditNotes:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def create(self, sid: str, body: Any, actor: str) -> tuple[str, str]:  # noqa: ANN401
        if not isinstance(body, dict):
            raise CreditNoteError("INVALID_CREDIT_NOTE")
        student_id, invoice_id = str(body.get("studentId", "")), str(body.get("invoiceId", ""))
        reason, lines = str(body.get("reason", "")).strip(), body.get("lines")
        if not reason:
            raise CreditNoteError("REASON_REQUIRED")
        if not isinstance(lines, list) or not lines:
            raise CreditNoteError("INVALID_CREDIT_NOTE", detail="lines: [{itemCode, amountMinor}]")
        for line in lines:
            amount = line.get("amountMinor") if isinstance(line, dict) else None
            if (
                not isinstance(line, dict)
                or not ITEM.fullmatch(str(line.get("itemCode", "")))
                or isinstance(amount, bool)
                or not isinstance(amount, int)
                or amount <= 0
            ):
                raise CreditNoteError(
                    "INVALID_CREDIT_NOTE",
                    detail="each line: an upper-case itemCode and a positive amountMinor",
                )
        invoice = get(
            self.dynamodb, self.table, account_pk(sid, student_id), f"INVOICE#{invoice_id}"
        )
        if invoice is None:
            raise CreditNoteError("UNKNOWN_INVOICE", 404)
        total = sum(line["amountMinor"] for line in lines)
        if invoice.get("creditedMinor", 0) + total > invoice["amountMinor"]:
            raise CreditNoteError(
                "EXCEEDS_INVOICE", detail="an invoice's credit notes can't exceed what it invoiced"
            )
        threshold = latest_config(self.dynamodb, self.table, sid).get(
            "manualAdjustmentApprovalThresholdMinor", 0
        )
        note_id, now = new_id("CN"), self.now()
        note = {
            "creditNoteId": note_id,
            "studentId": student_id,
            "invoiceId": invoice_id,
            "lines": lines,
            "amountMinor": total,
            "currency": invoice["currency"],
            "reason": reason,
            "noteStatus": "PENDING_APPROVAL",
            "createdBy": actor,
            "createdAt": iso_ms(now),
        }
        self.dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {**key(notes_pk(sid), note_id), **to_item(note)},
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="CREDIT_NOTE_CREATED",
                    target=f"credit-note:{note_id}",
                    before=None,
                    after={"invoiceId": invoice_id, "amountMinor": total},
                    now=now,
                ),
            ]
        )
        if total <= threshold:
            return note_id, self._apply(sid, note_id, approver=None)
        return note_id, "PENDING_APPROVAL"

    def approve(self, sid: str, note_id: str, actor: str) -> str:
        note = get(self.dynamodb, self.table, notes_pk(sid), note_id)
        if note is None:
            raise CreditNoteError("NOT_FOUND", 404)
        if note["noteStatus"] != "PENDING_APPROVAL":
            raise CreditNoteError("WRONG_STATE", 409)
        if actor == note["createdBy"]:
            raise CreditNoteError("SELF_APPROVAL", 403, "a different person must approve")
        return self._apply(sid, note_id, approver=actor)

    def _apply(self, sid: str, note_id: str, approver: str | None) -> str:
        for _ in range(MAX_ATTEMPTS):
            note = get(self.dynamodb, self.table, notes_pk(sid), note_id)
            if note is None or note["noteStatus"] != "PENDING_APPROVAL":
                return str(note["noteStatus"]) if note else "NOT_FOUND"
            try:
                self.dynamodb.transact_write_items(TransactItems=self._items(sid, note, approver))
                return "ISSUED"
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
                # The account or an invoice changed (a payment?), or the invoice's credit
                # limit was reached: re-read; the limit check below decides.
                invoice = (
                    get(
                        self.dynamodb,
                        self.table,
                        account_pk(sid, note["studentId"]),
                        f"INVOICE#{note['invoiceId']}",
                    )
                    or {}
                )
                if invoice.get("creditedMinor", 0) + note["amountMinor"] > invoice.get(
                    "amountMinor", 0
                ):
                    raise CreditNoteError("EXCEEDS_INVOICE", 409) from None
        raise CreditNoteError("CONCURRENT_UPDATES", 409, "the account kept changing; try again")

    def _items(self, sid: str, note: dict[str, Any], approver: str | None) -> list[dict[str, Any]]:
        student_id, note_id, amount = note["studentId"], note["creditNoteId"], note["amountMinor"]
        pk, now = account_pk(sid, student_id), self.now()
        account = get(self.dynamodb, self.table, pk, "META") or {}
        balance = int(account.get("balanceMinor", 0))
        invoices = {i["invoiceId"]: i for i in query_all(self.dynamodb, self.table, pk, "INVOICE#")}
        target = invoices[note["invoiceId"]]
        # The referenced invoice first, then other open invoices oldest first, then credit.
        first = min(amount, target.get("outstandingMinor", 0))
        others = [
            OpenInvoice(i["invoiceId"], i["dueDate"], i["issuedAt"], i["outstandingMinor"])
            for i in invoices.values()
            if i["invoiceId"] != note["invoiceId"] and i.get("outstandingMinor", 0) > 0
        ]
        rest, _credit = allocate(amount - first, others) if amount > first else ([], 0)
        reductions = ([(note["invoiceId"], first)] if first else []) + [
            (a.invoice_id, a.amount_minor) for a in rest
        ]
        items: list[dict[str, Any]] = []
        credited_target = False
        for invoice_id, taken in reductions:
            invoice = invoices[invoice_id]
            left = invoice["outstandingMinor"] - taken
            expression, values = (
                "SET outstandingMinor = :left",
                {":left": left, ":seen": invoice["outstandingMinor"]},
            )
            condition = "outstandingMinor = :seen"
            if invoice_id == note["invoiceId"]:
                expression += ", creditedMinor = if_not_exists(creditedMinor, :zero) + :credit"
                condition += " AND (attribute_not_exists(creditedMinor) OR creditedMinor <= :room)"
                values |= {":zero": 0, ":credit": amount, ":room": invoice["amountMinor"] - amount}
                credited_target = True
            if left == 0:
                expression += ", invoiceStatus = :paid REMOVE GSI1PK, GSI1SK"
                values[":paid"] = "PAID"
            items.append(
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(pk, f"INVOICE#{invoice_id}"),
                        "UpdateExpression": expression,
                        "ConditionExpression": condition,
                        "ExpressionAttributeValues": to_item(values),
                    }
                }
            )
            items.append(
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(pk, f"ALLOCATION#{note_id}#{invoice_id}"),
                            **to_item(
                                {
                                    "creditNoteId": note_id,
                                    "invoiceId": invoice_id,
                                    "amountMinor": taken,
                                    "source": "CREDIT_NOTE",
                                    "createdAt": iso_ms(now),
                                }
                            ),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
        if not credited_target:  # nothing outstanding on it: still record what was credited
            items.append(
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(pk, f"INVOICE#{note['invoiceId']}"),
                        "UpdateExpression": (
                            "SET creditedMinor = if_not_exists(creditedMinor, :zero) + :credit"
                        ),
                        "ConditionExpression": (
                            "attribute_not_exists(creditedMinor) OR creditedMinor <= :room"
                        ),
                        "ExpressionAttributeValues": to_item(
                            {":zero": 0, ":credit": amount, ":room": target["amountMinor"] - amount}
                        ),
                    }
                }
            )
        items.append(
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(pk, "META"),
                    "UpdateExpression": "SET balanceMinor = :new",
                    "ConditionExpression": "balanceMinor = :seen",
                    "ExpressionAttributeValues": to_item(
                        {":new": balance - amount, ":seen": balance}
                    ),
                }
            }
        )
        items.append(
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(notes_pk(sid), note_id),
                    "UpdateExpression": "SET noteStatus = :issued, issuedAt = :now"
                    + (", approvedBy = :by" if approver else ""),
                    "ConditionExpression": "noteStatus = :pending",
                    "ExpressionAttributeValues": to_item(
                        {
                            ":issued": "ISSUED",
                            ":now": iso_ms(now),
                            ":pending": "PENDING_APPROVAL",
                            **({":by": approver} if approver else {}),
                        }
                    ),
                }
            }
        )
        event = new_event(
            "CreditNoteIssued",
            school_id=sid,
            correlation_id=note_id,
            data={
                "creditNoteId": note_id,
                "invoiceId": note["invoiceId"],
                "accountId": account_id(student_id),
                "studentId": student_id,
                "amountCents": amount,
                "currency": note["currency"],
            },
            now=now,
        )
        items.append(outbox_put(self.table, event, now))
        items.append(
            audit_put(
                self.audit_table,
                sid,
                actor=approver or note["createdBy"],
                action="CREDIT_NOTE_ISSUED",
                target=f"credit-note:{note_id}",
                before="PENDING_APPROVAL",
                after="ISSUED",
                now=now,
            )
        )
        return items
