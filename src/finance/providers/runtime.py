"""Wiring online payments in a Lambda: the Paystack client from Secrets Manager."""

from __future__ import annotations

import os
from functools import cache

from aws_lambda_powertools.utilities import parameters

from finance.metrics import MetricsSink
from finance.online_payments import OnlinePayments
from finance.providers.paystack import PaystackClient, PaystackSecrets, parse_secret
from finance.store import DynamoClient

CACHE_SECONDS = 300


def paystack_secrets() -> PaystackSecrets:
    """Cached five minutes per container, so a rotated secret is picked up quickly."""
    return parse_secret(
        str(parameters.get_secret(os.environ["PAYSTACK_SECRET_NAME"], max_age=CACHE_SECONDS))
    )


@cache
def _client() -> PaystackClient:
    return PaystackClient(secret_key=lambda: paystack_secrets().secret_key)


def online_payments(dynamodb: DynamoClient, metrics: MetricsSink) -> OnlinePayments:
    return OnlinePayments(
        dynamodb=dynamodb,
        table=os.environ["FINANCE_TABLE_NAME"],
        audit_table=os.environ["FINANCE_AUDIT_TABLE_NAME"],
        provider_client=_client,
        metrics=metrics,
        callback_url=os.environ.get("PAYSTACK_CALLBACK_URL") or None,
    )
