"""Paystack webhook (public route, no JWT: the signature is the authentication).

1. Verify the signature over the raw body (constant time). Failure: 401 + metric.
2. Events this service doesn't handle: 200, logged by type only.
3. Unknown reference: 200 + alarm metric (don't make Paystack retry forever).
4. Verify server-side with Paystack; amount, currency and status must match.
5. Duplicates change nothing (transitions are conditional).
6. The ledger posting is written to the table and queued by the postings pipe: the
   ledger is never called inside this request.
If Paystack's verify call fails, 500: Paystack retries (live: up to 72 hours).
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from finance.metrics import PowertoolsMetrics
from finance.online_payments import OnlinePayments
from finance.providers.paystack import PaystackSecrets, ProviderUnavailableError, verify_signature
from finance.providers.runtime import online_payments, paystack_secrets

logger = Logger()
metrics = PowertoolsMetrics()


@cache
def _payments() -> OnlinePayments:
    return online_payments(boto3.client("dynamodb"), metrics)


def _raw_body(event: dict[str, Any]) -> bytes:
    body = event.get("body") or ""
    return base64.b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")


def _reply(status: int) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": "{}"}


def handle(
    event: dict[str, Any],
    payments: OnlinePayments,
    secrets_loader: Callable[[], PaystackSecrets],
    now: int,
) -> dict[str, Any]:
    raw = _raw_body(event)
    secrets = secrets_loader()
    scheme = verify_signature(
        raw,
        event.get("headers") or {},
        signing_secrets=secrets.signing_secrets,
        legacy_secret_key=secrets.secret_key,
        now=now,
    )
    if scheme is None:
        payments.metrics.count("WebhookSignatureRejected")
        return _reply(401)
    try:
        body = json.loads(raw)
    except ValueError:
        return _reply(400)
    try:
        outcome = payments.handle_event(body if isinstance(body, dict) else {})
    except ProviderUnavailableError:
        return _reply(500)  # Paystack retries; nothing was changed
    logger.info(
        "webhook", event_type=str(body.get("event"))[:60], outcome=outcome, scheme=scheme
    )  # no data
    return _reply(200)


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return handle(event, _payments(), paystack_secrets, int(time.time()))
