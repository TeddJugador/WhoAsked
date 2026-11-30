"""Daily reconciliation against the ledger (spec 7.4). The ledger is only read here."""

from __future__ import annotations

import os
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.metrics import PowertoolsMetrics
from finance.reconciliation import Reconciler

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, int]:
    s3, bucket = boto3.client("s3"), os.environ["REPORTS_BUCKET_NAME"]

    def write_report(key: str, body: str) -> None:
        s3.put_object(
            Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json"
        )

    result = Reconciler(
        dynamodb=boto3.client("dynamodb"),
        finance_table=os.environ["FINANCE_TABLE_NAME"],
        ledger_table=os.environ["LEDGER_TABLE_NAME"],
        write_report=write_report,
        metrics=PowertoolsMetrics(),
    ).run()
    logger.info("reconciliation", mismatches=result["mismatches"])  # a count only
    return result
