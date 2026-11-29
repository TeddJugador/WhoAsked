"""The payroll calculation (spec 8.3 step 2): properties and worked examples.

All rates here are EXAMPLES, not real tax rates (fixtures/payroll/).
"""

from __future__ import annotations

import json
import random
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from finance.fees.rounding import BASIS_POINTS, round_half_up
from finance.payroll.calculate import (
    Allowance,
    Band,
    Base,
    DeductionRule,
    OneOff,
    PayInputs,
    PayrollError,
    PaySettings,
    Payslip,
    Proration,
    RuleKind,
    RuleType,
    banded,
    calculate,
)
from finance.payroll.rules import rule_from

FIXTURE = (
    Path(__file__).resolve().parents[3] / "fixtures" / "payroll" / "example-deduction-rules.json"
)
EXAMPLE_RULES = [rule_from(r) for r in json.loads(FIXTURE.read_text(encoding="utf-8"))["rules"]]
BANDS = (Band(1_000_000, 0), Band(2_500_000, 1800), Band(None, 2600))


def _inputs(
    base: int = 3_000_000, start: date = date(2020, 1, 1), end: date | None = None, **kwargs: object
) -> PayInputs:
    return PayInputs("STF-1", "2027-02", base, start, end, **kwargs)  # type: ignore[arg-type]


# --- the worked example (README) ------------------------------------------------------------


def test_worked_example() -> None:
    """R30,000 base + R1,000 transport. Example rules: pension 7.5% pre-tax (cap R5,000),
    banded income tax (0% to R10,000, 18% to R25,000, 26% above), R500 medical; employer
    pension 10%."""
    slip = calculate(
        _inputs(allowances=(Allowance("TRANSPORT", 100_000),)), EXAMPLE_RULES, PaySettings()
    )
    assert slip.gross_minor == 3_100_000
    lines = {line.code: line.amount_minor for line in slip.lines}
    assert lines["EXAMPLE-PENSION-EMPLOYEE"] == 232_500  # 7.5% of R31,000
    assert slip.taxable_minor == 2_867_500  # gross - pre-tax pension
    # Tax: 0% of R10,000 + 18% of R15,000 (R2,700) + 26% of R3,675 (R955.50) = R3,655.50
    assert lines["EXAMPLE-INCOME-TAX"] == 365_550
    assert lines["EXAMPLE-MEDICAL"] == 50_000
    assert slip.net_minor == 3_100_000 - 232_500 - 365_550 - 50_000 == 2_451_950
    assert slip.employer_cost_minor == 310_000  # 10% of gross, a cost, not a deduction
    assert slip.exceptions == ()


def test_the_examples_are_labelled_as_examples() -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert "NOT REAL TAX RATES" in data["_warning"]
    assert all(r["ruleId"].startswith("EXAMPLE-") for r in data["rules"])


# --- proration ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "proration", "expected"),
    [
        (
            date(2027, 2, 16),
            None,
            Proration.CALENDAR_DAYS,
            round_half_up(3_000_000 * 13, 28),
        ),  # 16-28 Feb: 13/28
        (
            date(2027, 2, 16),
            None,
            Proration.WORKING_DAYS,
            3_000_000 * 9 // 20,
        ),  # 9 of February's 20 weekdays
        (
            date(2020, 1, 1),
            date(2027, 2, 10),
            Proration.CALENDAR_DAYS,
            round_half_up(3_000_000 * 10, 28),
        ),  # leaver
        (date(2027, 3, 1), None, Proration.CALENDAR_DAYS, 0),  # starts next month
        (date(2020, 1, 1), date(2027, 1, 31), Proration.CALENDAR_DAYS, 0),  # left last month
        (
            date(2027, 2, 1),
            date(2027, 2, 28),
            Proration.CALENDAR_DAYS,
            3_000_000,
        ),  # exactly the month
    ],
)
def test_joiners_and_leavers(
    start: date, end: date | None, proration: Proration, expected: int
) -> None:
    slip = calculate(_inputs(start=start, end=end), [], PaySettings(proration=proration))
    assert slip.lines[0].amount_minor == expected


def test_allowances_prorate_unless_marked_otherwise() -> None:
    slip = calculate(
        _inputs(
            start=date(2027, 2, 15),
            allowances=(
                Allowance("TRANSPORT", 280_000),
                Allowance("PHONE", 50_000, prorated=False),
            ),
        ),
        [],
        PaySettings(),
    )
    lines = {line.code: line for line in slip.lines}
    assert lines["TRANSPORT"].amount_minor == 140_000  # 14/28
    assert lines["TRANSPORT"].detail == "14/28 calendar days"
    assert lines["PHONE"].amount_minor == 50_000


# --- one-offs, exceptions, fee deductions -------------------------------------------------


def test_one_offs_and_a_negative_net_is_an_exception() -> None:
    bonus = calculate(
        _inputs(one_offs=(OneOff("BONUS", 500_000, reason="year-end"),)),
        EXAMPLE_RULES,
        PaySettings(),
    )
    assert bonus.gross_minor == 3_500_000
    unpaid = calculate(
        _inputs(one_offs=(OneOff("UNPAID_LEAVE", 2_990_000, reduction=True),)),
        EXAMPLE_RULES,
        PaySettings(),
    )
    assert unpaid.gross_minor == 10_000
    assert unpaid.net_minor < 0  # the fixed medical deduction exceeds what's left
    assert "NET_BELOW_MINIMUM" in unpaid.exceptions
    below = calculate(_inputs(base=200_000), [], PaySettings(minimum_net_minor=250_000))
    assert below.exceptions == ("NET_BELOW_MINIMUM",)


def _fees(amount: int, order: int = 90) -> DeductionRule:
    return DeductionRule(
        "FEES-STU-1",
        1,
        RuleType.FEE_ACCOUNT,
        order,
        amount_minor=amount,
        student_id="STU-2026-00001",
    )


def test_fee_deduction_is_capped_by_the_balance_and_by_net_pay() -> None:
    rules = [*EXAMPLE_RULES, _fees(400_000)]
    owed_less = calculate(
        _inputs(), rules, PaySettings(), outstanding_fees={"STU-2026-00001": 150_000}
    )
    assert {line.code: line.amount_minor for line in owed_less.lines}["FEES-STU-1"] == 150_000
    nothing_owed = calculate(_inputs(), rules, PaySettings(), outstanding_fees={})
    assert "FEES-STU-1" not in {line.code for line in nothing_owed.lines}
    poor_month = calculate(
        _inputs(base=100_000),
        [_fees(400_000)],
        PaySettings(),
        outstanding_fees={"STU-2026-00001": 1_000_000},
    )
    assert poor_month.net_minor == 0  # took what was there, never more


def test_rounding_is_half_up_per_line() -> None:
    rule = DeductionRule("R", 1, RuleType.PERCENT, 1, basis_points=333)
    slip = calculate(_inputs(base=150), [rule], PaySettings(rounding_increment_minor=1))
    assert slip.lines[-1].amount_minor == 5  # 4.995 -> 5
    hundred = calculate(_inputs(base=1_234_567), [rule], PaySettings(rounding_increment_minor=100))
    assert hundred.lines[-1].amount_minor == 41_100  # 41,111.08 -> nearest R1.00


# --- rule validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"type": RuleType.BANDED, "bands": (Band(100, 1000),)}, "open band"),
        (
            {"type": RuleType.BANDED, "bands": (Band(200, 100), Band(100, 100), Band(None, 100))},
            "rise strictly",
        ),
        ({"type": RuleType.PERCENT, "basis_points": 0}, "basis points"),
        (
            {"type": RuleType.PERCENT, "basis_points": 100, "base": Base.TAXABLE, "pre_tax": True},
            "circular",
        ),
        ({"type": RuleType.BANDED, "bands": (Band(None, 100),), "pre_tax": True}, "circular"),
        ({"type": RuleType.FIXED, "amount_minor": 0}, "positive amountMinor"),
        ({"type": RuleType.FEE_ACCOUNT, "amount_minor": 100}, "names a child"),
        (
            {
                "type": RuleType.FIXED,
                "amount_minor": 100,
                "kind": RuleKind.EMPLOYER,
                "pre_tax": True,
            },
            "never pre-tax",
        ),
    ],
)
def test_invalid_rules_are_refused(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(PayrollError, match=message):
        DeductionRule("R", 1, order=1, **kwargs)  # type: ignore[arg-type]


# --- properties ---------------------------------------------------------------------------


bands_strategy = st.lists(st.integers(1, 5_000_000), min_size=0, max_size=4, unique=True).flatmap(
    lambda limits: st.lists(
        st.integers(0, 4500), min_size=len(limits) + 1, max_size=len(limits) + 1
    ).map(
        lambda rates: tuple(Band(u, r) for u, r in zip([*sorted(limits), None], rates, strict=True))
    )
)


@st.composite
def payslips(draw: st.DrawFn) -> tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]]:
    rules: list[DeductionRule] = []
    for i in range(draw(st.integers(0, 6))):
        kind = draw(st.sampled_from(list(RuleKind)))
        rule_type = draw(
            st.sampled_from(
                [RuleType.FIXED, RuleType.PERCENT, RuleType.BANDED]
                + ([RuleType.FEE_ACCOUNT] if kind is RuleKind.EMPLOYEE else [])
            )
        )
        pre_tax = (
            kind is RuleKind.EMPLOYEE
            and rule_type in (RuleType.FIXED, RuleType.PERCENT)
            and draw(st.booleans())
        )
        rules.append(
            DeductionRule(
                f"R{i}",
                1,
                rule_type,
                draw(st.integers(1, 9)),
                kind=kind,
                pre_tax=pre_tax,
                amount_minor=draw(st.integers(1, 2_000_000))
                if rule_type in (RuleType.FIXED, RuleType.FEE_ACCOUNT)
                else None,
                basis_points=draw(st.integers(1, 10_000))
                if rule_type is RuleType.PERCENT
                else None,
                base=Base.GROSS if pre_tax else draw(st.sampled_from(list(Base))),
                cap_minor=draw(st.one_of(st.none(), st.integers(1, 1_000_000)))
                if rule_type is RuleType.PERCENT
                else None,
                bands=draw(bands_strategy) if rule_type is RuleType.BANDED else (),
                student_id="STU-1" if rule_type is RuleType.FEE_ACCOUNT else None,
            )
        )
    start = draw(st.dates(date(2026, 12, 1), date(2027, 3, 1)))
    end = draw(st.one_of(st.none(), st.dates(start, date(2027, 3, 31))))
    inputs = PayInputs(
        "STF-1",
        "2027-02",
        draw(st.integers(0, 10_000_000)),
        start,
        end,
        tuple(
            Allowance(f"A{i}", draw(st.integers(1, 500_000)), draw(st.booleans()))
            for i in range(draw(st.integers(0, 3)))
        ),
        tuple(
            OneOff(f"O{i}", draw(st.integers(1, 1_000_000)), draw(st.booleans()))
            for i in range(draw(st.integers(0, 2)))
        ),
    )
    pay_settings = PaySettings(
        draw(st.sampled_from([1, 5, 100])), draw(st.sampled_from(list(Proration)))
    )
    return inputs, rules, pay_settings, {"STU-1": draw(st.integers(0, 3_000_000))}


@settings(max_examples=400)
@given(payslips())
def test_payslip_identities(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]],
) -> None:
    inputs, rules, pay_settings, owed = case
    slip = calculate(inputs, rules, pay_settings, outstanding_fees=owed)
    earnings = sum(line.amount_minor for line in slip.lines if line.category == "EARNING")
    reductions = sum(line.amount_minor for line in slip.lines if line.category == "REDUCTION")
    assert slip.gross_minor == earnings - reductions
    assert slip.net_minor == slip.gross_minor - slip.deductions_minor
    assert slip.employer_cost_minor == sum(
        line.amount_minor for line in slip.lines if line.category == "EMPLOYER"
    )
    assert all(line.amount_minor >= 0 for line in slip.lines)
    assert ("NET_BELOW_MINIMUM" in slip.exceptions) == (
        slip.net_minor < pay_settings.minimum_net_minor
    )


@settings(max_examples=300)
@given(payslips())
def test_every_line_can_be_recomputed_from_the_payslip(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]],
) -> None:
    inputs, rules, pay_settings, owed = case
    slip = calculate(inputs, rules, pay_settings, outstanding_fees=owed)
    inc = pay_settings.rounding_increment_minor
    for line in slip.lines:
        if line.basis_points is not None and line.basis_minor is not None:  # PERCENT
            expected = round_half_up(line.basis_minor * line.basis_points, BASIS_POINTS, inc)
            assert line.amount_minor == (
                min(expected, line.cap_minor) if line.cap_minor is not None else expected
            )
        elif line.bands:
            assert line.amount_minor == banded(line.basis_minor or 0, line.bands, inc)


@settings(max_examples=300)
@given(payslips())
def test_employer_contributions_never_touch_pay(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]],
) -> None:
    inputs, rules, pay_settings, owed = case
    with_employer = calculate(inputs, rules, pay_settings, outstanding_fees=owed)
    without = calculate(
        inputs,
        [r for r in rules if r.kind is RuleKind.EMPLOYEE],
        pay_settings,
        outstanding_fees=owed,
    )
    assert with_employer.net_minor == without.net_minor
    assert with_employer.taxable_minor == without.taxable_minor


@settings(max_examples=300)
@given(payslips(), st.randoms(use_true_random=False))
def test_rule_listing_order_never_matters(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]], rnd: random.Random
) -> None:
    inputs, rules, pay_settings, owed = case
    shuffled = list(rules)
    rnd.shuffle(shuffled)
    assert calculate(inputs, rules, pay_settings, outstanding_fees=owed) == calculate(
        inputs, shuffled, pay_settings, outstanding_fees=owed
    )


@settings(max_examples=300)
@given(payslips())
def test_fee_deductions_stay_within_their_caps(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]],
) -> None:
    inputs, rules, pay_settings, owed = case
    slip = calculate(inputs, rules, pay_settings, outstanding_fees=owed)
    fees = [line for line in slip.lines if line.detail == "fees:STU-1"]
    # All of a child's fee deductions together never exceed what the child owes.
    assert sum(line.amount_minor for line in fees) <= owed["STU-1"]
    for line in fees:
        assert line.cap_minor is not None
        assert 0 < line.amount_minor <= line.cap_minor


def test_two_fee_deductions_for_one_child_share_the_balance() -> None:
    rules = [
        _fees(400_000, order=90),
        DeductionRule(
            "FEES-STU-1-B",
            1,
            RuleType.FEE_ACCOUNT,
            91,
            amount_minor=400_000,
            student_id="STU-2026-00001",
        ),
    ]
    slip = calculate(_inputs(), rules, PaySettings(), outstanding_fees={"STU-2026-00001": 500_000})
    taken = [line.amount_minor for line in slip.lines if line.detail.startswith("fees:")]
    assert taken == [400_000, 100_000]  # not 400,000 twice


@given(st.integers(0, 50_000_000), st.integers(0, 50_000_000), bands_strategy)
def test_banded_tax_rises_with_income_and_respects_the_top_rate(
    a: int, b: int, bands: tuple[Band, ...]
) -> None:
    low, high = sorted((a, b))
    assert banded(low, bands, 1) <= banded(high, bands, 1)  # never less tax for more income
    top = max(band.basis_points for band in bands)
    assert banded(high, bands, 1) <= round_half_up(high * top, BASIS_POINTS, 1)


@given(payslips())
def test_full_months_pay_exactly_the_monthly_rate(
    case: tuple[PayInputs, list[DeductionRule], PaySettings, dict[str, int]],
) -> None:
    inputs, rules, pay_settings, owed = case
    full = PayInputs(
        inputs.staff_id,
        inputs.period,
        inputs.base_monthly_minor,
        date(2020, 1, 1),
        None,
        inputs.allowances,
        inputs.one_offs,
    )
    slip: Payslip = calculate(full, rules, pay_settings, outstanding_fees=owed)
    assert slip.lines[0].amount_minor == inputs.base_monthly_minor
    assert (
        calculate(inputs, rules, pay_settings, outstanding_fees=owed).lines[0].amount_minor
        <= inputs.base_monthly_minor
    )


def test_pre_tax_deductions_count_whatever_their_order() -> None:
    """Taxable income is gross minus ALL pre-tax deductions (spec 8.3), even when a school
    numbers its tax rule before its pension."""
    tax_first = DeductionRule("TAX", 1, RuleType.PERCENT, 1, basis_points=2000, base=Base.TAXABLE)
    pension_later = DeductionRule(
        "PENSION", 1, RuleType.PERCENT, 50, basis_points=1000, pre_tax=True
    )
    slip = calculate(_inputs(base=1_000_000), [tax_first, pension_later], PaySettings())
    lines = {line.code: line for line in slip.lines}
    assert lines["PENSION"].amount_minor == 100_000
    assert slip.taxable_minor == 900_000
    assert (lines["TAX"].basis_minor, lines["TAX"].amount_minor) == (
        900_000,
        180_000,
    )  # not 20% of 1,000,000
