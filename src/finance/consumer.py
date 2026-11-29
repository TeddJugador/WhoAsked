"""Applies consumed events to the finance projections (spec 5.1, 5.2; event catalogue).

school.records: StudentEnrolled opens a fee account (and, if this academic year's latest
billing run is already issued, adds the student to its late additions);
StudentWithdrawn stops future invoices; ClassAssignmentChanged changes the class used
for class overrides from the next run; GuardianLinked records guardians and the
primary contact that defines families.
school.ingestion: ImportCompleted (FEE_SCHEDULE) becomes a draft schedule per term.

Each event is one transaction with its processed-marker, so a redelivery changes
nothing. An event about a student we don't know yet raises StudentNotYetKnownError:
SQS redelivers it later (park and retry), and after 3 tries it lands in the DLQ.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.fees.model import FeeError, FeeItem, FeeSchedule, GradeFees
from finance.store import (
    DynamoClient,
    account_id,
    account_pk,
    event_marker_put,
    get,
    key,
    latest_config,
    latest_issued_key,
    query_all,
    run_pk,
    schedule_grades_json,
    schedule_pk,
    students_pk,
    to_item,
    version_sk,
)


class StudentNotYetKnownError(RuntimeError):
    """Retry later: the student's StudentEnrolled hasn't been applied yet."""


class FeeImportError(ValueError):
    pass


@dataclass
class EventConsumer:
    dynamodb: DynamoClient
    s3: Any  # boto3 S3 client
    table: str
    ingestion_bucket: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def handle(self, event: dict[str, Any]) -> str:
        detail = event["detail"]
        sid, event_id = detail["metadata"]["schoolId"], detail["metadata"]["eventId"]
        data = detail["data"]
        handlers: dict[tuple[str, str], Callable[[str, dict[str, Any]], list[dict[str, Any]]]] = {
            ("school.records", "StudentEnrolled"): self._enrolled,
            ("school.records", "StudentWithdrawn"): self._withdrawn,
            ("school.records", "ClassAssignmentChanged"): self._class_changed,
            ("school.records", "GuardianLinked"): self._guardian_linked,
            ("school.ingestion", "ImportCompleted"): self._fee_schedule_imported,
        }
        handler = handlers.get((event["source"], event["detail-type"]))
        if handler is None:
            return "ignored"
        if get(self.dynamodb, self.table, f"SCHOOL#{sid}#EVENTS", event_id):
            return "duplicate"
        items = handler(sid, data)
        items.append(event_marker_put(self.table, sid, event_id, self.now()))
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            if get(self.dynamodb, self.table, f"SCHOOL#{sid}#EVENTS", event_id):
                return "duplicate"  # a concurrent delivery applied it
            raise StudentNotYetKnownError(data.get("studentId", "")) from None
        return "applied"

    # --- school.records ------------------------------------------------------------------

    def _student_update(
        self,
        sid: str,
        student_id: str,
        expression: str,
        values: dict[str, Any],
        *,
        must_exist: bool,
    ) -> dict[str, Any]:
        update: dict[str, Any] = {
            "TableName": self.table,
            "Key": key(students_pk(sid), student_id),
            "UpdateExpression": expression,
            "ExpressionAttributeValues": to_item(values),
        }
        if must_exist:
            update["ConditionExpression"] = "attribute_exists(PK)"
        return {"Update": update}

    def _enrolled(self, sid: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        config = latest_config(self.dynamodb, self.table, sid)
        student_id = data["studentId"]
        values: dict[str, Any] = {
            ":grade": data["gradeCode"],
            ":class": data.get("classCode"),
            ":enrolled": data["enrolmentDate"],
            ":year": int(data["academicYear"]),
            ":active": True,
            ":optional": [],
        }
        expression = (
            "SET gradeCode = :grade, enrolmentDate = :enrolled, academicYear = :year, "
            "active = :active, optionalItems = if_not_exists(optionalItems, :optional)"
        )
        if data.get("classCode"):
            expression += ", classCode = :class"
        if data.get("guardianIds"):
            values[":guardians"] = set(data["guardianIds"])
            expression += " ADD guardianIds :guardians"  # merges with links already applied
        items = [
            self._student_update(sid, student_id, expression, values, must_exist=False),
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(account_pk(sid, student_id), "META"),
                    "UpdateExpression": (
                        "SET accountId = if_not_exists(accountId, :aid), studentId = :sid, "
                        "currency = if_not_exists(currency, :ccy), "
                        "balanceMinor = if_not_exists(balanceMinor, :zero), accountStatus = :open"
                    ),
                    "ExpressionAttributeValues": to_item(
                        {
                            ":aid": account_id(student_id),
                            ":sid": student_id,
                            ":ccy": config["currency"],
                            ":zero": 0,
                            ":open": "OPEN",
                        }
                    ),
                }
            },
        ]
        latest = get(self.dynamodb, self.table, latest_issued_key(sid)["PK"]["S"], "LATEST_ISSUED")
        if latest and latest["termCode"].startswith(f"{int(data['academicYear'])}-"):
            # The term is already billed: the bursar invoices this student separately.
            items.append(
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(run_pk(sid, latest["runId"]), "META"),
                        "UpdateExpression": "ADD lateAdditions :s",
                        "ExpressionAttributeValues": to_item({":s": {student_id}}),
                    }
                }
            )
        return items

    def _withdrawn(self, sid: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._student_update(
                sid,
                data["studentId"],
                "SET active = :inactive, withdrawnOn = :on, withdrawalReason = :reason",
                {":inactive": False, ":on": data["effectiveDate"], ":reason": data["reasonCode"]},
                must_exist=True,
            )
        ]

    def _class_changed(self, sid: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._student_update(
                sid,
                data["studentId"],
                "SET classCode = :class",
                {":class": data["toClassCode"]},
                must_exist=True,
            )
        ]

    def _guardian_linked(self, sid: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        expression, values = "ADD guardianIds :g", {":g": {data["guardianId"]}}
        if data.get("isPrimaryContact"):
            expression = "SET primaryGuardianId = :p " + expression
            values[":p"] = data["guardianId"]
        return [self._student_update(sid, data["studentId"], expression, values, must_exist=True)]

    # --- school.ingestion -----------------------------------------------------------------------

    def _fee_schedule_imported(self, sid: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Valid rows become a DRAFT per term: every item mandatory until the bursar
        marks optional ones; a draft never bills anyone until it is published."""
        if data.get("datasetType") != "FEE_SCHEDULE":
            return []
        config = latest_config(self.dynamodb, self.table, sid)
        body = self.s3.get_object(Bucket=self.ingestion_bucket, Key=data["validRecordsKey"])[
            "Body"
        ].read()
        by_term: dict[str, dict[str, list[FeeItem]]] = defaultdict(lambda: defaultdict(list))
        for line in body.decode("utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row["currency"] != config["currency"]:
                raise FeeImportError("the fee schedule's currency differs from the school's")
            by_term[row["term_code"]][row["grade_code"]].append(
                FeeItem(row["fee_item"], row["amount_cents"])
            )
        items = []
        for term, grades in sorted(by_term.items()):
            try:
                schedule = FeeSchedule(
                    sid,
                    term,
                    0,
                    config["currency"],
                    {g: GradeFees(g, tuple(i)) for g, i in grades.items()},
                )
            except FeeError as exc:
                raise FeeImportError(str(exc)) from None
            versions = query_all(self.dynamodb, self.table, schedule_pk(sid, term), "VERSION#")
            version = max((v["version"] for v in versions), default=0) + 1
            items.append(
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": to_item(
                            {
                                **{
                                    k: v["S"]
                                    for k, v in key(
                                        schedule_pk(sid, term), version_sk(version)
                                    ).items()
                                },
                                "termCode": term,
                                "version": version,
                                "status": "DRAFT",
                                "currency": config["currency"],
                                "grades": schedule_grades_json(schedule),
                                "source": f"import:{data['importId']}",
                                "createdBy": data.get("uploadedBy", "import"),
                                "createdAt": iso_ms(self.now()),
                            }
                        ),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
        return items
