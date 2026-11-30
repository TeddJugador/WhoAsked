"""FinanceStack: school fees and payroll, wrapping FinancialLedgerAPI as the cash book.

So far: tables and key, the transactional-outbox pipe, the inbound event queue, ledger
postings (a second pipe, the ledger-postings queue and the posting worker) and their
alarms. The API, fees and payroll arrive with the later phases.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_events as events
from aws_cdk import aws_sns as sns
from constructs import Construct

from infra.constructs.dependencies_layer import DependenciesLayer
from infra.constructs.finance.alarms import FinanceAlarms
from infra.constructs.finance.fees_api import PAYMENT_SERVICES, FeesApi
from infra.constructs.finance.inbox import FinanceInbox
from infra.constructs.finance.outbox_pipe import OutboxPipe
from infra.constructs.finance.postings import LedgerPostings
from infra.constructs.finance.reconciliation import SERVICE_NAME as RECONCILIATION_SERVICE
from infra.constructs.finance.reconciliation import Reconciliation
from infra.constructs.finance.tables import FinanceTables
from infra.constructs.ingestion_bucket import bucket_arn_for_name, ingestion_bucket_name
from infra.finance_config import FinanceConfig


class FinanceStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: FinanceConfig,
        event_bus: events.IEventBus,
        ops_alerts_topic: sns.ITopic,
        user_pool: cognito.IUserPool,
        layer_asset_path: str | Path,
        user_pool_clients: Sequence[cognito.IUserPoolClient] = (),
        cors_allowed_origins: Sequence[str] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.config = config
        self.user_pool = user_pool  # the API's JWT authorizer (fees phase)
        # Read-only, processed/fee_schedule/* only (granted to the event consumer later).
        self.fee_schedule_objects_arn = (
            f"{bucket_arn_for_name(self, ingestion_bucket_name(self))}/processed/fee_schedule/*"
        )

        self.tables = FinanceTables(self, "Tables")
        self.outbox = OutboxPipe(
            self,
            "Outbox",
            table=self.tables.finance,
            key=self.tables.key,
            audit_table=self.tables.audit,
            event_bus=event_bus,
        )
        self.inbox = FinanceInbox(self, "Inbox", event_bus=event_bus)
        self.dependencies_layer = DependenciesLayer(
            self, "Dependencies", asset_path=layer_asset_path
        ).layer
        self.postings = LedgerPostings(
            self,
            "Postings",
            config=config,
            table=self.tables.finance,
            key=self.tables.key,
            audit_table=self.tables.audit,
            event_bus=event_bus,
            layer=self.dependencies_layer,
        )
        self.fees = FeesApi(
            self,
            "Fees",
            table=self.tables.finance,
            audit_table=self.tables.audit,
            key=self.tables.key,
            layer=self.dependencies_layer,
            inbound_queue=self.inbox.queue,
            ingestion_bucket_arn=bucket_arn_for_name(self, ingestion_bucket_name(self)),
            user_pool=user_pool,
            user_pool_clients=user_pool_clients,
            cors_allowed_origins=cors_allowed_origins,
            ops_topic=ops_alerts_topic,
            paystack_secret_name=config.paystack_secret_name,
            paystack_callback_url=config.paystack_callback_url,
        )
        self.reconciliation = Reconciliation(
            self,
            "Reconciliation",
            table=self.tables.finance,
            audit_table=self.tables.audit,
            key=self.tables.key,
            layer=self.dependencies_layer,
            ledger_table_name=config.ledger_table_name,
            ops_topic=ops_alerts_topic,
        )
        self.alarms = FinanceAlarms(
            self,
            "Alarms",
            topic=ops_alerts_topic,
            dead_letter_queues={
                "finance-outbox-dlq-not-empty": (
                    self.outbox.dead_letter_queue,
                    "Outbox records failed to publish after retries: events for committed "
                    "changes are missing from the bus. Inspect the DLQ, fix the cause, and "
                    "republish from the outbox items (kept 7 days).",
                ),
                "finance-postings-dlq-not-empty": (
                    self.postings.dead_letter_queue,
                    "Ledger postings failed 5 times (the ledger unavailable or misconfigured). "
                    "Check the posting worker's logs; redrive once the ledger is reachable.",
                ),
                "finance-postings-pipe-dlq-not-empty": (
                    self.postings.pipe_dead_letter_queue,
                    "New postings couldn't be queued for the ledger. Check the postings "
                    "pipe's log group, then requeue the PENDING postings.",
                ),
                "finance-inbound-dlq-not-empty": (
                    self.inbox.dead_letter_queue,
                    "Inbound student, guardian or fee-schedule events failed 3 times. "
                    "Inspect and redrive the DLQ once the cause is fixed.",
                ),
            },
        )

        self.alarms.add_posting_rejected_alarm(topic=ops_alerts_topic)
        self.alarms.add_count_alarm(
            topic=ops_alerts_topic,
            name="finance-reconciliation-mismatch",
            metric_name="ReconciliationMismatch",
            services=(RECONCILIATION_SERVICE,),
            threshold=0,
            description="Our postings and the ledger disagree: see the day's report in the finance "
            "reports bucket (reconciliation/<school>/<date>.json) before posting anything else.",
        )
        self.alarms.add_count_alarm(
            topic=ops_alerts_topic,
            name="finance-payment-disputed",
            metric_name="PaymentDisputed",
            services=PAYMENT_SERVICES,
            threshold=0,
            description="Paystack's verified amount or currency didn't match a payment: it was NOT "
            "credited. Compare the payment with Paystack's dashboard before acting.",
        )
        self.alarms.add_count_alarm(
            topic=ops_alerts_topic,
            name="finance-unknown-payment-reference",
            metric_name="UnknownPaymentReference",
            services=("finance-paystack-webhook",),
            threshold=0,
            description="Paystack reported a successful charge this service has no payment for. "
            "Find it on Paystack's dashboard; another integration may share the account.",
        )
        self.alarms.add_count_alarm(
            topic=ops_alerts_topic,
            name="finance-webhook-signatures-rejected",
            metric_name="WebhookSignatureRejected",
            services=("finance-paystack-webhook",),
            threshold=5,  # spec 4: "> 5 in 5 minutes"
            description="Several Paystack webhooks failed signature checks: a wrong or rotated "
            "signing secret (scripts/set_paystack_secret.py), or forged requests.",
        )

        CfnOutput(self, "FinanceApiUrl", value=self.fees.url)
        CfnOutput(self, "FinanceReportsBucketName", value=self.reconciliation.bucket.bucket_name)
        CfnOutput(self, "FinanceTableName", value=self.tables.finance.table_name)
        CfnOutput(self, "FinanceAuditTableName", value=self.tables.audit.table_name)
        CfnOutput(self, "LedgerPostingsQueueUrl", value=self.postings.queue.queue_url)
        CfnOutput(
            self, "PostingsDeadLetterQueueUrl", value=self.postings.dead_letter_queue.queue_url
        )
        CfnOutput(self, "OutboxDeadLetterQueueUrl", value=self.outbox.dead_letter_queue.queue_url)
        CfnOutput(self, "InboundQueueUrl", value=self.inbox.queue.queue_url)
        CfnOutput(self, "InboundDeadLetterQueueUrl", value=self.inbox.dead_letter_queue.queue_url)
