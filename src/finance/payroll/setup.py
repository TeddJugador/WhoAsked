"""Payroll configuration a bursar keeps (spec 8.1, 8.2), and staff fee-deduction
authorisations (8.4). Every change is audited. Staff identity is not owned here: a
profile carries the staff member's login ID, pay and links, never names or bank details
(RECORD_ONLY payout).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from finance.events import iso_ms
from finance.payers import may_act
from finance.payroll.calculate import PayrollError
from finance.payroll.rules import rule_from
from finance.payroll.service import PayrollRunError, profiles_pk
from finance.store import DynamoClient, audit_put, get, key, query_all, to_item, version_sk

CODE = re.compile(r"^[A-Z][A-Z0-9_-]{0,39}$")
STAFF_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _date(value: Any, field: str, *, optional: bool = False) -> str | None:  # noqa: ANN401
    if value is None and optional:
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise PayrollRunError("INVALID_DATE", 400, f"{field} is a date like 2027-01-31") from None


def _positive(value: Any, field: str) -> int:  # noqa: ANN401
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PayrollRunError(
            "INVALID_AMOUNT", 400, f"{field} is a positive integer of minor units"
        )
    return value


@dataclass
class PayrollSetup:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def _put(
        self,
        sid: str,
        pk: str,
        sk: str,
        item: dict[str, Any],
        *,
        actor: str,
        action: str,
        target: str,
        condition: str | None = None,
    ) -> None:
        now = self.now()
        before = get(self.dynamodb, self.table, pk, sk)
        put: dict[str, Any] = {
            "TableName": self.table,
            "Item": {**key(pk, sk), **to_item({**item, "setBy": actor, "setAt": iso_ms(now)})},
        }
        if condition:
            put["ConditionExpression"] = condition
        self.dynamodb.transact_write_items(
            TransactItems=[
                {"Put": put},
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action=action,
                    target=target,
                    before=before,
                    after=item,
                    now=now,
                ),
            ]
        )

    def put_pay_grade(self, sid: str, code: str, body: Any, actor: str) -> None:  # noqa: ANN401
        if not CODE.fullmatch(code):
            raise PayrollRunError("INVALID_CODE", 400)
        base = _positive((body or {}).get("baseMonthlyMinor"), "baseMonthlyMinor")
        self._put(
            sid,
            f"SCHOOL#{sid}#PAY_GRADES",
            code,
            {"baseMonthlyMinor": base},
            actor=actor,
            action="PAY_GRADE_SAVED",
            target=f"pay-grade:{code}",
        )

    def put_profile(self, sid: str, staff_id: str, body: Any, actor: str) -> None:  # noqa: ANN401
        if not STAFF_ID.fullmatch(staff_id) or not isinstance(body, dict):
            raise PayrollRunError("INVALID_PROFILE", 400)
        grade, base = body.get("payGradeCode"), body.get("baseMonthlyMinor")
        if (grade is None) == (base is None):
            raise PayrollRunError(
                "INVALID_PROFILE", 400, "give a payGradeCode or a baseMonthlyMinor, not both"
            )
        if base is not None:
            _positive(base, "baseMonthlyMinor")
        allowances = body.get("allowances", [])
        if not isinstance(allowances, list) or any(
            not isinstance(a, dict)
            or not CODE.fullmatch(str(a.get("code", "")))
            or _positive(a.get("amountMinor"), "allowance") <= 0
            for a in allowances
        ):
            raise PayrollRunError(
                "INVALID_PROFILE", 400, "allowances: [{code, amountMinor, prorated}]"
            )
        start = _date(body.get("startDate"), "startDate")
        end = _date(body.get("endDate"), "endDate", optional=True)
        if end is not None and start is not None and end < start:
            raise PayrollRunError("INVALID_DATE", 400, "endDate is before startDate")
        guardians = body.get("guardianIds", [])
        rules = body.get("deductionRuleIds", [])
        if not all(isinstance(g, str) for g in guardians) or not all(
            isinstance(r, str) for r in rules
        ):
            raise PayrollRunError("INVALID_PROFILE", 400)
        payout = body.get("payout", {"mode": "RECORD_ONLY"})
        if payout != {"mode": "RECORD_ONLY"}:
            raise PayrollRunError(
                "INVALID_PROFILE",
                400,
                "only RECORD_ONLY payouts until a payout provider is enabled",
            )
        self._put(
            sid,
            profiles_pk(sid),
            staff_id,
            {
                "payGradeCode": grade,
                "baseMonthlyMinor": base,
                "allowances": allowances,
                "deductionRuleIds": rules,
                "startDate": start,
                "endDate": end,
                "guardianIds": guardians,
                "payout": payout,
            },
            actor=actor,
            action="PAY_PROFILE_SAVED",
            target=f"pay-profile:{staff_id}",
        )

    def put_deduction_rule(self, sid: str, rule_id: str, body: Any, actor: str) -> int:  # noqa: ANN401
        """A new version, effective from a date: earlier runs keep the version they used."""
        if not CODE.fullmatch(rule_id) or not isinstance(body, dict):
            raise PayrollRunError("INVALID_RULE", 400)
        versions = query_all(
            self.dynamodb, self.table, f"SCHOOL#{sid}#DEDUCTION_RULES", f"{rule_id}#VERSION#"
        )
        version = max((v["version"] for v in versions), default=0) + 1
        definition = {**body, "ruleId": rule_id, "version": version}
        definition.pop("effectiveFrom", None)
        definition.pop("active", None)
        if definition.get("type") == "FEE_ACCOUNT":
            raise PayrollRunError(
                "INVALID_RULE",
                400,
                "fee deductions are authorised by staff, not configured as rules",
            )
        try:
            rule_from(definition)
        except PayrollError as exc:
            raise PayrollRunError("INVALID_RULE", 400, str(exc)) from None
        effective = _date(body.get("effectiveFrom"), "effectiveFrom")
        self._put(
            sid,
            f"SCHOOL#{sid}#DEDUCTION_RULES",
            f"{rule_id}#{version_sk(version)}",
            {
                "ruleId": rule_id,
                "version": version,
                "effectiveFrom": effective,
                "active": bool(body.get("active", True)),
                "rule": json.dumps(definition, sort_keys=True),
            },
            actor=actor,
            action="DEDUCTION_RULE_SAVED",
            target=f"deduction-rule:{rule_id}:v{version}",
            condition="attribute_not_exists(PK)",
        )
        return version

    def authorise_fee_deduction(self, sid: str, staff_id: str, body: Any) -> None:  # noqa: ANN401
        """Staff, for themselves: pay a linked child's fees by salary deduction (8.4)."""
        if not isinstance(body, dict) or not isinstance(body.get("studentId"), str):
            raise PayrollRunError("INVALID_AUTHORISATION", 400, "studentId, amountMinor, active")
        student_id, active = body["studentId"], bool(body.get("active", True))
        profile = get(self.dynamodb, self.table, profiles_pk(sid), staff_id)
        if profile is None:
            raise PayrollRunError("NO_PAY_PROFILE", 403)
        today = self.now().date()
        if active and not any(
            may_act(self.dynamodb, self.table, sid, g, student_id, today)
            for g in profile.get("guardianIds", [])
        ):
            raise PayrollRunError(
                "NOT_LINKED", 403, "the child must be linked to you as a guardian"
            )
        amount = _positive(body.get("amountMinor"), "amountMinor") if active else 0
        self._put(
            sid,
            f"SCHOOL#{sid}#FEE_DEDUCTIONS",
            f"{staff_id}#{student_id}",
            {
                "staffId": staff_id,
                "studentId": student_id,
                "amountMinor": amount,
                "active": active,
            },
            actor=staff_id,
            action="FEE_DEDUCTION_AUTHORISED" if active else "FEE_DEDUCTION_REVOKED",
            target=f"fee-deduction:{staff_id}:{student_id}",
        )
