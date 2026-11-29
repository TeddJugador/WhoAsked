"""Finance API Lambda (HTTP API, Cognito JWT authorizer). Wiring only: see finance.api."""

from __future__ import annotations

import json
import os
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.api import FinanceApi
from finance.metrics import PowertoolsMetrics
from finance.providers.runtime import online_payments

logger = Logger()


@cache
def _api() -> FinanceApi:
    lambda_client = boto3.client("lambda")
    worker = os.environ["BILLING_WORKER_FUNCTION_NAME"]

    def start_worker(payload: dict[str, str]) -> None:
        lambda_client.invoke(
            FunctionName=worker, InvocationType="Event", Payload=json.dumps(payload).encode()
        )

    dynamodb = boto3.client("dynamodb")
    return FinanceApi(
        dynamodb=dynamodb,
        table=os.environ["FINANCE_TABLE_NAME"],
        audit_table=os.environ["FINANCE_AUDIT_TABLE_NAME"],
        start_worker=start_worker,
        online=lambda: online_payments(dynamodb, PowertoolsMetrics()),
    )


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    result = _api().handle(event)
    # Route and status only: never bodies (amounts, student IDs).
    logger.info("request", route=event.get("routeKey"), status=result["statusCode"])
    return result
