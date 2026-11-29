"""One payslip (spec 8.3 step 2). A pure function: no I/O, no clock.

1. base = monthly rate, prorated for joiners and leavers (CALENDAR_DAYS or WORKING_DAYS).
2. gross = base + allowances (prorated unless marked otherwise) + one-off additions
   - one-off reductions.
3. Pre-tax employee deductions (in their order); taxable = gross - those.
4. The other employee deductions, in order: FIXED, PERCENT of GROSS or TAXABLE (optional
   cap), BANDED (progressive monthly bands on TAXABLE), FEE_ACCOUNT (capped at the
   child's outstanding balance and at the net pay left).
5. net = gross - all employee deductions; below the minimum (or negative) is an exception
   that blocks submission. Employer contributions are computed separately: a cost to
   the school, never deducted from pay.

Every amount is half-up rounded per line to the increment, and every line records what
it was computed from (basis, rate or bands, cap, rule version), so the arithmetic can be
redone from the payslip alone. No tax rates live here: rules are configuration.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum
from typing import Any

from finance.fees.rounding import BASIS_POINTS, round_half_up


class RuleType(StrEnum):
    FIXED = "FIXED"
    PERCENT = "PERCENT"
    BANDED = "BANDED"
    FEE_ACCOUNT = "FEE_ACCOUNT"


class RuleKind(StrEnum):
    EMPLOYEE = "EMPLOYEE"  # deducted from pay
    EMPLOYER = "EMPLOYER"  # a cost to the school, never deducted


class Base(StrEnum):
    GROSS = "GROSS"
    TAXABLE = "TAXABLE"


class Proration(StrEnum):
    CALENDAR_DAYS = "CALENDAR_DAYS"
    WORKING_DAYS = "WORKING_DAYS"  # Monday to Friday


class PayrollError(ValueError):
    """Invalid payroll data. Messages name rules and fields, never amounts or people."""


@dataclass(frozen=True)
class Band:
    upto_minor: int | None  # None: no upper limit (the last band)
    basis_points: int


@dataclass(frozen=True)
class DeductionRule:
    rule_id: str
    version: int
    type: RuleType
    order: int
    kind: RuleKind = RuleKind.EMPLOYEE
    pre_tax: bool = False
    remit_to: str = ""
    amount_minor: int | None = None  # FIXED, FEE_ACCOUNT
    basis_points: int | None = None  # PERCENT
    base: Base = Base.GROSS  # PERCENT
    cap_minor: int | None = None  # PERCENT
    bands: tuple[Band, ...] = ()  # BANDED
    student_id: str | None = None  # FEE_ACCOUNT: the linked child

    def __post_init__(self) -> None:
        name = self.rule_id
        amount = self.amount_minor
        bad_amount = not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0
        if self.type in (RuleType.FIXED, RuleType.FEE_ACCOUNT) and bad_amount:
            raise PayrollError(f"rule {name}: a positive amountMinor is required")
        if self.type is RuleType.PERCENT:
            bp = self.basis_points
            if not isinstance(bp, int) or isinstance(bp, bool) or not 0 < bp <= BASIS_POINTS:
                raise PayrollError(f"rule {name}: percent is basis points between 1 and 10000")
            if self.cap_minor is not None and self.cap_minor <= 0:
                raise PayrollError(f"rule {name}: a cap must be positive")
        if self.type is RuleType.BANDED:
            if not self.bands or self.bands[-1].upto_minor is not None:
                raise PayrollError(f"rule {name}: bands end with an open band (uptoMinor null)")
            limits = [b.upto_minor for b in self.bands[:-1]]
            if any(u is None or u <= 0 for u in limits) or limits != sorted(set(limits)):  # type: ignore[type-var]
                raise PayrollError(f"rule {name}: band limits rise strictly, then one open band")
            if any(not 0 <= b.basis_points <= BASIS_POINTS for b in self.bands):
                raise PayrollError(f"rule {name}: band rates are basis points between 0 and 10000")
        fee_rule_ok = bool(self.student_id) and self.kind is RuleKind.EMPLOYEE and not self.pre_tax
        if self.type is RuleType.FEE_ACCOUNT and not fee_rule_ok:
            raise PayrollError(
                f"rule {name}: a fee deduction names a child, after tax, from the employee"
            )
        if self.pre_tax and (self.type is RuleType.BANDED or self.base is Base.TAXABLE):
            raise PayrollError(
                f"rule {name}: a pre-tax deduction can't depend on taxable income (circular)"
            )
        if self.pre_tax and self.kind is RuleKind.EMPLOYER:
            raise PayrollError(
                f"rule {name}: employer contributions are never deducted, so never pre-tax"
            )


@dataclass(frozen=True)
class Allowance:
    code: str
    amount_minor: int
    prorated: bool = True


@dataclass(frozen=True)
class OneOff:
    code: str  # BONUS, OVERTIME, UNPAID_LEAVE...
    amount_minor: int  # positive; ``reduction`` says which way
    reduction: bool = False
    reason: str = ""  # kept on the payslip; never in events or logs


@dataclass(frozen=True)
class PayInputs:
    staff_id: str
    period: str  # YYYY-MM
    base_monthly_minor: int
    start_date: date
    end_date: date | None = None
    allowances: tuple[Allowance, ...] = ()
    one_offs: tuple[OneOff, ...] = ()


@dataclass(frozen=True)
class PaySettings:
    rounding_increment_minor: int = 1
    proration: Proration = Proration.CALENDAR_DAYS
    minimum_net_minor: int = 0


@dataclass(frozen=True)
class Line:
    category: str  # EARNING, DEDUCTION, EMPLOYER
    code: str
    amount_minor: int  # always positive; the category says which way it goes
    basis_minor: int | None = None  # what a rate or bands were applied to
    basis_points: int | None = None
    cap_minor: int | None = None
    bands: tuple[Band, ...] = ()
    rule_id: str | None = None
    rule_version: int | None = None
    remit_to: str = ""
    detail: str = ""  # e.g. proration "15/31 days"


@dataclass(frozen=True)
class Payslip:
    staff_id: str
    period: str
    lines: tuple[Line, ...]
    gross_minor: int
    taxable_minor: int
    net_minor: int
    employer_cost_minor: int
    exceptions: tuple[str, ...] = field(default_factory=tuple)

    @property
    def deductions_minor(self) -> int:
        return sum(line.amount_minor for line in self.lines if line.category == "DEDUCTION")


# --- the period -----------------------------------------------------------------------------


def _days(first: date, last: date, proration: Proration) -> int:
    if last < first:
        return 0
    if proration is Proration.CALENDAR_DAYS:
        return (last - first).days + 1
    return sum(
        1
        for d in range(first.toordinal(), last.toordinal() + 1)
        if date.fromordinal(d).weekday() < 5
    )


def proration_fraction(inputs: PayInputs, proration: Proration) -> tuple[int, int]:
    """(days employed in the period, days in the period), by the school's method."""
    year, month = (int(p) for p in inputs.period.split("-"))
    first, last = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    worked_from = max(first, inputs.start_date)
    worked_to = min(last, inputs.end_date) if inputs.end_date else last
    return _days(worked_from, worked_to, proration), _days(first, last, proration)


def banded(amount: int, bands: Sequence[Band], increment: int) -> int:
    """Progressive: each band's rate applies only to the slice inside it. Rounded once."""
    total, floor = 0, 0
    for band in bands:
        ceiling = amount if band.upto_minor is None else min(amount, band.upto_minor)
        if ceiling > floor:
            total += (ceiling - floor) * band.basis_points
        if band.upto_minor is None or amount <= band.upto_minor:
            break
        floor = band.upto_minor
    return round_half_up(total, BASIS_POINTS, increment)


# --- the payslip --------------------------------------------------------------------------------


def calculate(
    inputs: PayInputs,
    rules: Sequence[DeductionRule],
    settings: PaySettings,
    *,
    outstanding_fees: Mapping[str, int] | None = None,  # student -> balance owed (FEE_ACCOUNT caps)
) -> Payslip:
    inc = settings.rounding_increment_minor
    worked, period_days = proration_fraction(inputs, settings.proration)
    if period_days == 0:
        raise PayrollError("the period has no days to pay under this proration")
    full = worked == period_days
    detail = (
        ""
        if full
        else f"{worked}/{period_days} {settings.proration.value.lower().replace('_', ' ')}"
    )

    def prorate(amount: int) -> int:
        return amount if full else round_half_up(amount * worked, period_days, inc)

    lines: list[Line] = [
        Line(
            "EARNING",
            "BASE",
            prorate(inputs.base_monthly_minor),
            basis_minor=inputs.base_monthly_minor,
            detail=detail,
        )
    ]
    for allowance in inputs.allowances:
        amount = prorate(allowance.amount_minor) if allowance.prorated else allowance.amount_minor
        lines.append(
            Line(
                "EARNING",
                allowance.code,
                amount,
                basis_minor=allowance.amount_minor,
                detail=detail if allowance.prorated else "",
            )
        )
    for one_off in inputs.one_offs:
        lines.append(
            Line(
                "REDUCTION" if one_off.reduction else "EARNING",
                one_off.code,
                one_off.amount_minor,
                detail="one-off",
            )
        )
    gross = sum(line.amount_minor for line in lines if line.category == "EARNING") - sum(
        line.amount_minor for line in lines if line.category == "REDUCTION"
    )

    exceptions: list[str] = []
    if gross < 0:
        exceptions.append("GROSS_NEGATIVE")

    # Pre-tax deductions first (they define taxable income), then the rest, each in order.
    employee = sorted(
        (r for r in rules if r.kind is RuleKind.EMPLOYEE),
        key=lambda r: (not r.pre_tax, r.order, r.rule_id),
    )
    taxable = gross
    running_net = gross
    # What each child still owes as fee deductions are taken: two deductions for the same
    # child share one balance, so together they can never take more than is owed.
    still_owed = {k: max(v, 0) for k, v in (outstanding_fees or {}).items()}
    for rule in employee:
        line = _rule_line(rule, gross, taxable, running_net, inc, still_owed)
        if line is None:
            continue
        lines.append(line)
        running_net -= line.amount_minor
        if rule.pre_tax:
            taxable -= line.amount_minor
        if rule.type is RuleType.FEE_ACCOUNT and rule.student_id:
            still_owed[rule.student_id] -= line.amount_minor
    for rule in sorted(
        (r for r in rules if r.kind is RuleKind.EMPLOYER), key=lambda r: (r.order, r.rule_id)
    ):
        line = _rule_line(rule, gross, taxable, None, inc, {})
        if line is not None:
            lines.append(replace(line, category="EMPLOYER"))
    if running_net < settings.minimum_net_minor:
        exceptions.append("NET_BELOW_MINIMUM")
    return Payslip(
        staff_id=inputs.staff_id,
        period=inputs.period,
        lines=tuple(lines),
        gross_minor=gross,
        taxable_minor=taxable,
        net_minor=running_net,
        employer_cost_minor=sum(line.amount_minor for line in lines if line.category == "EMPLOYER"),
        exceptions=tuple(exceptions),
    )


def _line(rule: DeductionRule, amount: int, **details: Any) -> Line:  # noqa: ANN401
    return Line(
        "DEDUCTION",
        rule.rule_id,
        amount,
        rule_id=rule.rule_id,
        rule_version=rule.version,
        remit_to=rule.remit_to,
        **details,
    )


def _rule_line(
    rule: DeductionRule,
    gross: int,
    taxable: int,
    running_net: int | None,
    inc: int,
    outstanding: Mapping[str, int],
) -> Line | None:
    if rule.type is RuleType.FIXED:
        return _line(rule, rule.amount_minor or 0)
    if rule.type is RuleType.PERCENT:
        basis = max(gross if rule.base is Base.GROSS else taxable, 0)
        amount = round_half_up(basis * (rule.basis_points or 0), BASIS_POINTS, inc)
        if rule.cap_minor is not None:
            amount = min(amount, rule.cap_minor)
        return _line(
            rule,
            amount,
            basis_minor=basis,
            basis_points=rule.basis_points,
            cap_minor=rule.cap_minor,
        )
    if rule.type is RuleType.BANDED:
        basis = max(taxable, 0)
        return _line(rule, banded(basis, rule.bands, inc), basis_minor=basis, bands=rule.bands)
    # FEE_ACCOUNT: never more than the child owes, nor more than the pay that's left.
    owed = max(outstanding.get(rule.student_id or "", 0), 0)
    amount = min(rule.amount_minor or 0, owed, max(running_net or 0, 0))
    if amount <= 0:
        return None
    return _line(
        rule,
        amount,
        basis_minor=owed,
        cap_minor=rule.amount_minor,
        detail=f"fees:{rule.student_id}",
    )
