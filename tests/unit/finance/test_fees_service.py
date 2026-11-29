"""Fees end to end on moto: events -> projections; API -> schedules, rules, runs; issue."""

from __future__ import annotations

import json
from typing import Any

import boto3
import pytest

from finance.api import FinanceApi
from finance.billing_runs import BillingRuns
from finance.consumer import EventConsumer, FeeImportError, StudentNotYetKnownError
from finance.onboarding import onboard
from finance.store import account_pk, from_item, query_all, run_pk, students_pk
from tests.unit.aws import REGION
from tests.unit.finance.finance_harness import (
    AUDIT_TABLE,
    FINANCE_TABLE,
    LEDGER_TABLE,
    NOW,
    FinanceHarness,
)

SID = "SCH-001"
BUCKET = "school-ingestion-test"
ANN, BEN, CLEO = "STU-2025-00001", "STU-2026-00002", "STU-2026-00003"


class School:
    def __init__(self, fh: FinanceHarness) -> None:
        self.fh = fh
        self.s3 = boto3.client("s3", region_name=REGION)
        self.s3.create_bucket(Bucket=BUCKET)
        onboard(
            dynamodb=fh.dynamodb,
            school_id=SID,
            providers=(),
            currency="ZAR",
            ledger_table=LEDGER_TABLE,
            finance_table=FINANCE_TABLE,
            audit_table=AUDIT_TABLE,
            actor="admin",
            now=NOW,
        )
        self.consumer = EventConsumer(fh.dynamodb, self.s3, FINANCE_TABLE, BUCKET, now=lambda: NOW)
        self.runs = BillingRuns(fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, now=lambda: NOW)
        self.started: list[dict[str, str]] = []
        self.api = FinanceApi(
            fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, self.started.append, now=lambda: NOW
        )
        self.events = 0

    def event(
        self,
        detail_type: str,
        data: dict[str, Any],
        source: str = "school.records",
        event_id: str | None = None,
        school: str = SID,
    ) -> str:
        self.events += 1
        return self.consumer.handle(
            {
                "source": source,
                "detail-type": detail_type,
                "detail": {
                    "metadata": {"eventId": event_id or f"evt-{self.events}", "schoolId": school},
                    "data": data,
                },
            }
        )

    def enrol(
        self,
        student: str,
        grade: str,
        guardian: str | None,
        enrolled: str = "2026-01-15",
        year: int = 2027,
    ) -> None:
        self.event(
            "StudentEnrolled",
            {
                "studentId": student,
                "academicYear": year,
                "gradeCode": grade,
                "classCode": f"{grade}A",
                "guardianIds": [guardian] if guardian else [],
                "enrolmentDate": enrolled,
            },
        )
        if guardian:
            self.event(
                "GuardianLinked",
                {
                    "studentId": student,
                    "guardianId": guardian,
                    "relationship": "MOTHER",
                    "isPrimaryContact": True,
                },
            )

    def call(
        self,
        route: str,
        body: Any = None,
        path: dict[str, str] | None = None,
        groups: str = "[bursar]",
        school: str = SID,
        sub: str = "USR-bursar-1",
    ) -> tuple[int, Any]:
        claims = {"sub": sub, "custom:school_id": school, "cognito:groups": groups}
        result = self.api.handle(
            {
                "routeKey": route,
                "requestContext": {"authorizer": {"jwt": {"claims": claims}}},
                "pathParameters": path or {},
                "body": json.dumps(body) if body is not None else None,
            }
        )
        return result["statusCode"], json.loads(result["body"])

    def publish_fees(self, term: str = "2027-T1") -> int:
        status, body = self.call(
            "POST /fees/schedules/{termCode}/drafts",
            {
                "grades": {
                    "4": {
                        "items": [
                            {"code": "TUITION", "amountMinor": 1_200_000},
                            {"code": "LEVY", "amountMinor": 100_000},
                        ]
                    },
                    "2": {
                        "items": [
                            {"code": "TUITION", "amountMinor": 1_000_000},
                            {"code": "LEVY", "amountMinor": 100_000},
                        ]
                    },
                }
            },
            {"termCode": term},
        )
        assert status == 201, body
        status, _ = self.call(
            "POST /fees/schedules/{termCode}/publish",
            {"version": body["version"]},
            {"termCode": term},
        )
        assert status == 200
        return int(body["version"])

    def sibling_rule(self) -> None:
        status, body = self.call(
            "PUT /fees/discount-rules/{ruleId}",
            {"type": "SIBLING", "appliesTo": ["TUITION"], "siblingRates": {"2": 1000}},
            {"ruleId": "SIBLING"},
        )
        assert status == 200, body

    def run(self, term: str = "2027-T1", version: int = 1) -> str:
        status, body = self.call(
            "POST /fees/billing-runs", {"termCode": term, "scheduleVersion": version}
        )
        assert status == 202, body
        self.runs.compute(SID, body["runId"])
        return str(body["runId"])

    def preview(self, run_id: str) -> dict[str, Any]:
        status, body = self.call("GET /fees/billing-runs/{runId}/preview", path={"runId": run_id})
        assert status == 200, body
        return body  # type: ignore[no-any-return]

    def issue(self, run_id: str) -> int:
        status, body = self.call("POST /fees/billing-runs/{runId}/issue", path={"runId": run_id})
        assert status == 202, body
        return self.runs.issue(SID, run_id)

    def student(self, student_id: str) -> dict[str, Any]:
        item = self.fh.item(FINANCE_TABLE, students_pk(SID), student_id)
        assert item is not None
        return from_item(item)

    def account(self, student_id: str) -> dict[str, Any]:
        item = self.fh.item(FINANCE_TABLE, account_pk(SID, student_id), "META")
        assert item is not None
        return from_item(item)


@pytest.fixture
def school(fh: FinanceHarness) -> School:
    return School(fh)


# --- events -> projections ---------------------------------------------------------------


def test_enrolment_opens_a_fee_account(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    student = school.student(ANN)
    assert (
        student["gradeCode"],
        student["classCode"],
        student["active"],
        student["primaryGuardianId"],
    ) == ("4", "4A", True, "GRD-1")
    assert school.account(ANN) == {
        "PK": account_pk(SID, ANN),
        "SK": "META",
        "accountId": f"ACC-{ANN}",
        "studentId": ANN,
        "currency": "ZAR",
        "balanceMinor": 0,
        "accountStatus": "OPEN",
    }


def test_redelivered_events_change_nothing(school: School) -> None:
    data = {
        "studentId": ANN,
        "academicYear": 2027,
        "gradeCode": "4",
        "classCode": "4A",
        "guardianIds": ["GRD-1"],
        "enrolmentDate": "2026-01-15",
    }
    assert school.event("StudentEnrolled", data, event_id="evt-same") == "applied"
    school.event(
        "ClassAssignmentChanged",
        {"studentId": ANN, "academicYear": 2027, "fromClassCode": "4A", "toClassCode": "4B"},
    )
    assert school.event("StudentEnrolled", data, event_id="evt-same") == "duplicate"
    assert school.student(ANN)["classCode"] == "4B"  # the replay didn't undo the class change


def test_events_for_unknown_students_are_retried(school: School) -> None:
    with pytest.raises(StudentNotYetKnownError):
        school.event(
            "GuardianLinked",
            {
                "studentId": ANN,
                "guardianId": "GRD-1",
                "relationship": "FATHER",
                "isPrimaryContact": True,
            },
            event_id="evt-early",
        )
    school.enrol(ANN, "4", None)
    assert (
        school.event(
            "GuardianLinked",
            {
                "studentId": ANN,
                "guardianId": "GRD-1",
                "relationship": "FATHER",
                "isPrimaryContact": True,
            },
            event_id="evt-early",
        )
        == "applied"
    )
    assert school.student(ANN)["primaryGuardianId"] == "GRD-1"


def test_withdrawal_and_class_change(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    school.event(
        "ClassAssignmentChanged",
        {"studentId": ANN, "academicYear": 2027, "fromClassCode": "4A", "toClassCode": "4C"},
    )
    school.event(
        "StudentWithdrawn",
        {"studentId": ANN, "effectiveDate": "2027-03-31", "reasonCode": "TRANSFER"},
    )
    student = school.student(ANN)
    assert (student["classCode"], student["active"], student["withdrawnOn"]) == (
        "4C",
        False,
        "2027-03-31",
    )


def test_imported_fee_schedules_become_drafts(school: School) -> None:
    rows = [
        {
            "grade_code": "4",
            "term_code": "2027-T1",
            "fee_item": "TUITION",
            "amount_cents": 1_200_000,
            "currency": "ZAR",
        },
        {
            "grade_code": "4",
            "term_code": "2027-T1",
            "fee_item": "LUNCH",
            "amount_cents": 150_000,
            "currency": "ZAR",
        },
        {
            "grade_code": "R",
            "term_code": "2027-T2",
            "fee_item": "TUITION",
            "amount_cents": 800_000,
            "currency": "ZAR",
        },
    ]
    key = f"processed/fee_schedule/{SID}/imp-1/valid.jsonl"
    school.s3.put_object(
        Bucket=BUCKET, Key=key, Body="\n".join(json.dumps(r) for r in rows).encode()
    )
    data = {
        "importId": "imp-1",
        "datasetType": "FEE_SCHEDULE",
        "validRecordsKey": key,
        "uploadedBy": "USR-bursar-1",
    }
    assert school.event("ImportCompleted", data, source="school.ingestion") == "applied"
    _, body = school.call("GET /fees/schedules/{termCode}", path={"termCode": "2027-T1"})
    (draft,) = body["versions"]
    assert (draft["status"], draft["source"]) == ("DRAFT", "import:imp-1")
    assert draft["grades"]["4"]["items"] == [
        {"code": "TUITION", "amountMinor": 1_200_000, "mandatory": True},
        {
            "code": "LUNCH",
            "amountMinor": 150_000,
            "mandatory": True,
        },  # every import is mandatory until edited
    ]
    assert (
        school.call("GET /fees/schedules/{termCode}", path={"termCode": "2027-T2"})[1]["versions"][
            0
        ]["version"]
        == 1
    )


def test_an_import_in_another_currency_is_refused(school: School) -> None:
    key = f"processed/fee_schedule/{SID}/imp-2/valid.jsonl"
    school.s3.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=json.dumps(
            {
                "grade_code": "4",
                "term_code": "2027-T1",
                "fee_item": "TUITION",
                "amount_cents": 1,
                "currency": "USD",
            }
        ).encode(),
    )
    with pytest.raises(FeeImportError, match="currency"):
        school.event(
            "ImportCompleted",
            {"importId": "imp-2", "datasetType": "FEE_SCHEDULE", "validRecordsKey": key},
            source="school.ingestion",
        )


# --- a whole term: schedule, rules, run, preview, issue -----------------------------------


def test_a_term_from_schedule_to_issued_invoices(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1", "2025-01-15")
    school.enrol(BEN, "2", "GRD-1")
    school.sibling_rule()
    version = school.publish_fees()
    run_id = school.run(version=version)
    assert school.started == [{"action": "compute", "schoolId": SID, "runId": run_id}]

    preview = school.preview(run_id)
    assert (
        preview["runStatus"],
        preview["grossMinor"],
        preview["discountMinor"],
        preview["netMinor"],
    ) == ("PREVIEW_READY", 2_400_000, 100_000, 2_300_000)
    assert preview["discountByType"] == {"SIBLING": 100_000}
    ben = next(d for d in preview["drafts"] if d["studentId"] == BEN)
    assert {
        "itemCode": "TUITION",
        "amountMinor": -100_000,
        "ruleId": "SIBLING",
        "ruleVersion": 1,
        "discountType": "SIBLING",
    } in ben["lines"]

    assert school.issue(run_id) == 2
    assert school.preview(run_id)["runStatus"] == "ISSUED"
    assert school.account(ANN)["balanceMinor"] == 1_300_000
    assert school.account(BEN)["balanceMinor"] == 1_000_000
    invoice = from_item(
        school.fh.item(FINANCE_TABLE, account_pk(SID, BEN), f"INVOICE#INV-{run_id}-{BEN}")
    )  # type: ignore[arg-type]
    assert (
        invoice["amountMinor"],
        invoice["outstandingMinor"],
        invoice["dueDate"],
        invoice["invoiceStatus"],
    ) == (1_000_000, 1_000_000, "2027-03-03", "OPEN")
    assert invoice["GSI1PK"] == f"SCHOOL#{SID}#OPEN_INVOICES"

    # InvoiceIssued: exactly the catalogue's fields; the discount total, never which discount.
    events = sorted(
        (json.loads(i["detail"]["S"]) for i in school.fh.outbox()),
        key=lambda e: e["data"]["studentId"],
    )
    assert [e["data"]["studentId"] for e in events] == [ANN, BEN]
    assert events[1]["data"] == {
        "invoiceId": f"INV-{run_id}-{BEN}",
        "accountId": f"ACC-{BEN}",
        "studentId": BEN,
        "termCode": "2027-T1",
        "billingRunId": run_id,
        "grossCents": 1_100_000,
        "discountCents": 100_000,
        "amountCents": 1_000_000,
        "currency": "ZAR",
        "dueDate": "2027-03-03",
    }
    assert "SIBLING" not in json.dumps(events)

    actions = sorted(from_item(a)["action"] for a in school.fh.scan(AUDIT_TABLE))
    assert actions == [
        "BILLING_RUN_CREATED",
        "BILLING_RUN_ISSUED",
        "DISCOUNT_RULE_SAVED",
        "FEE_SCHEDULE_DRAFTED",
        "FEE_SCHEDULE_PUBLISHED",
        "SCHOOL_ONBOARDED",
    ]


def test_a_term_cannot_be_billed_twice(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    version = school.publish_fees()
    run_id = school.run(version=version)
    school.issue(run_id)
    assert school.call(
        "POST /fees/billing-runs", {"termCode": "2027-T1", "scheduleVersion": version}
    ) == (409, {"error": "RUN_ALREADY_ISSUED"})
    assert school.call("POST /fees/billing-runs/{runId}/issue", path={"runId": run_id}) == (
        409,
        {"error": "RUN_NOT_READY"},
    )
    assert school.runs.issue(SID, run_id) == 0  # a late worker retry issues nothing
    assert len(school.fh.outbox()) == 1


def test_an_interrupted_issue_resumes(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    school.enrol(BEN, "2", "GRD-2")
    run_id = school.run(version=school.publish_fees())
    school.call("POST /fees/billing-runs/{runId}/issue", path={"runId": run_id})
    draft = from_item(school.fh.item(FINANCE_TABLE, run_pk(SID, run_id), f"DRAFT#{ANN}"))  # type: ignore[arg-type]
    meta = from_item(school.fh.item(FINANCE_TABLE, run_pk(SID, run_id), "META"))  # type: ignore[arg-type]
    school.runs._issue_one(
        SID, meta, draft, "ZAR", "2027-03-03", NOW
    )  # the worker died after one student
    assert school.runs.issue(SID, run_id) == 1  # the retry issues only the other
    assert len(school.fh.outbox()) == 2
    assert school.account(ANN)["balanceMinor"] == 1_300_000  # not billed twice


def test_recomputing_drops_stale_drafts(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    school.enrol(BEN, "2", "GRD-2")
    version = school.publish_fees()
    run_id = school.run(version=version)
    school.event(
        "StudentWithdrawn",
        {"studentId": BEN, "effectiveDate": "2027-01-10", "reasonCode": "TRANSFER"},
    )
    status, body = school.call(
        "POST /fees/billing-runs", {"termCode": "2027-T1", "scheduleVersion": version}
    )
    assert (status, body["runId"], body["created"]) == (202, run_id, False)
    school.runs.compute(SID, run_id)
    assert [d["studentId"] for d in school.preview(run_id)["drafts"]] == [ANN]
    assert school.issue(run_id) == 1  # Ben's draft from the first compute is never issued
    assert school.account(BEN)["balanceMinor"] == 0


def test_late_enrolment_after_issue_is_flagged(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1")
    run_id = school.run(version=school.publish_fees())
    school.issue(run_id)
    school.enrol(CLEO, "2", "GRD-3", "2027-02-10")
    assert school.preview(run_id)["lateAdditions"] == [CLEO]
    assert school.account(CLEO)["balanceMinor"] == 0  # the bursar invoices them separately


def test_staff_children_and_family_overrides(school: School) -> None:
    school.enrol(ANN, "4", "GRD-1", "2025-01-15")
    school.enrol(CLEO, "2", "GRD-2")  # separated parents: a different primary contact
    school.sibling_rule()
    assert (
        school.call(
            "PUT /fees/discount-rules/{ruleId}",
            {"type": "STAFF_CHILD", "appliesTo": ["TUITION"], "basisPoints": 5000},
            {"ruleId": "STAFF"},
        )[0]
        == 200
    )
    school.fh.dynamodb.put_item(
        TableName=FINANCE_TABLE,
        Item={  # a pay profile, as payroll will write it
            "PK": {"S": f"SCHOOL#{SID}#PAY_PROFILES"},
            "SK": {"S": "STF-1"},
            "guardianIds": {"L": [{"S": "GRD-2"}]},
            "startDate": {"S": "2026-01-01"},
        },
    )
    status, body = school.call(
        "PUT /fees/families/{familyId}", {"studentIds": [ANN, CLEO]}, {"familyId": "FAM-SMITH"}
    )
    assert (status, body["studentIds"]) == (200, [ANN, CLEO])
    preview = school.preview(school.run(version=school.publish_fees()))
    cleo = next(d for d in preview["drafts"] if d["studentId"] == CLEO)
    # Cleo: second child of the overridden family AND a staff child: BEST_SINGLE keeps staff 50%.
    assert [(line["ruleId"], line["amountMinor"]) for line in cleo["lines"] if line["ruleId"]] == [
        ("STAFF", -500_000)
    ]


# --- access and validation ----------------------------------------------------------------


def test_access_rules(school: School) -> None:
    version = school.publish_fees()
    run_id = school.run(version=version)
    assert school.call(
        "POST /fees/billing-runs/{runId}/issue", path={"runId": run_id}, groups="[parent]"
    ) == (403, {"error": "FORBIDDEN"})
    assert (
        school.call(
            "POST /fees/billing-runs/{runId}/issue",
            path={"runId": run_id},
            groups="[finance_approver]",
        )[0]
        == 403
    )
    assert (
        school.call(
            "GET /fees/billing-runs/{runId}/preview",
            path={"runId": run_id},
            groups="[finance_approver]",
        )[0]
        == 200
    )
    assert school.call(
        "GET /fees/billing-runs/{runId}/preview", path={"runId": run_id}, school="SCH-002"
    ) == (404, {"error": "NOT_FOUND"})
    no_claims = school.api.handle({"routeKey": "POST /fees/billing-runs", "requestContext": {}})
    assert no_claims["statusCode"] == 401


def test_validation(school: School) -> None:
    assert school.call(
        "POST /fees/schedules/{termCode}/drafts", {"grades": {}}, {"termCode": "2027-1"}
    ) == (400, {"error": "INVALID_TERM"})
    status, body = school.call(
        "POST /fees/schedules/{termCode}/drafts",
        {"grades": {"4": {"items": [{"code": "tuition", "amountMinor": 5}]}}},
        {"termCode": "2027-T1"},
    )
    assert (status, body["error"]) == (400, "INVALID_FEE_DATA")
    assert "upper-case" in body["detail"]
    version = school.publish_fees()
    assert school.call(
        "POST /fees/schedules/{termCode}/publish", {"version": version}, {"termCode": "2027-T1"}
    ) == (409, {"error": "NOT_A_DRAFT"})
    school.call(
        "POST /fees/schedules/{termCode}/drafts",
        {"grades": {"4": {"items": [{"code": "TUITION", "amountMinor": 5}]}}},
        {"termCode": "2027-T2"},
    )
    assert school.call(
        "POST /fees/billing-runs", {"termCode": "2027-T2", "scheduleVersion": 1}
    ) == (400, {"error": "SCHEDULE_NOT_PUBLISHED"})
    assert (
        school.call("PUT /fees/families/{familyId}", {"studentIds": [ANN]}, {"familyId": "smiths"})[
            0
        ]
        == 400
    )
    assert (
        school.call(
            "PUT /fees/discount-rules/{ruleId}",
            {"type": "MANUAL", "appliesTo": ["TUITION"], "basisPoints": 100},
            {"ruleId": "B1"},
        )[1]["error"]
        == "INVALID_FEE_DATA"
    )
    raw = school.api.handle(
        {
            "routeKey": "POST /fees/billing-runs",
            "requestContext": {
                "authorizer": {
                    "jwt": {
                        "claims": {
                            "sub": "u",
                            "custom:school_id": SID,
                            "cognito:groups": "[bursar]",
                        }
                    }
                }
            },
            "body": "{nope",
        }
    )
    assert raw["statusCode"] == 400


def test_published_schedules_are_immutable(school: School) -> None:
    version = school.publish_fees()
    before = school.call("GET /fees/schedules/{termCode}", path={"termCode": "2027-T1"})[1]
    school.call(
        "POST /fees/schedules/{termCode}/publish", {"version": version}, {"termCode": "2027-T1"}
    )
    assert school.call("GET /fees/schedules/{termCode}", path={"termCode": "2027-T1"})[1] == before
    assert (
        query_all(school.fh.dynamodb, FINANCE_TABLE, f"SCHOOL#{SID}#SCHEDULE#2027-T1")[0]["status"]
        == "PUBLISHED"
    )


def test_two_racing_workers_bill_a_student_once(school: School) -> None:
    """Lambda can retry an async invocation while the first is still running: both
    workers read the same draft before either marks it issued."""
    school.enrol(ANN, "4", "GRD-1")
    run_id = school.run(version=school.publish_fees())
    school.call("POST /fees/billing-runs/{runId}/issue", path={"runId": run_id})
    stale_draft = from_item(school.fh.item(FINANCE_TABLE, run_pk(SID, run_id), f"DRAFT#{ANN}"))  # type: ignore[arg-type]
    meta = from_item(school.fh.item(FINANCE_TABLE, run_pk(SID, run_id), "META"))  # type: ignore[arg-type]
    assert school.runs._issue_one(SID, meta, stale_draft, "ZAR", "2027-03-03", NOW) is True
    assert school.runs._issue_one(SID, meta, stale_draft, "ZAR", "2027-03-03", NOW) is False
    assert school.account(ANN)["balanceMinor"] == 1_300_000
    assert len(school.fh.outbox()) == 1
