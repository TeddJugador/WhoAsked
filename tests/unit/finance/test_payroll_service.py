"""Payroll end to end on moto through the API: setup, a month's run, approval by someone
else, paying, payslips, remittances, closing, and fees paid by salary deduction.
All deduction rules are the labelled EXAMPLES in fixtures/payroll/ (not real tax rates)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from finance.payroll.service import Payroll
from finance.store import account_pk, from_item
from tests.unit.finance.finance_harness import AUDIT_TABLE, FINANCE_TABLE, NOW, FinanceHarness
from tests.unit.finance.test_fees_service import ANN, SID, School

RULES = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "fixtures"
        / "payroll"
        / "example-deduction-rules.json"
    ).read_text(encoding="utf-8")
)["rules"]
BURSAR, APPROVER, TEACHER, JOINER = (
    "USR-bursar-1",
    "USR-approver-1",
    "USR-teacher-a",
    "USR-teacher-b",
)


class Office:
    def __init__(self, school: School) -> None:
        self.school = school
        self.payroll = Payroll(school.fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, now=lambda: NOW)
        for rule in RULES:
            body = {k: v for k, v in rule.items() if k not in ("ruleId", "version")} | {
                "effectiveFrom": "2027-01-01"
            }
            assert (
                self.bursar(
                    "PUT /payroll/deduction-rules/{ruleId}", body, {"ruleId": rule["ruleId"]}
                )[0]
                == 200
            )
        assert (
            self.bursar(
                "PUT /payroll/pay-grades/{code}",
                {"baseMonthlyMinor": 3_000_000},
                {"code": "TEACHER-1"},
            )[0]
            == 200
        )
        self.profile(
            TEACHER,
            {
                "payGradeCode": "TEACHER-1",
                "allowances": [{"code": "TRANSPORT", "amountMinor": 100_000}],
                "startDate": "2020-01-01",
                "guardianIds": ["GRD-1"],
            },
        )
        self.profile(JOINER, {"baseMonthlyMinor": 2_800_000, "startDate": "2027-02-15"})

    def call(
        self,
        route: str,
        body: Any = None,
        path: dict[str, str] | None = None,
        *,
        sub: str,
        groups: str,
    ) -> tuple[int, Any]:
        return self.school.call(route, body, path, groups=groups, sub=sub)

    def bursar(
        self, route: str, body: Any = None, path: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        return self.call(route, body, path, sub=BURSAR, groups="[bursar]")

    def approver(
        self, route: str, body: Any = None, path: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        return self.call(route, body, path, sub=APPROVER, groups="[finance_approver]")

    def profile(self, staff: str, body: dict[str, Any]) -> None:
        rules = [r["ruleId"] for r in RULES]
        status, response = self.bursar(
            "PUT /payroll/profiles/{staffId}",
            {"deductionRuleIds": rules} | body,
            {"staffId": staff},
        )
        assert status == 200, response

    def new_run(self, period: str = "2027-02") -> str:
        status, body = self.bursar("POST /payroll/runs", {"period": period})
        assert status == 202, body
        self.payroll.compute(SID, body["runId"])
        return str(body["runId"])

    def run(self, run_id: str) -> dict[str, Any]:
        status, body = self.bursar("GET /payroll/runs/{runId}", path={"runId": run_id})
        assert status == 200, body
        return body  # type: ignore[no-any-return]

    def approved(self, period: str = "2027-02") -> str:
        run_id = self.new_run(period)
        assert self.bursar("POST /payroll/runs/{runId}/submit", path={"runId": run_id})[0] == 200
        assert self.approver("POST /payroll/runs/{runId}/approve", path={"runId": run_id})[0] == 200
        return run_id

    def paid(self, period: str = "2027-02") -> str:
        run_id = self.approved(period)
        status, body = self.bursar(
            "POST /payroll/runs/{runId}/record-paid",
            {"paidOn": "2027-02-25", "bankReference": "EFT-0225"},
            {"runId": run_id},
        )
        assert status == 200, body
        return run_id

    def events(self, detail_type: str) -> list[dict[str, Any]]:
        return [
            json.loads(i["detail"]["S"])["data"]
            for i in self.school.fh.outbox()
            if i["detailType"]["S"] == detail_type
        ]

    def postings(self) -> dict[str, dict[str, Any]]:
        return {
            i["postingId"]["S"]: from_item(i)
            for i in self.school.fh.scan(FINANCE_TABLE)
            if i.get("itemType", {}).get("S") == "POSTING"
        }


@pytest.fixture
def office(fh: FinanceHarness) -> Office:
    return Office(School(fh))


# --- a month ------------------------------------------------------------------------------


def test_a_months_run_computes_every_active_profile(office: Office) -> None:
    run = office.run(office.new_run())
    assert (run["runStatus"], run["staffCount"], run["exceptions"]) == ("DRAFT", 2, [])
    slips = {s["staffId"]: s for s in run["payslips"]}
    assert slips[TEACHER]["netMinor"] == 2_451_950  # the worked example, from stored rules
    joiner = slips[JOINER]["payslip"]["lines"][0]
    assert (joiner["amount_minor"], joiner["detail"]) == (1_400_000, "14/28 calendar days")


def test_a_different_person_must_approve(office: Office) -> None:
    run_id = office.new_run()
    office.bursar("POST /payroll/runs/{runId}/submit", path={"runId": run_id})
    # The submitter, even if also an approver, can't approve their own run.
    self_approval = office.call(
        "POST /payroll/runs/{runId}/approve",
        path={"runId": run_id},
        sub=BURSAR,
        groups="[bursar finance_approver]",
    )
    assert self_approval == (
        403,
        {"error": "SELF_APPROVAL", "detail": "a different person must approve"},
    )
    assert (
        office.bursar("POST /payroll/runs/{runId}/approve", path={"runId": run_id})[0] == 403
    )  # bursars can't approve at all
    assert office.approver("POST /payroll/runs/{runId}/approve", path={"runId": run_id})[0] == 200
    (approved,) = office.events("PayrollRunApproved")
    assert approved == {
        "runId": run_id,
        "period": "2027-02",
        "staffCount": 2,
        "approvedBy": APPROVER,
    }  # no amounts


def test_rejection_returns_the_run_for_editing(office: Office) -> None:
    run_id = office.new_run()
    office.bursar("POST /payroll/runs/{runId}/submit", path={"runId": run_id})
    assert (
        office.approver("POST /payroll/runs/{runId}/reject", {}, {"runId": run_id})[1]["error"]
        == "REASON_REQUIRED"
    )
    assert (
        office.approver(
            "POST /payroll/runs/{runId}/reject", {"reason": "overtime missing"}, {"runId": run_id}
        )[0]
        == 200
    )
    one_off = {
        "staffId": JOINER,
        "code": "OVERTIME",
        "amountMinor": 120_000,
        "reason": "parents' evening",
    }
    assert (
        office.bursar(
            "POST /payroll/runs/{runId}/recalculate", {"oneOffs": [one_off]}, {"runId": run_id}
        )[0]
        == 202
    )
    office.payroll.compute(SID, run_id)
    joiner = next(s for s in office.run(run_id)["payslips"] if s["staffId"] == JOINER)
    assert {"category": "EARNING", "code": "OVERTIME"}.items() <= next(
        line for line in joiner["payslip"]["lines"] if line["code"] == "OVERTIME"
    ).items()


def test_exceptions_block_submission(office: Office) -> None:
    run_id = office.new_run()
    unpaid = {
        "staffId": JOINER,
        "code": "UNPAID_LEAVE",
        "amountMinor": 1_400_000,
        "reduction": True,
        "reason": "unpaid leave",
    }
    office.bursar(
        "POST /payroll/runs/{runId}/recalculate", {"oneOffs": [unpaid]}, {"runId": run_id}
    )
    office.payroll.compute(SID, run_id)
    assert {"staffId": JOINER, "code": "NET_BELOW_MINIMUM"} in office.run(run_id)["exceptions"]
    assert (
        office.bursar("POST /payroll/runs/{runId}/submit", path={"runId": run_id})[1]["error"]
        == "RUN_HAS_EXCEPTIONS"
    )


def test_one_regular_run_per_month_and_cancelling_frees_it(office: Office) -> None:
    run_id = office.new_run()
    assert (
        office.bursar("POST /payroll/runs", {"period": "2027-02"})[1]["error"]
        == "RUN_EXISTS_FOR_PERIOD"
    )
    office.bursar("POST /payroll/runs/{runId}/cancel", path={"runId": run_id})
    assert office.bursar("POST /payroll/runs", {"period": "2027-02"})[0] == 202


def test_approved_runs_are_frozen(office: Office) -> None:
    run_id = office.approved()
    for route in (
        "POST /payroll/runs/{runId}/recalculate",
        "POST /payroll/runs/{runId}/cancel",
        "POST /payroll/runs/{runId}/submit",
    ):
        assert office.bursar(route, {"oneOffs": []}, {"runId": run_id})[1]["error"] == "WRONG_STATE"


# --- paying, payslips, remittances, closing -----------------------------------------------


def test_recording_payment_posts_net_pay_and_publishes_payslips(office: Office) -> None:
    run_id = office.paid()
    postings = office.postings()
    teacher = postings[f"{SID}:payslip:{run_id}:{TEACHER}:net"]
    assert (teacher["amountMinor"], teacher["source"], teacher["destination"]) == (
        2_451_950,
        f"{SID}:BANK:OPERATING",
        f"{SID}:EXTERNAL",
    )
    assert office.run(run_id)["runStatus"] == "PAID"
    (published,) = office.events("PayslipsPublished")
    assert published == {
        "runId": run_id,
        "period": "2027-02",
        "staffIds": sorted([JOINER, TEACHER]),
    }
    again = office.bursar(
        "POST /payroll/runs/{runId}/record-paid",
        {"paidOn": "2027-02-25", "bankReference": "EFT-0225"},
        {"runId": run_id},
    )
    assert again[1]["error"] == "WRONG_STATE"
    assert len([p for p in office.postings() if ":payslip:" in p]) == 2  # never twice


def test_staff_see_only_their_own_published_payslips(office: Office) -> None:
    run_id = office.approved()
    as_teacher = {"sub": TEACHER, "groups": "[staff]"}
    assert office.call("GET /payroll/payslips", **as_teacher)[1] == {
        "payslips": []
    }  # approved, not yet paid
    assert (
        office.call("GET /payroll/payslips/{runId}", path={"runId": run_id}, **as_teacher)[0] == 404
    )
    office.bursar(
        "POST /payroll/runs/{runId}/record-paid",
        {"paidOn": "2027-02-25", "bankReference": "EFT-0225"},
        {"runId": run_id},
    )
    assert office.call("GET /payroll/payslips", **as_teacher)[1] == {
        "payslips": [{"runId": run_id, "period": "2027-02", "netMinor": 2_451_950}]
    }
    detail = office.call("GET /payroll/payslips/{runId}", path={"runId": run_id}, **as_teacher)[1]
    assert detail["payslip"]["staff_id"] == TEACHER
    assert office.call("GET /payroll/payslips", sub="USR-someone", groups="[staff]")[1] == {
        "payslips": []
    }
    assert office.call("GET /payroll/payslips", sub=TEACHER, groups="[parent]")[0] == 403


def test_remittances_then_close(office: Office) -> None:
    run_id = office.paid()
    remittances = office.run(run_id)["remittances"]
    assert set(remittances) == {
        "EXAMPLE-PENSION-EMPLOYEE",
        "EXAMPLE-INCOME-TAX",
        "EXAMPLE-MEDICAL",
        "EXAMPLE-PENSION-EMPLOYER",
    }
    assert (
        office.bursar("POST /payroll/runs/{runId}/close", path={"runId": run_id})[1]["error"]
        == "REMITTANCES_OUTSTANDING"
    )
    tax_total = remittances["EXAMPLE-INCOME-TAX"]["amountMinor"]
    status, body = office.bursar(
        "POST /payroll/remittances",
        {
            "runId": run_id,
            "ruleId": "EXAMPLE-INCOME-TAX",
            "paidOn": "2027-03-07",
            "reference": "REV-0307",
        },
    )
    assert (status, body["amountMinor"]) == (201, tax_total)
    assert (
        office.postings()[f"{SID}:remittance:{run_id}:EXAMPLE-INCOME-TAX"]["amountMinor"]
        == tax_total
    )
    assert (
        office.bursar(
            "POST /payroll/remittances",
            {
                "runId": run_id,
                "ruleId": "EXAMPLE-INCOME-TAX",
                "paidOn": "2027-03-07",
                "reference": "x",
            },
        )[1]["error"]
        == "ALREADY_REMITTED"
    )
    for rule in ("EXAMPLE-PENSION-EMPLOYEE", "EXAMPLE-MEDICAL", "EXAMPLE-PENSION-EMPLOYER"):
        office.bursar(
            "POST /payroll/remittances",
            {"runId": run_id, "ruleId": rule, "paidOn": "2027-03-07", "reference": "R"},
        )
    assert office.bursar("POST /payroll/runs/{runId}/close", path={"runId": run_id})[0] == 200
    assert office.run(run_id)["runStatus"] == "CLOSED"


# --- fees by salary deduction, and staff-child discounts ----------------------------------


def test_fees_paid_by_salary_deduction(office: Office) -> None:
    school = office.school
    school.enrol(ANN, "4", "GRD-1")  # the teacher's child
    school.issue(school.run(version=school.publish_fees()))  # owes R13,000
    as_teacher = {"sub": TEACHER, "groups": "[staff]"}
    assert (
        office.call(
            "POST /payroll/fee-deduction-authorisations",
            {"studentId": ANN, "amountMinor": 200_000},
            **as_teacher,
        )[0]
        == 200
    )
    assert (
        office.call(
            "POST /payroll/fee-deduction-authorisations",
            {"studentId": ANN, "amountMinor": 200_000},
            sub=JOINER,
            groups="[staff]",
        )[1]["error"]
        == "NOT_LINKED"
    )

    run_id = office.paid()
    teacher = next(s for s in office.run(run_id)["payslips"] if s["staffId"] == TEACHER)
    assert teacher["netMinor"] == 2_451_950 - 200_000
    payment = from_item(
        school.fh.item(
            FINANCE_TABLE, account_pk(SID, ANN), f"PAYMENT#PAY-SD-{run_id}-{TEACHER}-{ANN}"
        )
    )  # type: ignore[arg-type]
    assert (payment["method"], payment["paymentStatus"], payment["amountMinor"]) == (
        "SALARY_DEDUCTION",
        "ALLOCATED",
        200_000,
    )
    assert school.account(ANN)["balanceMinor"] == 1_100_000
    assert not any(":payment:PAY-SD-" in p for p in office.postings())  # no cash moved: no posting
    (settled,) = [e for e in office.events("PaymentSettled") if e["method"] == "SALARY_DEDUCTION"]
    assert settled["balanceAfterCents"] == 1_100_000

    office.call(
        "POST /payroll/fee-deduction-authorisations",
        {"studentId": ANN, "active": False},
        **as_teacher,
    )
    march = office.run(office.new_run("2027-03"))
    assert (
        next(s for s in march["payslips"] if s["staffId"] == TEACHER)["netMinor"] == 2_451_950
    )  # revoked


def test_pay_profiles_feed_the_staff_child_discount(office: Office) -> None:
    school = office.school
    school.enrol(ANN, "4", "GRD-1")  # the teacher (profile guardianIds GRD-1) is Ann's guardian
    school.call(
        "PUT /fees/discount-rules/{ruleId}",
        {"type": "STAFF_CHILD", "appliesTo": ["TUITION"], "basisPoints": 5000},
        {"ruleId": "STAFF"},
    )
    preview = school.preview(school.run(version=school.publish_fees()))
    ann = next(d for d in preview["drafts"] if d["studentId"] == ANN)
    assert [(line["ruleId"], line["amountMinor"]) for line in ann["lines"] if line["ruleId"]] == [
        ("STAFF", -600_000)
    ]


# --- validation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "body", "path", "error"),
    [
        (
            "PUT /payroll/profiles/{staffId}",
            {"payGradeCode": "TEACHER-1", "baseMonthlyMinor": 1, "startDate": "2027-01-01"},
            {"staffId": "S1"},
            "INVALID_PROFILE",
        ),
        (
            "PUT /payroll/profiles/{staffId}",
            {"baseMonthlyMinor": 1, "startDate": "2027-01-01", "payout": {"mode": "PROVIDER"}},
            {"staffId": "S1"},
            "INVALID_PROFILE",
        ),
        (
            "PUT /payroll/deduction-rules/{ruleId}",
            {"type": "FEE_ACCOUNT", "order": 1, "amountMinor": 1, "effectiveFrom": "2027-01-01"},
            {"ruleId": "X"},
            "INVALID_RULE",
        ),
        (
            "PUT /payroll/deduction-rules/{ruleId}",
            {
                "type": "BANDED",
                "order": 1,
                "bands": [{"uptoMinor": 5, "basisPoints": 1}],
                "effectiveFrom": "2027-01-01",
            },
            {"ruleId": "X"},
            "INVALID_RULE",
        ),
        ("POST /payroll/runs", {"period": "2027-13"}, None, "INVALID_PERIOD"),
    ],
)
def test_validation(
    office: Office, route: str, body: dict[str, Any], path: dict[str, str] | None, error: str
) -> None:
    assert office.bursar(route, body, path)[1]["error"] == error


def test_one_offs_need_reasons(office: Office) -> None:
    run_id = office.new_run()
    status, body = office.bursar(
        "POST /payroll/runs/{runId}/recalculate",
        {"oneOffs": [{"staffId": JOINER, "code": "BONUS", "amountMinor": 1, "reason": " "}]},
        {"runId": run_id},
    )
    assert (status, body["error"]) == (400, "INVALID_ONE_OFFS")


def test_everything_is_audited(office: Office) -> None:
    office.paid()
    actions = {from_item(a)["action"] for a in office.school.fh.scan(AUDIT_TABLE)}
    assert {
        "DEDUCTION_RULE_SAVED",
        "PAY_GRADE_SAVED",
        "PAY_PROFILE_SAVED",
        "PAYROLL_RUN_CREATED",
        "PAYROLL_RUN_SUBMITTED",
        "PAYROLL_RUN_APPROVED",
        "PAYROLL_RUN_PAID",
        "PAYSLIPS_PUBLISHED",
    } <= actions


def test_a_draft_cannot_be_approved_without_being_submitted(office: Office) -> None:
    run_id = office.new_run()
    assert (
        office.approver("POST /payroll/runs/{runId}/approve", path={"runId": run_id})[1]["error"]
        == "WRONG_STATE"
    )
    assert (
        office.approver("POST /payroll/runs/{runId}/reject", {"reason": "x"}, {"runId": run_id})[1][
            "error"
        ]
        == "WRONG_STATE"
    )
    assert office.run(run_id)["runStatus"] == "DRAFT"


# --- correction runs ----------------------------------------------------------------------


def _correction(office: Office, original: str, staff: list[str]) -> tuple[int, Any]:
    return office.bursar(
        "POST /payroll/runs", {"period": "2027-02", "correctionOf": original, "staffIds": staff}
    )


def test_a_correction_pays_only_its_one_off_lines(office: Office) -> None:
    original = office.paid()
    status, body = _correction(office, original, [TEACHER])
    assert status == 202, body
    run_id = body["runId"]
    office.payroll.compute(SID, run_id)
    assert {"staffId": TEACHER, "code": "NO_CORRECTION_LINES"} in office.run(run_id)["exceptions"]
    missed = {
        "staffId": TEACHER,
        "code": "OVERTIME",
        "amountMinor": 150_000,
        "reason": "February sports day, not paid",
    }
    office.bursar(
        "POST /payroll/runs/{runId}/recalculate", {"oneOffs": [missed]}, {"runId": run_id}
    )
    office.payroll.compute(SID, run_id)
    run = office.run(run_id)
    (slip,) = run["payslips"]
    assert (slip["staffId"], slip["netMinor"]) == (
        TEACHER,
        150_000,
    )  # no base pay, no recurring deductions
    office.bursar("POST /payroll/runs/{runId}/submit", path={"runId": run_id})
    assert office.approver("POST /payroll/runs/{runId}/approve", path={"runId": run_id})[0] == 200
    office.bursar(
        "POST /payroll/runs/{runId}/record-paid",
        {"paidOn": "2027-02-27", "bankReference": "EFT-0227"},
        {"runId": run_id},
    )
    assert office.postings()[f"{SID}:payslip:{run_id}:{TEACHER}:net"]["amountMinor"] == 150_000
    periods = office.call("GET /payroll/payslips", sub=TEACHER, groups="[staff]")[1]["payslips"]
    assert sorted(p["runId"] for p in periods) == sorted(
        [original, run_id]
    )  # both payslips for February
    assert (
        office.bursar("POST /payroll/runs/{runId}/close", path={"runId": run_id})[0] == 200
    )  # nothing withheld


@pytest.mark.parametrize(
    ("setup", "staff", "error"),
    [
        ("approved", [TEACHER], "NOT_CORRECTABLE"),
        ("paid", ["USR-nobody"], "INVALID_STAFF"),
        ("paid", [], "INVALID_STAFF"),
    ],
)
def test_corrections_follow_a_paid_run(
    office: Office, setup: str, staff: list[str], error: str
) -> None:
    original = office.paid() if setup == "paid" else office.approved()
    assert _correction(office, original, staff)[1]["error"] == error


def test_corrections_dont_free_the_month(office: Office) -> None:
    original = office.paid()
    _correction(office, original, [TEACHER])
    assert (
        office.bursar("POST /payroll/runs", {"period": "2027-02"})[1]["error"]
        == "RUN_EXISTS_FOR_PERIOD"
    )
