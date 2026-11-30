"""Phase (d) infrastructure: the finance API, billing worker and event consumer."""

from __future__ import annotations

import json
from typing import Any

from infra.constructs.finance.fees_api import ROUTES, WEBHOOK_ROUTE
from tests.infra.conftest import Synthesized, as_list, resources_of_type


def _function(template: dict[str, Any], handler: str) -> dict[str, Any]:
    (props,) = [
        f["Properties"]
        for f in resources_of_type(template, "AWS::Lambda::Function").values()
        if f["Properties"]["Handler"] == handler
    ]
    return dict(props)


def _allows(template: dict[str, Any], handler: str) -> dict[str, dict[str, Any]]:
    role_id = _function(template, handler)["Role"]["Fn::GetAtt"][0]
    return {
        s["Sid"]: s
        for p in resources_of_type(template, "AWS::IAM::Policy").values()
        if {"Ref": role_id} in p["Properties"]["Roles"]
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if s["Effect"] == "Allow" and "Sid" in s
    }


def _table_id(template: dict[str, Any], name: str) -> str:
    return next(
        k
        for k, t in resources_of_type(template, "AWS::DynamoDB::Table").items()
        if t["Properties"]["TableName"] == name
    )


def test_every_route_needs_a_cognito_token_except_the_webhook(synthesized: Synthesized) -> None:
    routes = {
        r["Properties"]["RouteKey"]: r["Properties"]
        for r in resources_of_type(synthesized.finance_json, "AWS::ApiGatewayV2::Route").values()
    }
    assert set(routes) == {f"{method.value} {path}" for path, method in ROUTES} | {
        f"POST {WEBHOOK_ROUTE}"
    }
    open_routes = [
        key for key, props in routes.items() if props.get("AuthorizationType", "NONE") != "JWT"
    ]
    assert open_routes == [f"POST {WEBHOOK_ROUTE}"]  # Paystack's signature authenticates it
    (authorizer,) = resources_of_type(
        synthesized.finance_json, "AWS::ApiGatewayV2::Authorizer"
    ).values()
    assert authorizer["Properties"]["AuthorizerType"] == "JWT"
    assert "cognito-idp" in json.dumps(authorizer["Properties"]["JwtConfiguration"])


def test_access_logs_never_capture_bodies_or_ips(synthesized: Synthesized) -> None:
    (stage,) = resources_of_type(synthesized.finance_json, "AWS::ApiGatewayV2::Stage").values()
    log_format = stage["Properties"]["AccessLogSettings"]["Format"]
    assert "sourceIp" not in log_format
    assert "requestBody" not in log_format
    assert "routeKey" in log_format


def test_api_permissions(synthesized: Synthesized) -> None:
    template = synthesized.finance_json
    allows = _allows(template, "finance.handlers.api.handler")
    assert set(allows) == {
        "WriteOwnLogs",
        "FinanceData",
        "FinanceKey",
        "AppendAudit",
        "StartBillingWorker",
        "PaystackKeys",  # starting online payments and checking their status
        "OwnPayslips",  # self-service payslips, through one index
    }
    assert as_list(allows["AppendAudit"]["Action"]) == ["dynamodb:PutItem"]  # append-only
    assert allows["AppendAudit"]["Resource"] == {
        "Fn::GetAtt": [_table_id(template, "FinanceAudit"), "Arn"]
    }
    assert set(as_list(allows["FinanceData"]["Action"])) == {
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
    }
    assert allows["FinanceData"]["Resource"] == {
        "Fn::GetAtt": [_table_id(template, "Finance"), "Arn"]
    }
    assert as_list(allows["StartBillingWorker"]["Action"]) == ["lambda:InvokeFunction"]
    env = _function(template, "finance.handlers.api.handler")["Environment"]["Variables"]
    assert set(env) >= {
        "FINANCE_TABLE_NAME",
        "FINANCE_AUDIT_TABLE_NAME",
        "BILLING_WORKER_FUNCTION_NAME",
    }


def test_worker_and_consumer_cannot_write_audit_records(synthesized: Synthesized) -> None:
    template = synthesized.finance_json
    audit = _table_id(template, "FinanceAudit")
    for handler in (
        "finance.handlers.billing_worker.handler",
        "finance.handlers.event_consumer.handler",
        "finance.handlers.overdue_job.handler",
        "finance.handlers.posting_worker.handler",
        "finance.handlers.paystack_webhook.handler",
        "finance.handlers.payment_sweep.handler",
    ):
        allows = _allows(template, handler)
        assert audit not in json.dumps(allows), handler
        assert "FinanceKey" in allows


def test_consumer_reads_only_fee_schedule_files(synthesized: Synthesized) -> None:
    allows = _allows(synthesized.finance_json, "finance.handlers.event_consumer.handler")
    assert as_list(allows["ReadFeeSchedules"]["Action"]) == ["s3:GetObject"]
    resource = json.dumps(allows["ReadFeeSchedules"]["Resource"])
    assert "/processed/fee_schedule/*" in resource
    assert "/processed/*" not in resource  # never the rosters or marks beside it
    assert sum("s3:" in json.dumps(s) for s in allows.values()) == 1
    consumer = _function(synthesized.finance_json, "finance.handlers.event_consumer.handler")
    assert consumer["Timeout"] == 30  # the inbound queue's visibility is 6x this


def test_no_finance_role_can_delete_or_scan_finance_data(synthesized: Synthesized) -> None:
    for policy in resources_of_type(synthesized.finance_json, "AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            if statement["Effect"] != "Allow":
                continue
            actions = set(as_list(statement["Action"]))
            assert not actions & {
                "dynamodb:DeleteItem",
                "dynamodb:Scan",
                "dynamodb:BatchWriteItem",
                "dynamodb:*",
            }, statement.get("Sid")


def test_consumer_reads_the_inbound_queue(synthesized: Synthesized) -> None:
    template = synthesized.finance_json
    queue_id = next(
        k
        for k, q in resources_of_type(template, "AWS::SQS::Queue").items()
        if q["Properties"]["QueueName"] == "finance-inbound-queue"
    )
    (mapping,) = [
        m["Properties"]
        for m in resources_of_type(template, "AWS::Lambda::EventSourceMapping").values()
        if queue_id in json.dumps(m["Properties"]["EventSourceArn"])
    ]
    assert mapping["BatchSize"] == 10
    assert mapping["FunctionResponseTypes"] == ["ReportBatchItemFailures"]


def test_billing_worker_has_room_for_a_whole_school(synthesized: Synthesized) -> None:
    worker = _function(synthesized.finance_json, "finance.handlers.billing_worker.handler")
    assert worker["Timeout"] == 900


def test_api_url_output(synthesized: Synthesized) -> None:
    assert "FinanceApiUrl" in synthesized.finance_json["Outputs"]


def test_overdue_job_runs_daily_and_alarms(synthesized: Synthesized) -> None:
    template = synthesized.finance_json
    (rule,) = [
        r["Properties"]
        for r in resources_of_type(template, "AWS::Events::Rule").values()
        if r["Properties"].get("Name") == "finance-overdue-daily"
    ]
    assert rule["ScheduleExpression"] == "cron(0 5 * * ? *)"  # 07:00 in Malawi and South Africa
    alarms = {
        a["Properties"]["AlarmName"]
        for a in resources_of_type(template, "AWS::CloudWatch::Alarm").values()
    }
    assert "finance-overdue-job-failed" in alarms
    allows = _allows(template, "finance.handlers.overdue_job.handler")
    assert as_list(allows["OpenInvoicesIndex"]["Action"]) == ["dynamodb:Query"]
    resource = json.dumps(allows["OpenInvoicesIndex"]["Resource"])
    assert "/index/OpenInvoicesByDueDate" in resource
    assert "/index/*" not in resource  # one index, no wildcard


def test_posting_worker_knows_the_audit_table_by_name_only(synthesized: Synthesized) -> None:
    env = _function(synthesized.finance_json, "finance.handlers.posting_worker.handler")[
        "Environment"
    ]["Variables"]
    assert "FINANCE_AUDIT_TABLE_NAME" in env  # access is covered by the audit-write test above


def test_only_three_functions_can_read_the_paystack_keys(synthesized: Synthesized) -> None:
    readers = set()
    for stack in (
        synthesized.shared_json,
        synthesized.ingestion_json,
        synthesized.knowledge_json,
        synthesized.finance_json,
    ):
        for policy in resources_of_type(stack, "AWS::IAM::Policy").values():
            for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
                if "finance/paystack" in json.dumps(statement.get("Resource", "")):
                    assert statement["Effect"] == "Allow"
                    assert as_list(statement["Action"]) == ["secretsmanager:GetSecretValue"]
                    readers.update(r["Ref"] for r in policy["Properties"]["Roles"])
    assert len(readers) == 3
    assert all(
        any(name in r for name in ("ApiRole", "WebhookRole", "PaymentSweepRole")) for r in readers
    )


def test_webhook_reads_payments_only_by_reference(synthesized: Synthesized) -> None:
    allows = _allows(synthesized.finance_json, "finance.handlers.paystack_webhook.handler")
    resource = json.dumps(allows["PaymentsByReference"]["Resource"])
    assert "/index/PaymentsByProviderReference" in resource
    assert "/index/*" not in resource
    env = _function(synthesized.finance_json, "finance.handlers.paystack_webhook.handler")[
        "Environment"
    ]["Variables"]
    assert env["PAYSTACK_SECRET_NAME"] == "finance/paystack"


def test_pending_payments_are_swept_hourly(synthesized: Synthesized) -> None:
    (rule,) = [
        r["Properties"]
        for r in resources_of_type(synthesized.finance_json, "AWS::Events::Rule").values()
        if r["Properties"].get("Name") == "finance-payment-sweep-hourly"
    ]
    assert rule["ScheduleExpression"] == "rate(1 hour)"


def test_payment_alarms(synthesized: Synthesized) -> None:
    alarms = {
        a["Properties"]["AlarmName"]: a["Properties"]
        for a in resources_of_type(synthesized.finance_json, "AWS::CloudWatch::Alarm").values()
    }
    assert alarms["finance-payment-disputed"]["Threshold"] == 0
    assert alarms["finance-unknown-payment-reference"]["Threshold"] == 0
    assert (
        alarms["finance-webhook-signatures-rejected"]["Threshold"] == 5
    )  # spec 4: "> 5 in 5 minutes"
    disputed = {
        d["Value"]
        for q in alarms["finance-payment-disputed"]["Metrics"]
        if "MetricStat" in q
        for d in q["MetricStat"]["Metric"]["Dimensions"]
    }
    assert disputed == {
        "finance-api",
        "finance-paystack-webhook",
        "finance-payment-sweep",
    }  # every place that verifies


def test_api_reads_payslips_only_through_their_index(synthesized: Synthesized) -> None:
    allows = _allows(synthesized.finance_json, "finance.handlers.api.handler")
    assert as_list(allows["OwnPayslips"]["Action"]) == ["dynamodb:Query"]
    resource = json.dumps(allows["OwnPayslips"]["Resource"])
    assert "/index/PayslipsByStaff" in resource
    assert "/index/*" not in resource


def test_reconciliation_runs_daily_writes_encrypted_retained_reports_and_alarms(
    synthesized: Synthesized,
) -> None:
    template = synthesized.finance_json
    (rule,) = [
        r["Properties"]
        for r in resources_of_type(template, "AWS::Events::Rule").values()
        if r["Properties"].get("Name") == "finance-reconciliation-daily"
    ]
    assert rule["ScheduleExpression"] == "cron(0 3 * * ? *)"
    (bucket,) = list(resources_of_type(template, "AWS::S3::Bucket").values())
    sse = bucket["Properties"]["BucketEncryption"]["ServerSideEncryptionConfiguration"][0][
        "ServerSideEncryptionByDefault"
    ]
    key_id = next(k for k in resources_of_type(template, "AWS::KMS::Key"))
    assert sse["SSEAlgorithm"] == "aws:kms"
    assert sse["KMSMasterKeyID"] == {"Fn::GetAtt": [key_id, "Arn"]}  # the finance key
    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["Properties"]["PublicAccessBlockConfiguration"]["BlockPublicPolicy"] is True
    alarms = {
        a["Properties"]["AlarmName"]: a["Properties"]
        for a in resources_of_type(template, "AWS::CloudWatch::Alarm").values()
    }
    assert alarms["finance-reconciliation-mismatch"]["Threshold"] == 0
    assert "finance-reconciliation-failed" in alarms
    allows = _allows(template, "finance.handlers.reconciliation_job.handler")
    assert as_list(allows["WriteReports"]["Action"]) == ["s3:PutObject"]
    assert "secretsmanager" not in json.dumps(allows)  # never the ledger's signing secret
