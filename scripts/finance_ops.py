"""Finance operations, for the runbook in the README. Uses your AWS credentials.

    python scripts/finance_ops.py stuck --school SCH-001
    python scripts/finance_ops.py requeue-postings --school SCH-001 [--dry-run]
    python scripts/finance_ops.py republish-outbox --since 2027-02-01T00:00:00 [--dry-run]
    python scripts/finance_ops.py redrive inbound|postings

requeue-postings: PENDING postings older than an hour go back on ledger-postings (the
ledger deduplicates, so a posting sent twice is applied once). republish-outbox: events
written since a time are published again (consumers deduplicate on eventId). redrive:
moves a dead-letter queue's messages back to its source queue once the cause is fixed.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

import boto3  # noqa: E402

from finance.ops import outbox_records, requeue_message, stuck_postings  # noqa: E402
from finance.outbox_publish import publish  # noqa: E402
from finance.store import from_item  # noqa: E402

STACK = "SchoolFinanceStack"
DLQS = {
    "inbound": ("InboundDeadLetterQueueUrl", "InboundQueueUrl"),
    "postings": ("PostingsDeadLetterQueueUrl", "LedgerPostingsQueueUrl"),
}


def outputs() -> dict[str, str]:
    stack = boto3.client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("stuck", "requeue-postings"):
        p = sub.add_parser(name)
        p.add_argument("--school", required=True)
        p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("republish-outbox")
    p.add_argument("--since", required=True, help="ISO time, e.g. 2027-02-01T00:00:00")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("redrive")
    p.add_argument("queue", choices=sorted(DLQS))
    args = parser.parse_args()

    out = outputs()
    dynamodb, table, now = boto3.client("dynamodb"), out["FinanceTableName"], datetime.now(UTC)
    if args.command in ("stuck", "requeue-postings"):
        stuck = stuck_postings(dynamodb, table, args.school, now)
        for item in stuck:
            posting = from_item(item)
            print(f"  {posting['postingId']}  pending since {posting['createdAt']}")
        print(f"{len(stuck)} posting(s) PENDING for over an hour")
        if args.command == "requeue-postings" and stuck and not args.dry_run:
            sqs = boto3.client("sqs")
            for item in stuck:
                sqs.send_message(
                    QueueUrl=out["LedgerPostingsQueueUrl"], MessageBody=requeue_message(item)
                )
            print(f"requeued {len(stuck)}: the posting worker picks them up within seconds")
    elif args.command == "republish-outbox":
        from infra.shared_stack import EVENT_BUS_NAME

        records = outbox_records(
            dynamodb, table, datetime.fromisoformat(args.since).replace(tzinfo=UTC)
        )
        print(f"{len(records)} event(s) since {args.since}")
        if records and not args.dry_run:
            types = publish(boto3.client("events"), records, EVENT_BUS_NAME)
            print(f"republished {len(types)}")
    else:
        dlq_key, _source = DLQS[args.queue]  # a move task returns messages to their source
        sqs = boto3.client("sqs")
        arn = sqs.get_queue_attributes(QueueUrl=out[dlq_key], AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        count = sqs.get_queue_attributes(
            QueueUrl=out[dlq_key], AttributeNames=["ApproximateNumberOfMessages"]
        )["Attributes"]["ApproximateNumberOfMessages"]
        task = sqs.start_message_move_task(SourceArn=arn)  # back to the queue it came from
        print(
            f"moving about {count} message(s) back from the {args.queue} DLQ "
            f"(task {task['TaskHandle'][:12]}...)"
        )


if __name__ == "__main__":
    main()
