"""Who may see and pay a student's fees: the student's guardians, adjusted by the bursar.

A student's linked guardians (GuardianLinked) may act for them by default. The event
catalogue has no event for removing a link, and someone else may take on the fees for a
while (a relative), so the bursar keeps a per-account list:

- GRANTED, optionally until a date: another guardian may act (access ends by itself);
- REVOKED: a linked guardian may no longer act.

Items: PK SCHOOL#<sid>#ACCOUNT#<studentId>, SK PAYER#<guardianId>. Every change is audited.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from finance.store import DynamoClient, account_pk, get, students_pk


def may_act(
    dynamodb: DynamoClient,
    table: str,
    sid: str,
    guardian_id: str | None,
    student_id: str,
    today: date,
) -> bool:
    if not guardian_id:
        return False
    student = get(dynamodb, table, students_pk(sid), student_id)
    if student is None:
        return False
    entry: dict[str, Any] | None = get(
        dynamodb, table, account_pk(sid, student_id), f"PAYER#{guardian_id}"
    )
    if entry is not None:
        if entry.get("payerStatus") == "REVOKED":
            return False
        until = entry.get("until")
        return until is None or today.isoformat() <= until
    return guardian_id in set(student.get("guardianIds", set()))
