"""Billing worker: computes a run's preview or issues its invoices (invoked async by the API)."""

from __future__ import annotations

import os
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.billing_runs import BillingRuns
from finance.payroll.service import Payroll

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    runs = BillingRuns(
        boto3.client("dynamodb"),
        os.environ["FINANCE_TABLE_NAME"],
        os.environ["FINANCE_AUDIT_TABLE_NAME"],
    )
    sid, run_id, action = event["schoolId"], event["runId"], event["action"]
    logger.append_keys(school_id=sid, run_id=run_id, action=action)
    if action == "compute":
        runs.compute(sid, run_id)
        return {"action": action}
    if action == "issue":
        issued = runs.issue(sid, run_id)
        logger.info("invoices issued", count=issued)
        return {"action": action, "issued": issued}
    if action == "payroll-compute":
        table, audit = os.environ["FINANCE_TABLE_NAME"], os.environ["FINANCE_AUDIT_TABLE_NAME"]
        Payroll(boto3.client("dynamodb"), table, audit).compute(sid, run_id)
        return {"action": action}
    raise ValueError(f"unknown action {action!r}")
