"""Daily reconciliation (spec 7.4) and the finance reports bucket.

The job is the only function besides the posting worker that touches the ledger, and only
to read it: GetItem and Query on the ledger table and its GSI1. It never gets the ledger's
signing secret. Reports go to the finance bucket, encrypted with the finance key (a
mismatch report can include salary amounts) and retained: they are financial records.
"""

from __future__ import annotations

from aws_cdk import Acknowledgment, Duration, RemovalPolicy, Stack, Validations
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from constructs import Construct

from infra.constructs.dependencies_layer import LAMBDA_ARCHITECTURE, LAMBDA_RUNTIME
from infra.constructs.finance.roles import finance_role
from infra.constructs.worker_function import RUNTIME_REASON, lambda_code, log_permissions

SERVICE_NAME = "finance-reconciliation"
SCHEDULE = events.Schedule.cron(minute="0", hour="3")  # 05:00 in Malawi and South Africa


class Reconciliation(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        table: dynamodb.ITable,
        audit_table: dynamodb.ITable,
        key: kms.IKey,
        layer: lambda_.ILayerVersion,
        ledger_table_name: str,
        ops_topic: sns.ITopic,
    ) -> None:
        super().__init__(scope, construct_id)
        stack = Stack.of(self)

        self.bucket = s3.Bucket(
            self,
            "Reports",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        Validations.of(self.bucket.node.default_child).acknowledge(  # type: ignore[arg-type]
            Acknowledgment(
                id="AwsSolutions-S1",
                reason="Written only by the reconciliation job; reads are by administrators. "
                "CloudTrail records object-level access where needed; no separate log bucket.",
            )
        )

        log_group = logs.LogGroup(
            self,
            "Logs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.role = finance_role(
            self,
            "Role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="finance reconciliation: reads postings and the ledger, writes reports",
            audit_table=audit_table,
        )
        log_permissions(self.role, log_group)
        ledger_table_arn = stack.format_arn(
            service="dynamodb", resource="table", resource_name=ledger_table_name
        )
        for statement in (
            iam.PolicyStatement(
                sid="FinancePostings",
                actions=["dynamodb:GetItem", "dynamodb:Query"],
                resources=[table.table_arn, f"{table.table_arn}/index/PostingsByStatus"],
            ),
            iam.PolicyStatement(
                sid="ReadLedger",  # read-only, as spec 4 allows: never a write
                actions=["dynamodb:GetItem", "dynamodb:Query"],
                resources=[ledger_table_arn, f"{ledger_table_arn}/index/GSI1"],
            ),
            iam.PolicyStatement(
                sid="WriteReports",
                actions=["s3:PutObject"],
                resources=[self.bucket.arn_for_objects("reconciliation/*")],
            ),
            iam.PolicyStatement(
                sid="FinanceKey",
                actions=["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:DescribeKey"],
                resources=[key.key_arn],
            ),
        ):
            self.role.add_to_policy(statement)
        bucket_id = stack.get_logical_id(self.bucket.node.default_child)  # type: ignore[arg-type]
        Validations.of(self.role.node.find_child("DefaultPolicy")).acknowledge(
            Acknowledgment(
                id="AwsSolutions-IAM5[Resource::*]",
                reason="X-Ray PutTraceSegments/PutTelemetryRecords only support Resource '*'.",
            ),
            Acknowledgment(
                id=f"AwsSolutions-IAM5[Resource::<{bucket_id}.Arn>/reconciliation/*]",
                reason="Report objects under this job's own prefix in its own bucket.",
            ),
        )

        self.function = lambda_.Function(
            self,
            "Job",
            description="Daily: finance postings against the ledger's transactions and balances",
            runtime=LAMBDA_RUNTIME,
            architecture=LAMBDA_ARCHITECTURE,
            handler="finance.handlers.reconciliation_job.handler",
            code=lambda_code(),
            layers=[layer],
            memory_size=1024,
            timeout=Duration.minutes(10),
            tracing=lambda_.Tracing.ACTIVE,
            role=self.role,
            log_group=log_group,
            environment={
                "FINANCE_TABLE_NAME": table.table_name,
                "LEDGER_TABLE_NAME": ledger_table_name,
                "REPORTS_BUCKET_NAME": self.bucket.bucket_name,
                "POWERTOOLS_SERVICE_NAME": SERVICE_NAME,
            },
        )
        Validations.of(self.function.node.default_child).acknowledge(  # type: ignore[arg-type]
            Acknowledgment(id="AwsSolutions-L1", reason=RUNTIME_REASON)
        )
        events.Rule(
            self,
            "Schedule",
            rule_name="finance-reconciliation-daily",
            description="Daily reconciliation against the ledger",
            schedule=SCHEDULE,
            targets=[targets.LambdaFunction(self.function, retry_attempts=2)],
        )
        failed = cloudwatch.Alarm(
            self,
            "JobFailed",
            alarm_name="finance-reconciliation-failed",
            alarm_description=(
                "The daily reconciliation didn't complete: nothing was checked. "
                "Check its logs; it is safe to re-run."
            ),
            metric=self.function.metric_errors(
                period=Duration.hours(1), statistic=cloudwatch.Stats.SUM
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        failed.add_alarm_action(cw_actions.SnsAction(ops_topic))
        failed.add_ok_action(cw_actions.SnsAction(ops_topic))
