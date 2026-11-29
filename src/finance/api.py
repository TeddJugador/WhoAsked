"""The finance API: fee schedules, discount rules, families and billing runs (spec 9).

The school comes from the caller's verified token, never the request. Bursars make
changes; finance approvers can also read. Every change writes a FinanceAudit record in
the same transaction. Errors name fields and codes, never amounts or people.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.billing_runs import BillingRunError, BillingRuns
from finance.events import iso_ms
from finance.fees.families import OVERRIDE_FAMILY
from finance.fees.model import (
    TERM,
    DiscountRule,
    DiscountType,
    FeeError,
    FeeItem,
    FeeSchedule,
    GradeFees,
)
from finance.identity import Caller, Unauthenticated, caller_from
from finance.store import (
    DynamoClient,
    audit_put,
    get,
    key,
    latest_config,
    overrides_pk,
    query_all,
    rules_pk,
    run_pk,
    schedule_grades_json,
    schedule_pk,
    to_item,
    version_sk,
)

BURSAR = ("bursar",)
READERS = ("bursar", "finance_approver")
RULE_ID = r"^[A-Z0-9][A-Z0-9-]{1,40}$"


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def response(status: int, body: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, sort_keys=True),
    }


@dataclass
class FinanceApi:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    start_worker: Callable[[dict[str, str]], None]  # async billing_worker invocation
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def handle(self, event: dict[str, Any]) -> dict[str, Any]:
        routes: dict[
            str, tuple[tuple[str, ...], Callable[[Caller, dict[str, str], Any], dict[str, Any]]]
        ] = {
            "POST /fees/schedules/{termCode}/drafts": (BURSAR, self.create_draft),
            "GET /fees/schedules/{termCode}": (READERS, self.get_schedules),
            "POST /fees/schedules/{termCode}/publish": (BURSAR, self.publish),
            "PUT /fees/discount-rules/{ruleId}": (BURSAR, self.put_rule),
            "PUT /fees/families/{familyId}": (BURSAR, self.put_family),
            "POST /fees/billing-runs": (BURSAR, self.create_run),
            "GET /fees/billing-runs/{runId}/preview": (READERS, self.preview),
            "POST /fees/billing-runs/{runId}/issue": (BURSAR, self.issue),
        }
        try:
            caller = caller_from(event)
            if event.get("routeKey") not in routes:
                raise ApiError(404, "NOT_FOUND")
            groups, handler = routes[event["routeKey"]]
            if not caller.is_any(*groups):
                raise ApiError(403, "FORBIDDEN")
            body = json.loads(event["body"]) if event.get("body") else {}
            return handler(caller, event.get("pathParameters") or {}, body)
        except Unauthenticated:
            return response(401, {"error": "UNAUTHENTICATED"})
        except json.JSONDecodeError:
            return response(400, {"error": "INVALID_JSON"})
        except FeeError as exc:
            return response(400, {"error": "INVALID_FEE_DATA", "detail": str(exc)})
        except BillingRunError as exc:
            return response(exc.status, {"error": exc.code})
        except ApiError as exc:
            return response(
                exc.status, {"error": exc.code} | ({"detail": exc.detail} if exc.detail else {})
            )
        except LookupError as exc:
            return response(409, {"error": "NOT_ONBOARDED", "detail": str(exc)})

    def _transact(self, items: list[dict[str, Any]], status: int, code: str) -> None:
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise ApiError(status, code) from None
            raise

    @staticmethod
    def _term(path: dict[str, str]) -> str:
        term = path.get("termCode", "")
        if not TERM.fullmatch(term):
            raise ApiError(400, "INVALID_TERM")
        return term

    # --- schedules --------------------------------------------------------------------

    def create_draft(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        sid, term = caller.school_id, self._term(path)
        config = latest_config(self.dynamodb, self.table, sid)
        grades = body.get("grades") if isinstance(body, dict) else None
        if not isinstance(grades, dict) or not grades:
            raise ApiError(400, "INVALID_FEE_DATA", "grades is required")
        try:
            schedule = FeeSchedule(
                sid,
                term,
                0,
                config["currency"],
                {
                    str(code): GradeFees(
                        str(code),
                        tuple(
                            FeeItem(
                                str(i["code"]), i["amountMinor"], bool(i.get("mandatory", True))
                            )
                            for i in grade["items"]
                        ),
                        grade.get("classOverrides", {}),
                    )
                    for code, grade in grades.items()
                },
            )
        except (KeyError, TypeError, AttributeError):
            raise ApiError(
                400, "INVALID_FEE_DATA", "each grade needs items with code and amountMinor"
            ) from None
        versions = query_all(self.dynamodb, self.table, schedule_pk(sid, term), "VERSION#")
        version = max((v["version"] for v in versions), default=0) + 1
        now = self.now()
        item = {
            "termCode": term,
            "version": version,
            "status": "DRAFT",
            "currency": config["currency"],
            "grades": schedule_grades_json(schedule),
            "source": "api",
            "createdBy": caller.sub,
            "createdAt": iso_ms(now),
        }
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(schedule_pk(sid, term), version_sk(version)),
                            **to_item(item),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="FEE_SCHEDULE_DRAFTED",
                    target=f"schedule:{term}:v{version}",
                    before=None,
                    after=item,
                    now=now,
                ),
            ],
            409,
            "VERSION_CONFLICT",
        )
        return response(201, {"termCode": term, "version": version, "status": "DRAFT"})

    def get_schedules(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        term = self._term(path)
        versions = query_all(
            self.dynamodb, self.table, schedule_pk(caller.school_id, term), "VERSION#"
        )
        return response(
            200,
            {
                "termCode": term,
                "versions": [
                    {
                        "version": v["version"],
                        "status": v["status"],
                        "currency": v["currency"],
                        "source": v.get("source"),
                        "grades": json.loads(v["grades"]),
                    }
                    for v in sorted(versions, key=lambda v: v["version"])
                ],
            },
        )

    def publish(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        sid, term = caller.school_id, self._term(path)
        version = body.get("version") if isinstance(body, dict) else None
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ApiError(400, "INVALID_VERSION")
        now = self.now()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(schedule_pk(sid, term), version_sk(version)),
                        "UpdateExpression": (
                            "SET #s = :published, publishedBy = :by, publishedAt = :now"
                        ),
                        "ConditionExpression": "#s = :draft",  # published versions never change
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": to_item(
                            {
                                ":published": "PUBLISHED",
                                ":draft": "DRAFT",
                                ":by": caller.sub,
                                ":now": iso_ms(now),
                            }
                        ),
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="FEE_SCHEDULE_PUBLISHED",
                    target=f"schedule:{term}:v{version}",
                    before="DRAFT",
                    after="PUBLISHED",
                    now=now,
                ),
            ],
            409,
            "NOT_A_DRAFT",
        )
        return response(200, {"termCode": term, "version": version, "status": "PUBLISHED"})

    # --- discount rules and families --------------------------------------------------

    def put_rule(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        sid, rule_id = caller.school_id, path.get("ruleId", "")
        if not re.fullmatch(RULE_ID, rule_id):
            raise ApiError(400, "INVALID_RULE_ID")
        if not isinstance(body, dict):
            raise ApiError(400, "INVALID_FEE_DATA")
        versions = query_all(self.dynamodb, self.table, rules_pk(sid), f"{rule_id}#VERSION#")
        version = max((v["version"] for v in versions), default=0) + 1
        try:
            rule = DiscountRule(
                rule_id=rule_id,
                version=version,
                type=DiscountType(body["type"]),
                applies_to=frozenset(body["appliesTo"]),
                basis_points=body.get("basisPoints"),
                fixed_minor=body.get("fixedMinor"),
                sibling_rates=body.get("siblingRates") or {},
                student_id=body.get("studentId"),
                end_term=body.get("endTerm"),
                reason=body.get("reason"),
            )
        except (KeyError, ValueError, TypeError) as exc:
            if isinstance(exc, FeeError):
                raise
            raise ApiError(400, "INVALID_FEE_DATA", "type and appliesTo are required") from None
        now = self.now()
        item = {
            "ruleId": rule.rule_id,
            "version": version,
            "type": rule.type.value,
            "appliesTo": sorted(rule.applies_to),
            "basisPoints": rule.basis_points,
            "fixedMinor": rule.fixed_minor,
            "siblingRates": dict(rule.sibling_rates) or None,
            "studentId": rule.student_id,
            "endTerm": rule.end_term,
            "reason": rule.reason,
            "active": bool(body.get("active", True)),
            "createdBy": caller.sub,
            "createdAt": iso_ms(now),
        }
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(rules_pk(sid), f"{rule_id}#{version_sk(version)}"),
                            **to_item(item),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="DISCOUNT_RULE_SAVED",
                    target=f"discount-rule:{rule_id}:v{version}",
                    before=versions[-1] if versions else None,
                    after=item,
                    now=now,
                ),
            ],
            409,
            "VERSION_CONFLICT",
        )
        return response(200, {"ruleId": rule_id, "version": version, "active": item["active"]})

    def put_family(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        sid, family_id = caller.school_id, path.get("familyId", "")
        if not OVERRIDE_FAMILY.fullmatch(family_id):
            raise ApiError(400, "INVALID_FAMILY_ID", "family IDs look like FAM-SMITH-1")
        students = body.get("studentIds") if isinstance(body, dict) else None
        if (
            not isinstance(students, list)
            or not all(isinstance(s, str) for s in students)
            or len(students) > 20
        ):
            raise ApiError(400, "INVALID_STUDENTS", "studentIds: up to 20 student IDs")
        current = {
            o["SK"]
            for o in query_all(self.dynamodb, self.table, overrides_pk(sid))
            if o.get("familyId") == family_id
        }
        wanted = set(students)
        now = self.now()
        items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {
                        **key(overrides_pk(sid), s),
                        **to_item(
                            {"familyId": family_id, "setBy": caller.sub, "setAt": iso_ms(now)}
                        ),
                    },
                }
            }
            for s in sorted(wanted)
        ] + [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(overrides_pk(sid), s),
                    "UpdateExpression": "REMOVE familyId",
                }
            }
            for s in sorted(current - wanted)
        ]
        items.append(
            audit_put(
                self.audit_table,
                sid,
                actor=caller.sub,
                action="FAMILY_OVERRIDE_SET",
                target=f"family:{family_id}",
                before=sorted(current),
                after=sorted(wanted),
                now=now,
            )
        )
        self._transact(items, 409, "CONFLICT")
        return response(200, {"familyId": family_id, "studentIds": sorted(wanted)})

    # --- billing runs -----------------------------------------------------------------

    def _runs(self) -> BillingRuns:
        return BillingRuns(self.dynamodb, self.table, self.audit_table, now=self.now)

    def create_run(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        term = self._term({"termCode": body.get("termCode", "")} if isinstance(body, dict) else {})
        version = body.get("scheduleVersion")
        if not isinstance(version, int) or isinstance(version, bool):
            raise ApiError(400, "INVALID_VERSION")
        run_id, created = self._runs().request_run(caller.school_id, term, version, caller.sub)
        self.start_worker({"action": "compute", "schoolId": caller.school_id, "runId": run_id})
        return response(202, {"runId": run_id, "created": created, "status": "COMPUTING"})

    def preview(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        run_id = path.get("runId", "")
        run = get(self.dynamodb, self.table, run_pk(caller.school_id, run_id), "META")
        if run is None:
            raise ApiError(404, "NOT_FOUND")  # also for another school's run: never reveal it
        drafts = [
            {
                "studentId": d["studentId"],
                "grossMinor": d["grossMinor"],
                "discountMinor": d["discountMinor"],
                "netMinor": d["netMinor"],
                "lines": json.loads(d["lines"]),
                "issued": bool(d.get("issuedAt")),
            }
            for d in query_all(
                self.dynamodb, self.table, run_pk(caller.school_id, run_id), "DRAFT#"
            )
            if d["computeId"] == run["computeId"]
        ]
        fields = (
            "runId",
            "termCode",
            "runStatus",
            "scheduleVersion",
            "grossMinor",
            "discountMinor",
            "netMinor",
            "discountByType",
            "exceptions",
            "draftCount",
            "failure",
        )
        return response(
            200,
            {
                **{f: run.get(f) for f in fields},
                "lateAdditions": sorted(run.get("lateAdditions", set())),
                "drafts": drafts,
            },
        )

    def issue(self, caller: Caller, path: dict[str, str], body: Any) -> dict[str, Any]:  # noqa: ANN401
        run_id = path.get("runId", "")
        self._runs().request_issue(caller.school_id, run_id, caller.sub)
        self.start_worker({"action": "issue", "schoolId": caller.school_id, "runId": run_id})
        return response(202, {"runId": run_id, "status": "ISSUING"})
