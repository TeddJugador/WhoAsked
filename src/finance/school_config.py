"""Changing a school's finance settings (spec 3 and 9): PUT /finance/config, .../approve.

Every applied change is a new version (SCHOOL#<sid> / CONFIG#v<n>), so the history stays.
- Admins propose. Changes that WEAKEN a control wait for a finance approver who didn't
  request them (maker-checker): the credit-note approval threshold, online prepayment,
  and any payout setting. Everything else applies at once.
- Never through this route: the currency (the ledger's amounts depend on it), payment
  providers (each needs ledger accounts, which only onboarding creates), and any payout
  mode but RECORD_ONLY until a payout provider exists.
Approving re-checks the version it was based on, so a stale change can't overwrite a newer one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.fees.model import Stacking
from finance.payroll.calculate import Proration
from finance.store import (
    DynamoClient,
    audit_put,
    config_pk,
    get,
    key,
    latest_config,
    new_id,
    query_all,
    to_item,
)

NEEDS_APPROVAL = frozenset(
    {
        "manualAdjustmentApprovalThresholdMinor",
        "allowOnlinePrepayment",
        "payoutMode",
        "payoutProvider",
        "payoutLimits",
    }
)
NOT_CHANGEABLE = {
    "currency": "the ledger's amounts are in this currency",
    "paymentProviders": "each provider needs ledger accounts: use scripts/onboard_school.py",
}


class ConfigError(ValueError):
    def __init__(self, code: str, status: int = 400, detail: str | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail


def _int_in(low: int, high: int) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, int) and not isinstance(v, bool) and low <= v <= high


VALIDATORS: dict[str, tuple[Callable[[Any], bool], str]] = {
    "roundingIncrementMinor": (_int_in(1, 100_000), "a whole number of minor units, 1 or more"),
    "invoiceDueDays": (_int_in(0, 365), "days, 0 to 365"),
    "overdueReminderDays": (
        lambda v: (
            isinstance(v, list)
            and 0 < len(v) <= 10
            and all(_int_in(1, 365)(d) for d in v)
            and len(set(v)) == len(v)
        ),
        "a list of distinct days, 1 to 365",
    ),
    "discountStacking": (lambda v: v in {s.value for s in Stacking}, "BEST_SINGLE or ADDITIVE"),
    "maxTotalDiscountPercent": (_int_in(0, 100), "a percent, 0 to 100"),
    "manualAdjustmentApprovalThresholdMinor": (_int_in(0, 10**12), "minor units, 0 or more"),
    "payrollProration": (
        lambda v: v in {p.value for p in Proration},
        "CALENDAR_DAYS or WORKING_DAYS",
    ),
    "minimumNetMinor": (_int_in(0, 10**12), "minor units, 0 or more"),
    "allowOnlinePrepayment": (lambda v: isinstance(v, bool), "true or false"),
    "payoutMode": (lambda v: v == "RECORD_ONLY", "RECORD_ONLY (no payout provider is enabled)"),
    "payoutProvider": (lambda v: v is None, "null (no payout provider is enabled)"),
    "payoutLimits": (lambda v: v is None, "null (no payout provider is enabled)"),
}


@dataclass
class SchoolConfig:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def read(self, sid: str) -> dict[str, Any]:
        config = latest_config(self.dynamodb, self.table, sid)
        pending = [
            {k: v for k, v in item.items() if k not in ("PK",)} for item in self._pending(sid)
        ]
        return {
            "config": {k: v for k, v in config.items() if k not in ("PK", "SK")},
            "pending": pending,
        }

    def _pending(self, sid: str) -> list[dict[str, Any]]:
        return [
            p
            for p in query_all(self.dynamodb, self.table, config_pk(sid), "CONFIG_CHANGE#")
            if p["changeStatus"] == "PENDING_APPROVAL"
        ]

    def propose(self, sid: str, changes: Any, actor: str) -> tuple[str, str, int]:  # noqa: ANN401
        """Returns (changeId, APPLIED or PENDING_APPROVAL, the version it applies to)."""
        if not isinstance(changes, dict) or not changes:
            raise ConfigError("INVALID_CONFIG", detail="a JSON object of settings to change")
        for field, value in changes.items():
            if field in NOT_CHANGEABLE:
                raise ConfigError("NOT_CHANGEABLE", detail=f"{field}: {NOT_CHANGEABLE[field]}")
            if field not in VALIDATORS:
                raise ConfigError("UNKNOWN_SETTING", detail=field)
            check, rule = VALIDATORS[field]
            if not check(value):
                raise ConfigError("INVALID_CONFIG", detail=f"{field}: {rule}")
        current = latest_config(self.dynamodb, self.table, sid)
        change_id, now = new_id("CFG"), self.now()
        needs_approval = bool(NEEDS_APPROVAL & set(changes))
        change = {
            "changeId": change_id,
            "changes": changes,
            "baseVersion": current["version"],
            "requestedBy": actor,
            "requestedAt": iso_ms(now),
            "changeStatus": "PENDING_APPROVAL" if needs_approval else "APPLIED",
        }
        items = [
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {
                        **key(config_pk(sid), f"CONFIG_CHANGE#{change_id}"),
                        **to_item(change),
                    },
                }
            },
            audit_put(
                self.audit_table,
                sid,
                actor=actor,
                action="CONFIG_CHANGE_REQUESTED",
                target=f"config-change:{change_id}",
                before={k: current.get(k) for k in changes},
                after=changes,
                now=now,
            ),
        ]
        if not needs_approval:
            items.append(self._new_version(sid, current, changes, actor, now))
        self._transact(items)
        return (
            change_id,
            change["changeStatus"] if needs_approval else "APPLIED",
            current["version"] + (0 if needs_approval else 1),
        )

    def approve(self, sid: str, change_id: str, actor: str) -> int:
        change = get(self.dynamodb, self.table, config_pk(sid), f"CONFIG_CHANGE#{change_id}")
        if change is None:
            raise ConfigError("NOT_FOUND", 404)
        if change["changeStatus"] != "PENDING_APPROVAL":
            raise ConfigError("WRONG_STATE", 409)
        if actor == change["requestedBy"]:
            raise ConfigError("SELF_APPROVAL", 403, "a different person must approve")
        current = latest_config(self.dynamodb, self.table, sid)
        if current["version"] != change["baseVersion"]:
            raise ConfigError(
                "STALE_CHANGE",
                409,
                "the settings changed since this was requested: request it again",
            )
        now = self.now()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(config_pk(sid), f"CONFIG_CHANGE#{change_id}"),
                        "UpdateExpression": (
                            "SET changeStatus = :applied, approvedBy = :by, approvedAt = :now"
                        ),
                        "ConditionExpression": "changeStatus = :pending",
                        "ExpressionAttributeValues": to_item(
                            {
                                ":applied": "APPLIED",
                                ":by": actor,
                                ":now": iso_ms(now),
                                ":pending": "PENDING_APPROVAL",
                            }
                        ),
                    }
                },
                self._new_version(
                    sid, current, change["changes"], change["requestedBy"], now, approved_by=actor
                ),
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="CONFIG_CHANGE_APPROVED",
                    target=f"config-change:{change_id}",
                    before=change["baseVersion"],
                    after=change["baseVersion"] + 1,
                    now=now,
                ),
            ]
        )
        return int(change["baseVersion"]) + 1

    def _new_version(
        self,
        sid: str,
        current: dict[str, Any],
        changes: dict[str, Any],
        actor: str,
        now: datetime,
        approved_by: str | None = None,
    ) -> dict[str, Any]:
        version = int(current["version"]) + 1
        settings = {
            k: v
            for k, v in current.items()
            if k not in ("PK", "SK", "version", "changedBy", "changedAt", "approvedBy")
        }
        item = {
            **settings,
            **changes,
            "version": version,
            "changedBy": actor,
            "changedAt": iso_ms(now),
            "approvedBy": approved_by,
        }
        return {
            "Put": {
                "TableName": self.table,
                "Item": {**key(config_pk(sid), f"CONFIG#v{version}"), **to_item(item)},
                "ConditionExpression": "attribute_not_exists(PK)",
            }
        }  # two writers can't both make v<n>

    def _transact(self, items: list[dict[str, Any]]) -> None:
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise ConfigError(
                    "CONCURRENT_CHANGE", 409, "another change landed first: try again"
                ) from None
            raise
