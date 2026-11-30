"""School settings (PUT /finance/config and approval) and stuck-posting recovery."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from finance.handlers.posting_worker import posting_reference
from finance.ops import outbox_records, requeue_message, stuck_postings
from finance.outbox_publish import publish
from finance.postings import Posting, PostingStatus, new_posting_put
from finance.store import from_item, query_all
from tests.unit.finance.finance_harness import AUDIT_TABLE, FINANCE_TABLE, NOW, FinanceHarness
from tests.unit.finance.test_fees_service import ANN, SID, School
from tests.unit.finance.test_reconciliation_and_credit_notes import Books

ADMIN, APPROVER = (
    {"sub": "USR-admin-1", "groups": "[admin]"},
    {"sub": "USR-approver-1", "groups": "[finance_approver]"},
)


@pytest.fixture
def school(fh: FinanceHarness) -> School:
    return School(fh)


def _put(school: School, changes: dict[str, Any], who: dict[str, str] = ADMIN) -> tuple[int, Any]:
    return school.call("PUT /finance/config", changes, **who)


# --- school settings ----------------------------------------------------------------------


def test_ordinary_changes_apply_at_once_as_a_new_version(school: School) -> None:
    status, body = _put(school, {"invoiceDueDays": 14, "overdueReminderDays": [3, 10]})
    assert (status, body["status"], body["version"]) == (200, "APPLIED", 2)
    config = school.call("GET /finance/config", **ADMIN)[1]["config"]
    assert (
        config["version"],
        config["invoiceDueDays"],
        config["overdueReminderDays"],
        config["changedBy"],
    ) == (2, 14, [3, 10], "USR-admin-1")
    assert config["currency"] == "ZAR"  # everything else carried over
    school.enrol(ANN, "4", "GRD-1")
    school.issue(school.run(version=school.publish_fees()))
    (invoice,) = query_all(
        school.fh.dynamodb, FINANCE_TABLE, f"SCHOOL#{SID}#ACCOUNT#{ANN}", "INVOICE#"
    )
    assert invoice["dueDate"] == "2027-02-15"  # the next run uses the new setting


@pytest.mark.parametrize(
    "changes",
    [
        {"manualAdjustmentApprovalThresholdMinor": 500_000},
        {"allowOnlinePrepayment": True},
        {"payoutMode": "RECORD_ONLY"},
    ],
)
def test_weakening_a_control_needs_someone_else(school: School, changes: dict[str, Any]) -> None:
    status, body = _put(school, changes)
    assert (status, body["status"]) == (202, "PENDING_APPROVAL")
    waiting = school.call("GET /finance/config", **ADMIN)[1]
    assert waiting["config"]["version"] == 1  # not yet
    assert [(p["changeId"], p["changes"]) for p in waiting["pending"]] == [
        (body["changeId"], changes)
    ]
    route = "POST /finance/config/{changeId}/approve"
    assert (
        school.call(
            route,
            path={"changeId": body["changeId"]},
            sub="USR-admin-1",
            groups="[admin finance_approver]",
        )[1]["error"]
        == "SELF_APPROVAL"
    )
    assert school.call(route, path={"changeId": body["changeId"]}, **APPROVER)[1] == {
        "changeId": body["changeId"],
        "status": "APPLIED",
        "version": 2,
    }
    after = school.call("GET /finance/config", **ADMIN)[1]
    config = after["config"]
    assert after["pending"] == []  # approved: no longer waiting
    assert all(config[k] == v for k, v in changes.items())
    assert config["approvedBy"] == "USR-approver-1"


def test_a_stale_approval_cannot_overwrite_newer_settings(school: School) -> None:
    first = _put(school, {"allowOnlinePrepayment": True})[1]
    second = _put(school, {"manualAdjustmentApprovalThresholdMinor": 1_000})[1]
    school.call(
        "POST /finance/config/{changeId}/approve", path={"changeId": second["changeId"]}, **APPROVER
    )
    stale = school.call(
        "POST /finance/config/{changeId}/approve", path={"changeId": first["changeId"]}, **APPROVER
    )
    assert (stale[0], stale[1]["error"]) == (409, "STALE_CHANGE")


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"currency": "MWK"}, "NOT_CHANGEABLE"),
        ({"paymentProviders": ["PAYSTACK"]}, "NOT_CHANGEABLE"),
        ({"payoutMode": "PROVIDER"}, "INVALID_CONFIG"),  # no payout provider exists
        ({"payoutProvider": "somepay"}, "INVALID_CONFIG"),
        ({"discountStacking": "SOMETIMES"}, "INVALID_CONFIG"),
        ({"maxTotalDiscountPercent": 101}, "INVALID_CONFIG"),
        ({"overdueReminderDays": [7, 7]}, "INVALID_CONFIG"),
        ({"invoiceDueDays": True}, "INVALID_CONFIG"),
        ({"favouriteColour": "blue"}, "UNKNOWN_SETTING"),
        ({}, "INVALID_CONFIG"),
    ],
)
def test_settings_are_validated(school: School, changes: dict[str, Any], error: str) -> None:
    assert _put(school, changes)[1]["error"] == error


def test_who_may_change_settings(school: School) -> None:
    assert (
        _put(school, {"invoiceDueDays": 14}, {"sub": "USR-bursar-1", "groups": "[bursar]"})[0]
        == 403
    )
    assert school.call("GET /finance/config", groups="[bursar]")[0] == 200
    assert school.call("GET /finance/config", groups="[parent]")[0] == 403


def test_changes_are_audited(school: School) -> None:
    change = _put(school, {"allowOnlinePrepayment": True})[1]
    school.call(
        "POST /finance/config/{changeId}/approve", path={"changeId": change["changeId"]}, **APPROVER
    )
    actions = [from_item(a)["action"] for a in school.fh.scan(AUDIT_TABLE)]
    assert {"CONFIG_CHANGE_REQUESTED", "CONFIG_CHANGE_APPROVED"} <= set(actions)


# --- stuck postings -----------------------------------------------------------------------


@pytest.fixture
def books(fh: FinanceHarness) -> Books:
    return Books(fh)


def _pending(books: Books, posting_id: str, age: timedelta) -> None:
    posting = Posting(SID, posting_id, 25_000, "ZAR", f"{SID}:EXTERNAL", f"{SID}:CASH")
    put = new_posting_put(FINANCE_TABLE, posting, NOW - age)["Put"]
    books.fh.dynamodb.put_item(TableName=FINANCE_TABLE, Item=put["Item"])


def test_reconciliation_reports_postings_stuck_in_pending(books: Books) -> None:
    _pending(books, f"{SID}:other-income:STUCK", timedelta(hours=2))  # the pipe never queued it
    _pending(books, f"{SID}:other-income:FRESH", timedelta(minutes=10))  # still on its way
    report = books.reconcile()
    assert report["stuck_pending"] == [f"{SID}:other-income:STUCK"]
    assert report["mismatches"] == 1
    assert ("ReconciliationMismatch", {}) in books.fh.metrics.counts


def test_a_requeued_posting_is_applied_once(books: Books) -> None:
    _pending(books, f"{SID}:other-income:STUCK", timedelta(hours=2))
    (item,) = stuck_postings(books.fh.dynamodb, FINANCE_TABLE, SID, NOW)
    message = requeue_message(item)
    assert posting_reference(message) == (SID, f"{SID}:other-income:STUCK")  # what the worker reads
    school_id, posting_id = posting_reference(message)
    assert books.worker.process(school_id, posting_id) is PostingStatus.POSTED
    assert (
        books.worker.process(school_id, posting_id) is PostingStatus.POSTED
    )  # requeued twice: still once
    assert (
        books.fh.item("FinancialLedger", f"EVENT#{posting_id}", f"EVENT#{posting_id}") is not None
    )
    assert stuck_postings(books.fh.dynamodb, FINANCE_TABLE, SID, NOW) == []
    assert books.reconcile()["stuck_pending"] == []


def test_outbox_events_can_be_republished(books: Books) -> None:
    books.cash(500_000, "R-1")  # publishes PaymentSettled through the outbox
    records = outbox_records(books.fh.dynamodb, FINANCE_TABLE, NOW - timedelta(hours=1))
    assert {
        json.loads(r["dynamodb"]["NewImage"]["detail"]["S"])["metadata"]["schoolId"]
        for r in records
    } == {SID}
    assert outbox_records(books.fh.dynamodb, FINANCE_TABLE, NOW + timedelta(hours=1)) == []

    class Events:
        def __init__(self) -> None:
            self.entries: list[dict[str, Any]] = []

        def put_events(self, Entries: list[dict[str, Any]]) -> dict[str, Any]:
            self.entries += Entries
            return {"FailedEntryCount": 0, "Entries": [{"EventId": "x"} for _ in Entries]}

    events = Events()
    assert "PaymentSettled" in publish(events, records, "SchoolEventBus")
    assert all(e["Source"] == "school.finance" for e in events.entries)
