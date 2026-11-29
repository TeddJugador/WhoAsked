"""Finance table keys and typed (de)serialisation for fees, in one place.

| Item | PK | SK |
|---|---|---|
| School config (versioned) | SCHOOL#<sid> | CONFIG#v<n> |
| Student projection | SCHOOL#<sid>#STUDENTS | <studentId> |
| Fee account / its invoices | SCHOOL#<sid>#ACCOUNT#<studentId> | META / INVOICE#<invoiceId> |
| Fee schedule version | SCHOOL#<sid>#SCHEDULE#<term> | VERSION#<nnnn> |
| Discount rule version | SCHOOL#<sid>#DISCOUNT_RULES | <ruleId>#VERSION#<nnnn> |
| Family override | SCHOOL#<sid>#FAMILY_OVERRIDES | <studentId> |
| Billing run / its drafts | SCHOOL#<sid>#RUN#<runId> | META / DRAFT#<studentId> |
| One run per term (lock) | SCHOOL#<sid>#TERM#<term> | BILLING_RUN |
| Latest issued run | SCHOOL#<sid>#BILLING | LATEST_ISSUED |
| Staff pay profile (payroll) | SCHOOL#<sid>#PAY_PROFILES | <staffId> |
| Processed event marker | SCHOOL#<sid>#EVENTS | <eventId> |
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from ulid import ULID

from finance.events import iso_ms
from finance.fees.model import (
    DiscountRule,
    DiscountType,
    FeeItem,
    FeeSchedule,
    FeeSettings,
    GradeFees,
    Stacking,
)

_ser, _de = TypeSerializer(), TypeDeserializer()
DynamoClient = Any  # boto3's DynamoDB client (untyped)


def to_item(values: Mapping[str, Any]) -> dict[str, Any]:
    return {k: _ser.serialize(v) for k, v in values.items() if v is not None}


def _plain(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, Decimal):
        return int(value)  # finance stores integers only
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | set):
        return [_plain(v) for v in value] if isinstance(value, list) else {_plain(v) for v in value}
    return value


def from_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {k: _plain(_de.deserialize(v)) for k, v in item.items()}


def key(pk: str, sk: str) -> dict[str, dict[str, str]]:
    return {"PK": {"S": pk}, "SK": {"S": sk}}


# --- keys -------------------------------------------------------------------------------


def config_pk(sid: str) -> str:
    return f"SCHOOL#{sid}"


def students_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#STUDENTS"


def account_pk(sid: str, student_id: str) -> str:
    return f"SCHOOL#{sid}#ACCOUNT#{student_id}"


def schedule_pk(sid: str, term: str) -> str:
    return f"SCHOOL#{sid}#SCHEDULE#{term}"


def version_sk(version: int) -> str:
    return f"VERSION#{version:04d}"


def rules_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#DISCOUNT_RULES"


def overrides_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#FAMILY_OVERRIDES"


def run_pk(sid: str, run_id: str) -> str:
    return f"SCHOOL#{sid}#RUN#{run_id}"


def term_lock_key(sid: str, term: str) -> dict[str, dict[str, str]]:
    return key(f"SCHOOL#{sid}#TERM#{term}", "BILLING_RUN")


def latest_issued_key(sid: str) -> dict[str, dict[str, str]]:
    return key(f"SCHOOL#{sid}#BILLING", "LATEST_ISSUED")


def pay_profiles_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#PAY_PROFILES"


def event_marker_put(table: str, sid: str, event_id: str, now: datetime) -> dict[str, Any]:
    """Recorded in the same transaction as the event's effect: a redelivery fails it."""
    return {
        "Put": {
            "TableName": table,
            "Item": {**key(f"SCHOOL#{sid}#EVENTS", event_id), "processedAt": {"S": iso_ms(now)}},
            "ConditionExpression": "attribute_not_exists(PK)",
        }
    }


def account_id(student_id: str) -> str:
    return f"ACC-{student_id}"


def invoice_id(run_id: str, student_id: str) -> str:
    """Deterministic: issuing the same run twice can't create a second invoice."""
    return f"INV-{run_id}-{student_id}"


def new_id(prefix: str) -> str:
    return f"{prefix}-{ULID()}"


# --- reads --------------------------------------------------------------------------------


def query_all(
    dynamodb: DynamoClient, table: str, pk: str, sk_prefix: str | None = None
) -> list[dict[str, Any]]:
    expression, values = "PK = :pk", {":pk": {"S": pk}}
    if sk_prefix:
        expression += " AND begins_with(SK, :sk)"
        values[":sk"] = {"S": sk_prefix}
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": expression,
        "ExpressionAttributeValues": values,
    }
    while True:
        page = dynamodb.query(**kwargs)
        items.extend(from_item(i) for i in page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def get(dynamodb: DynamoClient, table: str, pk: str, sk: str) -> dict[str, Any] | None:
    item = dynamodb.get_item(TableName=table, Key=key(pk, sk), ConsistentRead=True).get("Item")
    return from_item(item) if item else None


def latest_config(dynamodb: DynamoClient, table: str, sid: str) -> dict[str, Any]:
    configs = query_all(dynamodb, table, config_pk(sid), "CONFIG#v")
    if not configs:
        raise LookupError("the school isn't onboarded (no finance config)")
    return max(configs, key=lambda c: c["version"])


def fee_settings(config: Mapping[str, Any]) -> FeeSettings:
    return FeeSettings(
        currency=config["currency"],
        rounding_increment_minor=config["roundingIncrementMinor"],
        stacking=Stacking(config["discountStacking"]),
        max_total_discount_percent=config["maxTotalDiscountPercent"],
    )


# --- schedules and rules as stored ------------------------------------------------------------


def schedule_from(item: Mapping[str, Any], sid: str) -> FeeSchedule:
    grades = json.loads(item["grades"])
    return FeeSchedule(
        sid,
        item["termCode"],
        item["version"],
        item["currency"],
        {
            code: GradeFees(
                code,
                tuple(
                    FeeItem(i["code"], i["amountMinor"], i.get("mandatory", True))
                    for i in grade["items"]
                ),
                grade.get("classOverrides", {}),
            )
            for code, grade in grades.items()
        },
    )


def schedule_grades_json(schedule: FeeSchedule) -> str:
    return json.dumps(
        {
            code: {
                "items": [
                    {"code": i.code, "amountMinor": i.amount_minor, "mandatory": i.mandatory}
                    for i in g.items
                ],
                "classOverrides": {c: dict(o) for c, o in g.class_overrides.items()},
            }
            for code, g in sorted(schedule.grades.items())
        },
        sort_keys=True,
    )


def rule_from(item: Mapping[str, Any]) -> DiscountRule:
    return DiscountRule(
        rule_id=item["ruleId"],
        version=item["version"],
        type=DiscountType(item["type"]),
        applies_to=frozenset(item["appliesTo"]),
        basis_points=item.get("basisPoints"),
        fixed_minor=item.get("fixedMinor"),
        sibling_rates=item.get("siblingRates") or {},
        student_id=item.get("studentId"),
        end_term=item.get("endTerm"),
        reason=item.get("reason"),
    )


def active_rules(dynamodb: DynamoClient, table: str, sid: str) -> list[DiscountRule]:
    latest: dict[str, dict[str, Any]] = {}
    for item in query_all(dynamodb, table, rules_pk(sid)):
        if item["ruleId"] not in latest or item["version"] > latest[item["ruleId"]]["version"]:
            latest[item["ruleId"]] = item
    return [rule_from(i) for i in latest.values() if i.get("active", True)]


# --- audit ---------------------------------------------------------------------------------------


def digest(state: object) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def audit_put(
    audit_table: str,
    sid: str,
    *,
    actor: str,
    action: str,
    target: str,
    before: object,
    after: object,
    now: datetime,
) -> dict[str, Any]:
    """FinanceAudit is append-only: Put with a fresh key, never an update."""
    return {
        "Put": {
            "TableName": audit_table,
            "Item": to_item(
                {
                    "PK": f"SCHOOL#{sid}",
                    "SK": f"{iso_ms(now)}#{ULID()}",
                    "actor": actor,
                    "action": action,
                    "target": target,
                    "beforeHash": digest(before),
                    "afterHash": digest(after),
                }
            ),
            "ConditionExpression": "attribute_not_exists(PK)",
        }
    }
