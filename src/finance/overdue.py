"""The overdue job (spec 5.7), daily.

For every school: unpaid invoices come from the OpenInvoicesByDueDate index (an invoice
leaves it when its outstanding amount reaches zero, so paid ones are never seen).
InvoiceOverdue is published only when the days past due EQUAL one of the school's
overdueReminderDays. Each reminder writes a marker (invoice + threshold) in the same
transaction as its outbox event, so a re-run never sends one twice.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.outbox import new_event, outbox_put
from finance.store import DynamoClient, from_item, key, latest_config, query_all, to_item

OPEN_INVOICES_INDEX = "OpenInvoicesByDueDate"


@dataclass
class OverdueJob:
    dynamodb: DynamoClient
    table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def run(self) -> dict[str, int]:
        sent = 0
        for school in query_all(self.dynamodb, self.table, "SCHOOLS"):
            sent += self.run_school(school["SK"])
        return {"remindersSent": sent}

    def _open_invoices(self, sid: str, due_before: str) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "TableName": self.table,
            "IndexName": OPEN_INVOICES_INDEX,
            "KeyConditionExpression": "GSI1PK = :pk AND GSI1SK < :before",
            "ExpressionAttributeValues": to_item(
                {":pk": f"SCHOOL#{sid}#OPEN_INVOICES", ":before": due_before}
            ),
        }
        items: list[dict[str, Any]] = []
        while True:
            page = self.dynamodb.query(**kwargs)
            items.extend(from_item(i) for i in page["Items"])
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def run_school(self, sid: str) -> int:
        config = latest_config(self.dynamodb, self.table, sid)
        thresholds = {int(d) for d in config["overdueReminderDays"]}
        now = self.now()
        today = now.date()
        sent = 0
        for invoice in self._open_invoices(sid, today.isoformat()):
            if invoice.get("outstandingMinor", 0) <= 0:
                continue  # fully covered: never reminded
            days = (today - date.fromisoformat(invoice["dueDate"])).days
            if days not in thresholds:
                continue
            event = new_event(
                "InvoiceOverdue",
                school_id=sid,
                correlation_id=invoice["invoiceId"],
                data={
                    "invoiceId": invoice["invoiceId"],
                    "accountId": invoice["accountId"],
                    "studentId": invoice["studentId"],
                    "outstandingCents": invoice["outstandingMinor"],
                    "currency": invoice["currency"],
                    "daysOverdue": days,
                },
                now=now,
            )
            try:
                self.dynamodb.transact_write_items(
                    TransactItems=[
                        {
                            "Put": {
                                "TableName": self.table,
                                "Item": key(
                                    f"SCHOOL#{sid}#OVERDUE", f"{invoice['invoiceId']}#{days}"
                                ),
                                # Once per invoice and threshold.
                                "ConditionExpression": "attribute_not_exists(PK)",
                            }
                        },
                        outbox_put(self.table, event, now),
                    ]
                )
                sent += 1
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
        return sent
