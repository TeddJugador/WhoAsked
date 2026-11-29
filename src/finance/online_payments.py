"""Online payments (spec 5.6 and 6): start -> provider checkout -> verified -> ledger.

- Start: a parent who may act for the student asks to pay. The payment is written
  PENDING_PROVIDER before the provider is called (so a webhook can always find it), with
  a pending marker the sweep uses. The amount can't exceed what's owed unless the school
  allows prepayment. Returns the provider's checkout URL.
- Settle: only on a server-side verification (from the webhook, the status route or the
  sweep), never because the browser said so. The verified amount AND currency must
  match exactly; otherwise the payment is DISPUTED (alarmed). On success the payment
  becomes PENDING_LEDGER with its posting (EXTERNAL -> PROVIDER:<name>) in the same
  transaction; allocation follows the ledger, as for manual payments.
- Fail: the provider sends no failed-charge webhook, so "failed" (and "abandoned" after
  ABANDONED_AFTER: a parent can still return to checkout) is found by verifying: the
  payment becomes FAILED and PaymentFailed is published.
Every transition is conditional on PENDING_PROVIDER, so duplicates change nothing.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.ledger.accounts import external, provider
from finance.metrics import MetricsSink
from finance.outbox import new_event, outbox_put
from finance.payments import PaymentError
from finance.postings import Posting, new_posting_put, payment_posting_id
from finance.providers.paystack import ProviderUnavailableError, VerifiedTransaction
from finance.store import (
    DynamoClient,
    account_id,
    account_pk,
    audit_put,
    from_item,
    get,
    key,
    latest_config,
    new_id,
    query_all,
    to_item,
)

PENDING_PK = "ONLINE_PAYMENTS_PENDING"
PAYMENTS_BY_REFERENCE_INDEX = "PaymentsByProviderReference"
ABANDONED_AFTER = timedelta(hours=24)
SWEEP_AFTER = timedelta(hours=1)
FAILED_STATUSES = frozenset({"failed", "reversed"})


class Provider(Protocol):
    def initialize(
        self,
        *,
        email: str,
        amount_minor: int,
        currency: str,
        reference: str,
        callback_url: str | None,
        metadata: dict[str, str],
    ) -> str: ...

    def verify(self, reference: str) -> VerifiedTransaction: ...


@dataclass
class OnlinePayments:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    provider_client: Callable[[], Provider]
    metrics: MetricsSink
    callback_url: str | None = None
    provider_name: str = "PAYSTACK"  # the adapter this deployment wires in
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    # --- start ------------------------------------------------------------------------

    def start(
        self, sid: str, student_id: str, *, actor: str, email: str | None, amount_minor: object
    ) -> tuple[str, str]:
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise PaymentError("INVALID_AMOUNT")
        if not email:
            raise PaymentError("EMAIL_REQUIRED")  # the provider needs one for its receipt
        config = latest_config(self.dynamodb, self.table, sid)
        if self.provider_name not in config.get("paymentProviders", []):
            raise PaymentError("ONLINE_PAYMENTS_NOT_ENABLED", 409)
        account = get(self.dynamodb, self.table, account_pk(sid, student_id), "META")
        if account is None:
            raise PaymentError("UNKNOWN_ACCOUNT", 404)
        owed = max(int(account.get("balanceMinor", 0)), 0)
        if amount_minor > owed and not config.get("allowOnlinePrepayment", False):
            raise PaymentError("AMOUNT_EXCEEDS_OUTSTANDING")
        now = self.now()
        payment_id = new_id("PAY")
        payment = {
            "paymentId": payment_id,
            "studentId": student_id,
            "method": self.provider_name,
            "provider": self.provider_name,
            "providerReference": payment_id,
            "amountMinor": amount_minor,
            "currency": config["currency"],
            "receivedOn": now.date().isoformat(),
            "paymentStatus": "PENDING_PROVIDER",
            "requestedBy": actor,
            "createdAt": iso_ms(now),
            # PaymentsByProviderReference: the webhook finds the payment from the reference.
            "GSI2PK": f"PROVIDER#{self.provider_name}#{payment_id}",
        }
        self.dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(account_pk(sid, student_id), f"PAYMENT#{payment_id}"),
                            **to_item(payment),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(PENDING_PK, payment_id),
                            **to_item(
                                {
                                    "schoolId": sid,
                                    "studentId": student_id,
                                    "createdAt": iso_ms(now),
                                    "open": True,
                                }
                            ),
                        },
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="ONLINE_PAYMENT_STARTED",
                    target=f"payment:{payment_id}",
                    before=None,
                    after={"studentId": student_id, "amountMinor": amount_minor},
                    now=now,
                ),
            ]
        )
        try:
            url = self.provider_client().initialize(
                email=email,
                amount_minor=amount_minor,
                currency=config["currency"],
                reference=payment_id,
                callback_url=self.callback_url,
                metadata={"schoolId": sid, "paymentId": payment_id},
            )
        except ProviderUnavailableError:
            self._transition(sid, student_id, payment_id, "START_FAILED", {})
            raise PaymentError("PROVIDER_UNAVAILABLE", 502) from None
        return payment_id, url

    # --- settle -------------------------------------------------------------------------------

    def find_by_reference(self, reference: str) -> dict[str, Any] | None:
        page = self.dynamodb.query(
            TableName=self.table,
            IndexName=PAYMENTS_BY_REFERENCE_INDEX,
            KeyConditionExpression="GSI2PK = :pk",
            ExpressionAttributeValues=to_item(
                {":pk": f"PROVIDER#{self.provider_name}#{reference}"}
            ),
        )
        items = [from_item(i) for i in page["Items"]]
        return items[0] if items else None

    def handle_event(self, event: dict[str, Any]) -> str:
        """A webhook event whose signature has already been verified."""
        if event.get("event") != "charge.success":
            return "ignored"
        reference = str((event.get("data") or {}).get("reference", ""))
        payment = self.find_by_reference(reference) if reference else None
        if payment is None:
            self.metrics.count("UnknownPaymentReference")  # alarm; Paystack gets a 200
            return "unknown-reference"
        return self.verify_and_apply(payment)

    def check(self, sid: str, student_id: str, payment_id: str) -> dict[str, Any] | None:
        payment = get(
            self.dynamodb, self.table, account_pk(sid, student_id), f"PAYMENT#{payment_id}"
        )
        if payment is not None and payment["paymentStatus"] == "PENDING_PROVIDER":
            with contextlib.suppress(ProviderUnavailableError):  # still pending: the sweep retries
                self.verify_and_apply(payment)
            payment = get(
                self.dynamodb, self.table, account_pk(sid, student_id), f"PAYMENT#{payment_id}"
            )
        return payment

    def sweep(self) -> dict[str, int]:
        """Pending online payments older than SWEEP_AFTER: verify each (hourly)."""
        now, checked = self.now(), 0
        for marker in query_all(self.dynamodb, self.table, PENDING_PK):
            if (
                not marker.get("open")
                or datetime.fromisoformat(marker["createdAt"].replace("Z", "+00:00"))
                > now - SWEEP_AFTER
            ):
                continue
            payment = get(
                self.dynamodb,
                self.table,
                account_pk(marker["schoolId"], marker["studentId"]),
                f"PAYMENT#{marker['SK']}",
            )
            if payment is None:
                continue
            try:
                self.verify_and_apply(payment)
                checked += 1
            except ProviderUnavailableError:
                continue
        return {"checked": checked}

    def verify_and_apply(self, payment: dict[str, Any]) -> str:
        if payment["paymentStatus"] != "PENDING_PROVIDER":
            return str(payment["paymentStatus"])  # a duplicate: already settled
        verified = self.provider_client().verify(payment["providerReference"])
        return self.apply(payment, verified)

    def apply(self, payment: dict[str, Any], verified: VerifiedTransaction) -> str:
        sid = self._school_of(payment)
        student_id, payment_id = payment["studentId"], payment["paymentId"]
        now = self.now()
        if verified.status == "success":
            if (
                verified.amount_minor != payment["amountMinor"]
                or verified.currency != payment["currency"]
            ):
                reason = (
                    "AMOUNT_MISMATCH"
                    if verified.amount_minor != payment["amountMinor"]
                    else "CURRENCY_MISMATCH"
                )
                self.metrics.count("PaymentDisputed")
                return self._transition(
                    sid, student_id, payment_id, "DISPUTED", {"disputeReason": reason}
                )
            posting = Posting(
                school_id=sid,
                posting_id=payment_posting_id(sid, payment_id),
                amount_minor=payment["amountMinor"],
                currency=payment["currency"],
                source=external(sid),
                destination=provider(sid, self.provider_name),
                payment_id=payment_id,
                student_id=student_id,
            )
            return self._transition(
                sid,
                student_id,
                payment_id,
                "PENDING_LEDGER",
                {"providerConfirmedAt": iso_ms(now)},
                [new_posting_put(self.table, posting, now)],
            )
        created = datetime.fromisoformat(payment["createdAt"].replace("Z", "+00:00"))
        if verified.status in FAILED_STATUSES or (
            verified.status == "abandoned" and now - created > ABANDONED_AFTER
        ):
            event = new_event(
                "PaymentFailed",
                school_id=sid,
                correlation_id=payment_id,
                data={
                    "paymentId": payment_id,
                    "accountId": account_id(student_id),
                    "studentId": student_id,
                    "amountCents": payment["amountMinor"],
                    "currency": payment["currency"],
                    "provider": self.provider_name,
                    "failureCode": verified.status.upper(),
                },
                now=now,
            )
            return self._transition(
                sid,
                student_id,
                payment_id,
                "FAILED",
                {"failureCode": verified.status.upper()},
                [outbox_put(self.table, event, now)],
            )
        return "PENDING_PROVIDER"  # ongoing, or abandoned but still recent

    @staticmethod
    def _school_of(payment: dict[str, Any]) -> str:
        # PK: SCHOOL#<sid>#ACCOUNT#<studentId>
        return str(payment["PK"]).split("#")[1]

    def _transition(
        self,
        sid: str,
        student_id: str,
        payment_id: str,
        status: str,
        fields: dict[str, Any],
        extra: list[dict[str, Any]] | None = None,
    ) -> str:
        names = {"#s": "paymentStatus", **{f"#f{i}": n for i, n in enumerate(fields)}}
        values = {
            ":new": status,
            ":pending": "PENDING_PROVIDER",
            **{f":v{i}": v for i, v in enumerate(fields.values())},
        }
        sets = ", ".join(["#s = :new", *(f"#f{i} = :v{i}" for i in range(len(fields)))])
        items = [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(account_pk(sid, student_id), f"PAYMENT#{payment_id}"),
                    # The reference index entry stays: duplicate webhooks (normal) must find it.
                    "UpdateExpression": f"SET {sets}",
                    "ConditionExpression": "#s = :pending",
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": to_item(values),
                }
            },
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(PENDING_PK, payment_id),
                    "UpdateExpression": "SET #o = :closed",
                    "ExpressionAttributeNames": {"#o": "open"},
                    "ExpressionAttributeValues": to_item({":closed": False}),
                }
            },
            *(extra or []),
        ]
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            current = get(
                self.dynamodb, self.table, account_pk(sid, student_id), f"PAYMENT#{payment_id}"
            )
            return str(current["paymentStatus"]) if current else "UNKNOWN"
        return status
