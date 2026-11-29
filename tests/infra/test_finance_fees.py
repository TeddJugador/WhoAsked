"""Phase (d) infrastructure: the finance API, billing worker and event consumer."""

from __future__ import annotations

import json
from typing import Any

from infra.constructs.finance.fees_api import ROUTES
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


def test_every_route_needs_a_cognito_token(synthesized: Synthesized) -> None:
    routes = resources_of_type(synthesized.finance_json, "AWS::ApiGatewayV2::Route").values()
    keys = {r["Properties"]["RouteKey"] for r in routes}
    assert keys == {f"{method.value} {path}" for path, method in ROUTES}
    for route in routes:
        assert route["Properties"]["AuthorizationType"] == "JWT", route["Properties"]["RouteKey"]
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
