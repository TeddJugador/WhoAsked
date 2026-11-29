"""Daily overdue reminders (EventBridge schedule)."""

from __future__ import annotations

import os
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.overdue import OverdueJob

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, int]:
    result = OverdueJob(boto3.client("dynamodb"), os.environ["FINANCE_TABLE_NAME"]).run()
    logger.info("overdue reminders", reminders_sent=result["remindersSent"])  # counts only
    return result
