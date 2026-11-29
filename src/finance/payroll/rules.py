"""Deduction rules from their stored (JSON) form. Rates are configuration, never code."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from finance.payroll.calculate import Band, Base, DeductionRule, PayrollError, RuleKind, RuleType


def rule_from(data: Mapping[str, Any]) -> DeductionRule:
    try:
        return DeductionRule(
            rule_id=str(data["ruleId"]),
            version=int(data["version"]),
            type=RuleType(data["type"]),
            order=int(data["order"]),
            kind=RuleKind(data.get("kind", "EMPLOYEE")),
            pre_tax=bool(data.get("preTax", False)),
            remit_to=str(data.get("remitTo", "")),
            amount_minor=data.get("amountMinor"),
            basis_points=data.get("basisPoints"),
            base=Base(data.get("base", "GROSS")),
            cap_minor=data.get("capMinor"),
            bands=tuple(Band(b["uptoMinor"], int(b["basisPoints"])) for b in data.get("bands", [])),
            student_id=data.get("studentId"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, PayrollError):
            raise
        raise PayrollError(
            "a deduction rule needs ruleId, version, type and order, with valid values"
        ) from None
