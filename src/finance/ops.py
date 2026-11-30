"""Operational helpers behind scripts/finance_ops.py (and tested like the rest).

- Stuck postings: PENDING for over an hour were never queued or never applied. Requeueing
  sends the same message the postings pipe sends (the whole stream record); the posting
  worker re-checks the status, and the ledger deduplicates on the posting ID, so sending
  one twice is harmless.
- Republishing outbox events (kept 7 days): consumers deduplicate on eventId.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from finance.store import DynamoClient, to_item

STUCK_AFTER = timedelta(hours=1)


def stuck_postings(
    dynamodb: DynamoClient, table: str, sid: str, now: datetime, older_than: timedelta = STUCK_AFTER
) -> list[dict[str, Any]]:
    """PostingsByStatus: GSI4PK = SCHOOL#<sid>#POSTINGS#PENDING, GSI4SK = <createdAt>#<id>."""
    kwargs: dict[str, Any] = {
        "TableName": table,
        "IndexName": "PostingsByStatus",
        "KeyConditionExpression": "GSI4PK = :pk AND GSI4SK < :cutoff",
        "ExpressionAttributeValues": to_item(
            {
                ":pk": f"SCHOOL#{sid}#POSTINGS#PENDING",
                ":cutoff": (now - older_than).isoformat()[:19],
            }
        ),
    }
    items: list[dict[str, Any]] = []
    while True:
        page = dynamodb.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def requeue_message(posting_item: dict[str, Any]) -> str:
    """Exactly what the postings pipe puts on the queue: the stream record."""
    return json.dumps({"eventName": "INSERT", "dynamodb": {"NewImage": posting_item}})


def outbox_records(dynamodb: DynamoClient, table: str, since: datetime) -> list[dict[str, Any]]:
    """Outbox items written since ``since``, shaped as the stream records the publisher reads."""
    kwargs: dict[str, Any] = {
        "TableName": table,
        "FilterExpression": "begins_with(PK, :outbox)",
        "ExpressionAttributeValues": to_item({":outbox": "OUTBOX#"}),
    }
    records: list[dict[str, Any]] = []
    while True:
        page = dynamodb.scan(**kwargs)
        for item in page["Items"]:
            occurred = json.loads(item["detail"]["S"])["metadata"]["occurredAt"]
            if occurred >= since.isoformat()[:19]:
                records.append({"eventName": "INSERT", "dynamodb": {"NewImage": item}})
        if "LastEvaluatedKey" not in page:
            return sorted(
                records,
                key=lambda r: json.loads(r["dynamodb"]["NewImage"]["detail"]["S"])["metadata"][
                    "occurredAt"
                ],
            )
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
