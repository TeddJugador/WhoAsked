"""Hourly: verify online payments still pending, so failures and lost webhooks resolve."""

from __future__ import annotations

from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.metrics import PowertoolsMetrics
from finance.providers.runtime import online_payments

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, int]:
    result = online_payments(boto3.client("dynamodb"), PowertoolsMetrics()).sweep()
    logger.info("payment sweep", checked=result["checked"])
    return result
