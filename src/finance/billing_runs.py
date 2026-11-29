"""Billing runs (spec 5.4): create -> compute (preview) -> issue.

- One run per school and term: a lock item is written with the run, so a term can't be
  billed twice. Asking again before it's issued recomputes the same run.
- Each compute has a fresh computeId and stamps its drafts with it; issuing uses only
  drafts with the run's current computeId, so stale drafts can never be issued.
- Issuing is per student, one transaction each: the invoice, the account balance, the
  draft's issued marker and the InvoiceIssued outbox event. Resumable: an invoice that
  already exists is skipped.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from ulid import ULID

from finance.events import iso_ms
from finance.fees.billing import preview_run
from finance.fees.families import resolve_families
from finance.fees.model import FeeError, Student
from finance.outbox import new_event, outbox_put
from finance.store import (
    DynamoClient,
    account_id,
    account_pk,
    active_rules,
    audit_put,
    fee_settings,
    get,
    invoice_id,
    key,
    latest_config,
    latest_issued_key,
    new_id,
    overrides_pk,
    pay_profiles_pk,
    query_all,
    run_pk,
    schedule_from,
    schedule_pk,
    students_pk,
    term_lock_key,
    to_item,
    version_sk,
)


class BillingRunError(ValueError):
    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.code, self.status = code, status


def staff_guardian_ids(dynamodb: DynamoClient, table: str, sid: str, on: date) -> frozenset[str]:
    """Guardians who are active staff on a date (pay profiles, written by payroll in
    phase f). After a staff member's end date, their children lose the discount."""
    staff: set[str] = set()
    day = on.isoformat()
    for profile in query_all(dynamodb, table, pay_profiles_pk(sid)):
        if profile.get("startDate", "") <= day and (
            not profile.get("endDate") or day <= profile["endDate"]
        ):
            staff.update(profile.get("guardianIds", []))
    return frozenset(staff)


@dataclass
class BillingRuns:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def _transact(self, items: list[dict[str, Any]], code: str) -> None:
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise BillingRunError(code) from None
            raise

    # --- api: create (or recompute) --------------------------------------------------------

    def request_run(
        self, sid: str, term: str, schedule_version: int, actor: str
    ) -> tuple[str, bool]:
        """Returns (runId, created). The caller then starts compute()."""
        schedule = get(
            self.dynamodb, self.table, schedule_pk(sid, term), version_sk(schedule_version)
        )
        if schedule is None or schedule["status"] != "PUBLISHED":
            raise BillingRunError("SCHEDULE_NOT_PUBLISHED", 400)
        now = self.now()
        lock = get(self.dynamodb, self.table, term_lock_key(sid, term)["PK"]["S"], "BILLING_RUN")
        values = {
            ":status": "COMPUTING",
            ":v": schedule_version,
            ":cid": str(ULID()),
            ":now": iso_ms(now),
        }
        if lock:
            run_id = lock["runId"]
            self._transact(
                [
                    {
                        "Update": {
                            "TableName": self.table,
                            "Key": key(run_pk(sid, run_id), "META"),
                            "UpdateExpression": (
                                "SET runStatus = :status, scheduleVersion = :v, "
                                "computeId = :cid, updatedAt = :now"
                            ),
                            "ConditionExpression": "runStatus IN (:ready, :failed)",
                            "ExpressionAttributeValues": to_item(
                                {**values, ":ready": "PREVIEW_READY", ":failed": "FAILED"}
                            ),
                        }
                    },
                    audit_put(
                        self.audit_table,
                        sid,
                        actor=actor,
                        action="BILLING_RUN_RECOMPUTED",
                        target=f"billing-run:{run_id}",
                        before=lock,
                        after=values,
                        now=now,
                    ),
                ],
                "RUN_ALREADY_ISSUED",
            )
            return run_id, False
        run_id = new_id("BRUN")
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {**term_lock_key(sid, term), **to_item({"runId": run_id})},
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(run_pk(sid, run_id), "META"),
                            **to_item(
                                {
                                    "runId": run_id,
                                    "termCode": term,
                                    "runStatus": "COMPUTING",
                                    "scheduleVersion": schedule_version,
                                    "computeId": values[":cid"],
                                    "createdBy": actor,
                                    "createdAt": iso_ms(now),
                                }
                            ),
                        },
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="BILLING_RUN_CREATED",
                    target=f"billing-run:{run_id}",
                    before=None,
                    after={"term": term, "scheduleVersion": schedule_version},
                    now=now,
                ),
            ],
            "RUN_EXISTS_FOR_TERM",  # a concurrent request created it first
        )
        return run_id, True

    # --- worker: compute the preview --------------------------------------------------------------

    def compute(self, sid: str, run_id: str) -> None:
        run = get(self.dynamodb, self.table, run_pk(sid, run_id), "META")
        if run is None or run["runStatus"] != "COMPUTING":
            return  # superseded or already done
        now = self.now()
        try:
            config = latest_config(self.dynamodb, self.table, sid)
            schedule_item = get(
                self.dynamodb,
                self.table,
                schedule_pk(sid, run["termCode"]),
                version_sk(run["scheduleVersion"]),
            )
            if schedule_item is None:
                raise FeeError("the run's schedule version is missing")
            students = [
                Student(
                    s["SK"],
                    s["gradeCode"],
                    s.get("classCode"),
                    s["enrolmentDate"],
                    tuple(sorted(s.get("guardianIds", set()))),
                    frozenset(s.get("optionalItems", [])),
                )
                for s in query_all(self.dynamodb, self.table, students_pk(sid))
                if s.get("active")
            ]
            primary = {
                s["SK"]: s.get("primaryGuardianId")
                for s in query_all(self.dynamodb, self.table, students_pk(sid))
            }
            overrides = {
                o["SK"]: o["familyId"]
                for o in query_all(self.dynamodb, self.table, overrides_pk(sid))
                if o.get("familyId")
            }
            preview = preview_run(
                students,
                schedule_from(schedule_item, sid),
                active_rules(self.dynamodb, self.table, sid),
                resolve_families(students, primary, overrides),
                staff_guardian_ids(self.dynamodb, self.table, sid, now.date()),
                term_code=run["termCode"],
                settings=fee_settings(config),
            )
        except (FeeError, LookupError) as exc:
            self._finish_compute(sid, run, {"runStatus": "FAILED", "failure": str(exc)})
            return
        for student_id, draft in preview.drafts.items():
            self.dynamodb.put_item(
                TableName=self.table,
                Item={
                    **key(run_pk(sid, run_id), f"DRAFT#{student_id}"),
                    **to_item(
                        {
                            "studentId": student_id,
                            "computeId": run["computeId"],
                            "grossMinor": draft.gross_minor,
                            "discountMinor": draft.discount_minor,
                            "netMinor": draft.net_minor,
                            "lines": json.dumps(
                                [
                                    {
                                        "itemCode": line.item_code,
                                        "amountMinor": line.amount_minor,
                                        "ruleId": line.rule_id,
                                        "ruleVersion": line.rule_version,
                                        "discountType": line.discount_type.value
                                        if line.discount_type
                                        else None,
                                    }
                                    for line in draft.lines
                                ]
                            ),
                        }
                    ),
                },
            )
        self._finish_compute(
            sid,
            run,
            {
                "runStatus": "PREVIEW_READY",
                "grossMinor": preview.gross_minor,
                "discountMinor": preview.discount_minor,
                "netMinor": preview.net_minor,
                "discountByType": preview.discount_by_type,
                "exceptions": [{"studentId": s, "code": c.value} for s, c in preview.exceptions],
                "draftCount": len(preview.drafts),
            },
        )

    def _finish_compute(self, sid: str, run: dict[str, Any], fields: dict[str, Any]) -> None:
        names = {f"#f{i}": name for i, name in enumerate(fields)}
        values = {f":v{i}": value for i, value in enumerate(fields.values())}
        try:
            self.dynamodb.update_item(
                TableName=self.table,
                Key=key(run_pk(sid, run["runId"]), "META"),
                UpdateExpression="SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(fields))),
                ConditionExpression="computeId = :cid",  # a newer compute supersedes this one
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=to_item({**values, ":cid": run["computeId"]}),
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    # --- api: start issuing; worker: issue ----------------------------------------------

    def request_issue(self, sid: str, run_id: str, actor: str) -> None:
        now = self.now()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(run_pk(sid, run_id), "META"),
                        "UpdateExpression": (
                            "SET runStatus = :issuing, issuedBy = :actor, updatedAt = :now"
                        ),
                        "ConditionExpression": "runStatus = :ready",
                        "ExpressionAttributeValues": to_item(
                            {
                                ":issuing": "ISSUING",
                                ":ready": "PREVIEW_READY",
                                ":actor": actor,
                                ":now": iso_ms(now),
                            }
                        ),
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="BILLING_RUN_ISSUED",
                    target=f"billing-run:{run_id}",
                    before="PREVIEW_READY",
                    after="ISSUING",
                    now=now,
                ),
            ],
            "RUN_NOT_READY",
        )

    def issue(self, sid: str, run_id: str) -> int:
        """Issues every remaining draft. Returns how many invoices this call issued."""
        run = get(self.dynamodb, self.table, run_pk(sid, run_id), "META")
        if run is None or run["runStatus"] != "ISSUING":
            return 0
        config = latest_config(self.dynamodb, self.table, sid)
        now = self.now()
        due = (now.date() + timedelta(days=config["invoiceDueDays"])).isoformat()
        issued = 0
        for draft in query_all(self.dynamodb, self.table, run_pk(sid, run_id), "DRAFT#"):
            if draft["computeId"] != run["computeId"] or draft.get("issuedAt"):
                continue
            if self._issue_one(sid, run, draft, config["currency"], due, now):
                issued += 1
        self.dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(run_pk(sid, run_id), "META"),
                        "UpdateExpression": "SET runStatus = :issued, issuedAt = :now",
                        "ExpressionAttributeValues": to_item(
                            {":issued": "ISSUED", ":now": iso_ms(now)}
                        ),
                    }
                },
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **latest_issued_key(sid),
                            **to_item({"runId": run_id, "termCode": run["termCode"]}),
                        },
                    }
                },
            ]
        )
        return issued

    def _issue_one(
        self,
        sid: str,
        run: dict[str, Any],
        draft: dict[str, Any],
        currency: str,
        due: str,
        now: datetime,
    ) -> bool:
        """Issues one invoice; False if an earlier (or concurrent) attempt already did."""
        for _ in range(5):
            try:
                self.dynamodb.transact_write_items(
                    TransactItems=self._invoice_items(sid, run, draft, currency, due, now)
                )
                return True
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
            current = get(
                self.dynamodb, self.table, run_pk(sid, run["runId"]), f"DRAFT#{draft['studentId']}"
            )
            if current and current.get("issuedAt"):
                return False  # issued by an earlier, interrupted attempt
            # Otherwise the account balance changed under us (a payment): re-read, retry.
        raise RuntimeError("the account kept changing while issuing; retry the run")

    def _invoice_items(
        self,
        sid: str,
        run: dict[str, Any],
        draft: dict[str, Any],
        currency: str,
        due: str,
        now: datetime,
    ) -> list[dict[str, Any]]:
        student_id, net = draft["studentId"], draft["netMinor"]
        pk = account_pk(sid, student_id)
        inv = invoice_id(run["runId"], student_id)
        account = get(self.dynamodb, self.table, pk, "META")
        balance = int(account.get("balanceMinor", 0)) if account else 0
        # A negative balance is credit (an earlier overpayment): this invoice uses it first.
        from_credit = min(max(0, -balance), net)
        outstanding = net - from_credit
        invoice: dict[str, Any] = {
            "invoiceId": inv,
            "studentId": student_id,
            "accountId": account_id(student_id),
            "runId": run["runId"],
            "termCode": run["termCode"],
            "lines": draft["lines"],
            "grossMinor": draft["grossMinor"],
            "discountMinor": draft["discountMinor"],
            "amountMinor": net,
            "outstandingMinor": outstanding,
            "currency": currency,
            "dueDate": due,
            "issuedAt": iso_ms(now),
            "invoiceStatus": "OPEN" if outstanding > 0 else "PAID",
        }
        if outstanding > 0:  # OpenInvoicesByDueDate: the overdue job's index (sparse)
            invoice["GSI1PK"] = f"SCHOOL#{sid}#OPEN_INVOICES"
            invoice["GSI1SK"] = f"{due}#{inv}"
        event = new_event(
            "InvoiceIssued",
            school_id=sid,
            correlation_id=run["runId"],
            data={
                "invoiceId": inv,
                "accountId": account_id(student_id),
                "studentId": student_id,
                "termCode": run["termCode"],
                "billingRunId": run["runId"],
                "grossCents": draft["grossMinor"],
                "discountCents": draft["discountMinor"],  # the total only: never which discounts
                "amountCents": net,
                "currency": currency,
                "dueDate": due,
            },
            now=now,
        )
        if account:
            account_update = {
                "UpdateExpression": "SET balanceMinor = :new",
                "ConditionExpression": "balanceMinor = :seen",  # a payment may be allocating
                "ExpressionAttributeValues": to_item({":new": balance + net, ":seen": balance}),
            }
        else:
            account_update = {
                "UpdateExpression": (
                    "SET balanceMinor = :new, accountId = :aid, studentId = :sid, currency = :ccy"
                ),
                "ConditionExpression": "attribute_not_exists(PK)",
                "ExpressionAttributeValues": to_item(
                    {
                        ":new": net,
                        ":aid": account_id(student_id),
                        ":sid": student_id,
                        ":ccy": currency,
                    }
                ),
            }
        items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {**key(pk, f"INVOICE#{inv}"), **to_item(invoice)},
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {"Update": {"TableName": self.table, "Key": key(pk, "META"), **account_update}},
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(run_pk(sid, run["runId"]), f"DRAFT#{student_id}"),
                    "UpdateExpression": "SET issuedAt = :now, invoiceId = :inv",
                    "ConditionExpression": "attribute_not_exists(issuedAt)",
                    "ExpressionAttributeValues": to_item({":now": iso_ms(now), ":inv": inv}),
                }
            },
            outbox_put(self.table, event, now),
        ]
        if from_credit:
            items.append(
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(pk, f"ALLOCATION#CREDIT#{inv}"),
                            **to_item(
                                {
                                    "invoiceId": inv,
                                    "amountMinor": from_credit,
                                    "source": "CREDIT",
                                    "createdAt": iso_ms(now),
                                }
                            ),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
        return items
