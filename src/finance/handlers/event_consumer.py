"""Inbound events (queue finance-inbound-queue): student records and fee-schedule imports."""

from __future__ import annotations

import json
import os
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.batch import (
    BatchProcessor,
    EventType,
    process_partial_response,
)
from aws_lambda_powertools.utilities.data_classes.sqs_event import SQSRecord
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.consumer import EventConsumer

logger = Logger()
processor = BatchProcessor(event_type=EventType.SQS)


@cache
def consumer() -> EventConsumer:
    return EventConsumer(
        dynamodb=boto3.client("dynamodb"),
        s3=boto3.client("s3"),
        table=os.environ["FINANCE_TABLE_NAME"],
        ingestion_bucket=os.environ["INGESTION_BUCKET_NAME"],
    )


def record_handler(record: SQSRecord) -> None:
    event = json.loads(record.body)
    outcome = consumer().handle(event)
    # Detail-type and outcome only: never the event's data.
    logger.info("event", detail_type=event.get("detail-type"), outcome=outcome)


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return dict(
        process_partial_response(
            event=event, record_handler=record_handler, processor=processor, context=context
        )
    )
