"""Fees (phase d): the finance API, the billing worker and the inbound-event consumer.

- api: HTTP API + Cognito JWT authorizer on every route. Writes schedules, rules,
  families and run requests, each with a FinanceAudit record (PutItem only).
- billing_worker: invoked asynchronously by the api; computes previews, issues invoices.
- event_consumer: the finance-inbound-queue (student records, fee-schedule imports). It
  may read processed/fee_schedule/* in the ingestion bucket and nothing else there.
"""

from __future__ import annotations

from collections.abc import Sequence

from aws_cdk import Acknowledgment, Duration, RemovalPolicy, Validations
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authorizers
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from infra.constructs.dependencies_layer import LAMBDA_ARCHITECTURE, LAMBDA_RUNTIME
from infra.constructs.finance.inbox import CONSUMER_TIMEOUT
from infra.constructs.finance.postings import secret_arn
from infra.constructs.finance.roles import finance_role
from infra.constructs.knowledge.indexer_function import nag_resource_label
from infra.constructs.knowledge.query_api import _AccessLogs
from infra.constructs.worker_function import RUNTIME_REASON, lambda_code, log_permissions

ROUTES = (
    ("/fees/schedules/{termCode}/drafts", apigw.HttpMethod.POST),
    ("/fees/schedules/{termCode}", apigw.HttpMethod.GET),
    ("/fees/schedules/{termCode}/publish", apigw.HttpMethod.POST),
    ("/fees/discount-rules/{ruleId}", apigw.HttpMethod.PUT),
    ("/fees/families/{familyId}", apigw.HttpMethod.PUT),
    ("/fees/billing-runs", apigw.HttpMethod.POST),
    ("/fees/billing-runs/{runId}/preview", apigw.HttpMethod.GET),
    ("/fees/billing-runs/{runId}/issue", apigw.HttpMethod.POST),
    ("/fees/payments", apigw.HttpMethod.POST),
    ("/fees/accounts/{studentId}/statement", apigw.HttpMethod.GET),
    ("/fees/accounts/{studentId}/payments/online", apigw.HttpMethod.POST),
    ("/fees/accounts/{studentId}/payments/{paymentId}", apigw.HttpMethod.GET),
    ("/fees/accounts/{studentId}/payers/{guardianId}", apigw.HttpMethod.PUT),
    ("/fees/accounts/{studentId}/payers/{guardianId}/revoke", apigw.HttpMethod.POST),
    ("/finance/config", apigw.HttpMethod.GET),
    ("/finance/config", apigw.HttpMethod.PUT),
    ("/finance/config/{changeId}/approve", apigw.HttpMethod.POST),
    ("/fees/credit-notes", apigw.HttpMethod.POST),
    ("/fees/credit-notes/{creditNoteId}/approve", apigw.HttpMethod.POST),
    ("/payroll/profiles/{staffId}", apigw.HttpMethod.PUT),
    ("/payroll/deduction-rules/{ruleId}", apigw.HttpMethod.PUT),
    ("/payroll/pay-grades/{code}", apigw.HttpMethod.PUT),
    ("/payroll/runs", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}", apigw.HttpMethod.GET),
    ("/payroll/runs/{runId}/recalculate", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/submit", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/approve", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/reject", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/cancel", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/close", apigw.HttpMethod.POST),
    ("/payroll/runs/{runId}/record-paid", apigw.HttpMethod.POST),
    ("/payroll/remittances", apigw.HttpMethod.POST),
    ("/payroll/payslips", apigw.HttpMethod.GET),
    ("/payroll/payslips/{runId}", apigw.HttpMethod.GET),
    ("/payroll/fee-deduction-authorisations", apigw.HttpMethod.POST),
)
WEBHOOK_ROUTE = "/webhooks/paystack"  # the only route without a Cognito token
PAYMENT_SERVICES = ("finance-api", "finance-paystack-webhook", "finance-payment-sweep")
OVERDUE_SCHEDULE = events.Schedule.cron(minute="0", hour="5")  # 07:00 in Malawi and South Africa
FINANCE_DATA_ACTIONS = (
    "dynamodb:GetItem",
    "dynamodb:Query",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
)
KEY_ACTIONS = ("kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:DescribeKey")
XRAY_REASON = "X-Ray PutTraceSegments/PutTelemetryRecords only support Resource '*'."


class FeesApi(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        table: dynamodb.ITable,
        audit_table: dynamodb.ITable,
        key: kms.IKey,
        layer: lambda_.ILayerVersion,
        inbound_queue: sqs.IQueue,
        ingestion_bucket_arn: str,
        user_pool: cognito.IUserPool,
        user_pool_clients: Sequence[cognito.IUserPoolClient],
        cors_allowed_origins: Sequence[str],
        ops_topic: sns.ITopic,
        paystack_secret_name: str,
        paystack_callback_url: str | None,
    ) -> None:
        super().__init__(scope, construct_id)

        def function(
            name: str,
            handler: str,
            role: iam.Role,
            timeout: Duration,
            memory: int,
            env: dict[str, str],
        ) -> lambda_.Function:
            log_group = logs.LogGroup(
                self,
                f"{name}Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=RemovalPolicy.DESTROY,
            )
            log_permissions(role, log_group)
            fn = lambda_.Function(
                self,
                name,
                runtime=LAMBDA_RUNTIME,
                architecture=LAMBDA_ARCHITECTURE,
                handler=handler,
                code=lambda_code(),
                layers=[layer],
                memory_size=memory,
                timeout=timeout,
                tracing=lambda_.Tracing.ACTIVE,
                role=role,
                log_group=log_group,
                environment={"FINANCE_TABLE_NAME": table.table_name, **env},
            )
            Validations.of(fn.node.default_child).acknowledge(  # type: ignore[arg-type]
                Acknowledgment(id="AwsSolutions-L1", reason=RUNTIME_REASON)
            )
            role.add_to_policy(
                iam.PolicyStatement(
                    sid="FinanceData",
                    actions=list(FINANCE_DATA_ACTIONS),
                    resources=[table.table_arn],
                )
            )
            role.add_to_policy(
                iam.PolicyStatement(
                    sid="FinanceKey", actions=list(KEY_ACTIONS), resources=[key.key_arn]
                )
            )
            return fn

        def role(name: str, description: str) -> iam.Role:
            return finance_role(
                self,
                name,
                assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                description=description,
                audit_table=audit_table,
            )

        # --- billing worker --------------------------------------------------------------
        self.worker_role = role(
            "BillingWorkerRole", "finance billing worker: computes previews, issues invoices"
        )
        self.billing_worker = function(
            "BillingWorker",
            "finance.handlers.billing_worker.handler",
            self.worker_role,
            Duration.minutes(15),
            1024,
            {
                "FINANCE_AUDIT_TABLE_NAME": audit_table.table_name,
                "POWERTOOLS_SERVICE_NAME": "finance-billing-worker",
            },
        )

        # --- api -----------------------------------------------------------------------------
        self.api_role = role("ApiRole", "finance api: fees for bursars; audited changes")
        self.function = function(
            "Api",
            "finance.handlers.api.handler",
            self.api_role,
            Duration.seconds(30),
            512,
            {
                "FINANCE_AUDIT_TABLE_NAME": audit_table.table_name,
                "BILLING_WORKER_FUNCTION_NAME": self.billing_worker.function_name,
                "POWERTOOLS_SERVICE_NAME": "finance-api",
            },
        )
        paystack_secret = secret_arn(self, paystack_secret_name)
        paystack_env = {
            "PAYSTACK_SECRET_NAME": paystack_secret_name,
            "FINANCE_AUDIT_TABLE_NAME": audit_table.table_name,
        }
        if paystack_callback_url:
            paystack_env["PAYSTACK_CALLBACK_URL"] = paystack_callback_url
        for name, value in paystack_env.items():
            self.function.add_environment(name, value)

        def read_paystack_secret(fn_role: iam.Role) -> None:
            fn_role.add_to_policy(
                iam.PolicyStatement(
                    sid="PaystackKeys",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[paystack_secret],
                )
            )

        read_paystack_secret(self.api_role)
        self.api_role.add_to_policy(
            iam.PolicyStatement(
                sid="OwnPayslips",  # self-service: a staff member's published payslips
                actions=["dynamodb:Query"],
                resources=[f"{table.table_arn}/index/PayslipsByStaff"],
            )
        )
        self.api_role.add_to_policy(
            iam.PolicyStatement(
                sid="AppendAudit", actions=["dynamodb:PutItem"], resources=[audit_table.table_arn]
            )
        )
        self.api_role.add_to_policy(
            iam.PolicyStatement(
                sid="StartBillingWorker",
                actions=["lambda:InvokeFunction"],
                resources=[self.billing_worker.function_arn],
            )
        )

        self.api = apigw.HttpApi(
            self,
            "HttpApi",
            api_name="school-finance-api",
            description="School fees and payroll (Cognito ID tokens)",
            create_default_stage=False,
            cors_preflight=apigw.CorsPreflightOptions(
                allow_origins=list(cors_allowed_origins),
                allow_methods=[
                    apigw.CorsHttpMethod.GET,
                    apigw.CorsHttpMethod.POST,
                    apigw.CorsHttpMethod.PUT,
                    apigw.CorsHttpMethod.OPTIONS,
                ],
                allow_headers=["authorization", "content-type"],
                max_age=Duration.hours(1),
            ),
            # Every route needs a valid ID token from the school pool (custom:school_id).
            default_authorizer=authorizers.HttpUserPoolAuthorizer(
                "CognitoAuthorizer", user_pool, user_pool_clients=list(user_pool_clients)
            ),
        )
        self.access_logs = logs.LogGroup(
            self,
            "AccessLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.stage = apigw.HttpStage(
            self,
            "Stage",
            http_api=self.api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigw.ThrottleSettings(burst_limit=40, rate_limit=20),
            access_log_settings=_AccessLogs(self.access_logs),  # metadata only: no bodies, no IPs
        )
        integration = integrations.HttpLambdaIntegration("Lambda", self.function)
        for path, method in ROUTES:
            self.api.add_routes(path=path, methods=[method], integration=integration)

        # --- the Paystack webhook: authenticated by its signature, not a token ---------------
        self.webhook_role = role("WebhookRole", "finance paystack webhook: verified payments only")
        self.webhook = function(
            "PaystackWebhook",
            "finance.handlers.paystack_webhook.handler",
            self.webhook_role,
            Duration.seconds(30),
            512,
            {**paystack_env, "POWERTOOLS_SERVICE_NAME": "finance-paystack-webhook"},
        )
        read_paystack_secret(self.webhook_role)
        self.webhook_role.add_to_policy(
            iam.PolicyStatement(
                sid="PaymentsByReference",
                actions=["dynamodb:Query"],
                resources=[f"{table.table_arn}/index/PaymentsByProviderReference"],
            )
        )
        webhook_routes = self.api.add_routes(
            path=WEBHOOK_ROUTE,
            methods=[apigw.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("Webhook", self.webhook),
            authorizer=apigw.HttpNoneAuthorizer(),
        )
        for route in webhook_routes:
            Validations.of(route.node.default_child).acknowledge(  # type: ignore[arg-type]
                Acknowledgment(
                    id="AwsSolutions-APIG4",
                    reason="Paystack can't sign in: every request's HMAC-SHA512 signature over the "
                    "raw body is verified (constant time, 300 s replay window) before anything "
                    "is read.",
                )
            )

        # --- hourly sweep of online payments still pending --------------------------------------
        self.sweep_role = role(
            "PaymentSweepRole", "finance payment sweep: verifies pending online payments"
        )
        self.sweep = function(
            "PaymentSweep",
            "finance.handlers.payment_sweep.handler",
            self.sweep_role,
            Duration.minutes(5),
            512,
            {**paystack_env, "POWERTOOLS_SERVICE_NAME": "finance-payment-sweep"},
        )
        read_paystack_secret(self.sweep_role)
        events.Rule(
            self,
            "PaymentSweepSchedule",
            rule_name="finance-payment-sweep-hourly",
            description="Verify online payments still pending (failures send no webhook)",
            schedule=events.Schedule.rate(Duration.hours(1)),
            targets=[targets.LambdaFunction(self.sweep, retry_attempts=2)],
        )

        # --- event consumer ----------------------------------------------------------------------
        self.consumer_role = role(
            "ConsumerRole", "finance event consumer: student and fee-schedule events"
        )
        self.consumer = function(
            "EventConsumer",
            "finance.handlers.event_consumer.handler",
            self.consumer_role,
            CONSUMER_TIMEOUT,
            512,
            {
                "INGESTION_BUCKET_NAME": ingestion_bucket_arn.split(":::", 1)[-1],
                "POWERTOOLS_SERVICE_NAME": "finance-event-consumer",
            },
        )
        fee_schedules = f"{ingestion_bucket_arn}/processed/fee_schedule/*"
        self.consumer_role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadFeeSchedules", actions=["s3:GetObject"], resources=[fee_schedules]
            )
        )
        self.consumer.add_event_source(
            sources.SqsEventSource(
                inbound_queue, 
                batch_size=10, 
                report_batch_item_failures=True,
                enabled=self.node.try_get_context("pollersEnabled") == "true",
            )

        )

        # --- overdue reminders: daily ------------------------------------------------------------
        self.overdue_role = role(
            "OverdueRole", "finance overdue job: reminders for unpaid invoices"
        )
        self.overdue_job = function(
            "OverdueJob",
            "finance.handlers.overdue_job.handler",
            self.overdue_role,
            Duration.minutes(5),
            512,
            {"POWERTOOLS_SERVICE_NAME": "finance-overdue-job"},
        )
        self.overdue_role.add_to_policy(
            iam.PolicyStatement(
                sid="OpenInvoicesIndex",
                actions=["dynamodb:Query"],
                resources=[f"{table.table_arn}/index/OpenInvoicesByDueDate"],
            )
        )
        events.Rule(
            self,
            "OverdueSchedule",
            rule_name="finance-overdue-daily",
            description="Daily overdue reminders",
            schedule=OVERDUE_SCHEDULE,
            targets=[targets.LambdaFunction(self.overdue_job, retry_attempts=2)],
        )
        overdue_alarm = cloudwatch.Alarm(
            self,
            "OverdueJobFailed",
            alarm_name="finance-overdue-job-failed",
            alarm_description=(
                "The daily overdue job failed: reminders weren't sent. "
                "Check its logs; it is safe to re-run."
            ),
            metric=self.overdue_job.metric_errors(
                period=Duration.hours(1), statistic=cloudwatch.Stats.SUM
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        overdue_alarm.add_alarm_action(cw_actions.SnsAction(ops_topic))
        overdue_alarm.add_ok_action(cw_actions.SnsAction(ops_topic))

        ingestion = nag_resource_label(self, ingestion_bucket_arn)
        for fn_role, extra in (
            (self.worker_role, ()),
            (self.api_role, ()),
            (self.consumer_role, (ingestion,)),
            (self.overdue_role, ()),
            (self.webhook_role, ()),
            (self.sweep_role, ()),
        ):
            acks = [Acknowledgment(id="AwsSolutions-IAM5[Resource::*]", reason=XRAY_REASON)]
            for label in extra:
                acks.append(
                    Acknowledgment(
                        id=f"AwsSolutions-IAM5[Resource::{label}/processed/fee_schedule/*]",
                        reason="Fee-schedule claim-check files only, read-only.",
                    )
                )
            Validations.of(fn_role.node.find_child("DefaultPolicy")).acknowledge(*acks)

    @property
    def url(self) -> str:
        return str(self.stage.url)
