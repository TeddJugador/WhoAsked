"""Paystack: webhook signatures, transaction initialize and verify.

From Paystack's documentation (read 2026-11-29, docs/v2 "Webhooks" and the Transactions API):

- Current header: ``Paystack-Signature: t=<unix seconds>,v1=<key id>:<hex>`` (one ``v1``
  per active signing secret; two during rotation). Signature: lower-case hex
  HMAC-SHA512 over ``t + "." + raw body``, keyed with the whole webhook signing secret
  (``whsec_...``). Reject if ``t`` is more than 300 s from our clock (replay protection).
- Deprecated header, sent while the integration has a secret key: ``X-Paystack-Signature``,
  hex HMAC-SHA512 of the raw body keyed with the secret key, no timestamp. Used here only
  when ``Paystack-Signature`` is absent (integrations without a signing secret yet).
- Events: ``charge.success`` is the only one this service acts on. Paystack sends no
  failed-charge webhook: failures are found by verifying (the status route and the sweep).
- ``POST /transaction/initialize`` (Bearer secret key): email, amount in subunits,
  currency, reference (letters, digits, -, ., =), callback_url -> data.authorization_url.
- ``GET /transaction/verify/{reference}``: the transaction's status is ``data.status``
  (success, failed, abandoned, reversed, ...); the top-level ``status`` is the API call's.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.paystack.co"
TOLERANCE_SECONDS = 300
TIMEOUT_SECONDS = 10.0
_DIGITS = re.compile(r"^[0-9]+$")
_HEX_SHA512 = re.compile(r"^[0-9a-f]{128}$")
REFERENCE = re.compile(r"^[A-Za-z0-9.=-]{1,100}$")


class ProviderUnavailableError(RuntimeError):
    """Paystack didn't answer usefully: retry later. Messages carry no payment data."""


# --- webhook signatures --------------------------------------------------------------------


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), None)


def verify_signature(
    raw_body: bytes,
    headers: Mapping[str, str],
    *,
    signing_secrets: Sequence[str],
    legacy_secret_key: str | None,
    now: int,
) -> str | None:
    """The scheme that matched ("v1" or "legacy"), or None. Constant-time comparisons."""
    header = _header(headers, "Paystack-Signature")
    if header is not None:
        timestamp: int | None = None
        signatures: list[str] = []
        for part in header.split(","):
            key, sep, value = part.partition("=")
            if not sep:
                continue
            key, value = key.strip(), value.strip()
            if key == "t":
                if timestamp is not None or not _DIGITS.fullmatch(value):
                    return None
                timestamp = int(value)
            elif key == "v1":
                _kid, sep2, hex_sig = value.partition(":")
                if sep2:
                    signatures.append(hex_sig)
        if timestamp is None or not signatures or abs(now - timestamp) > TOLERANCE_SECONDS:
            return None
        message = str(timestamp).encode("ascii") + b"." + raw_body
        for secret in signing_secrets:
            expected = hmac.new(secret.encode(), message, hashlib.sha512).hexdigest()
            if any(
                _HEX_SHA512.fullmatch(s) and hmac.compare_digest(expected, s) for s in signatures
            ):
                return "v1"
        return None
    legacy = _header(headers, "X-Paystack-Signature")
    if legacy is not None and legacy_secret_key:
        expected = hmac.new(legacy_secret_key.encode(), raw_body, hashlib.sha512).hexdigest()
        if _HEX_SHA512.fullmatch(legacy) and hmac.compare_digest(expected, legacy):
            return "legacy"
    return None


# --- the API -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedTransaction:
    reference: str
    status: str  # Paystack's data.status: success, failed, abandoned, reversed, ongoing...
    amount_minor: int
    currency: str


class PaystackClient:
    def __init__(self, secret_key: Callable[[], str], client: httpx.Client | None = None) -> None:
        self._key = secret_key
        self._client = client or httpx.Client(base_url=API, timeout=TIMEOUT_SECONDS)

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self._client.request(
                method, path, json=body, headers={"Authorization": f"Bearer {self._key()}"}
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                f"Paystack request failed ({type(exc).__name__})"
            ) from None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if (
            response.status_code != 200
            or not isinstance(payload, dict)
            or payload.get("status") is not True
        ):
            raise ProviderUnavailableError(
                f"Paystack refused the request (HTTP {response.status_code})"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ProviderUnavailableError("Paystack returned no data")
        return data

    def initialize(
        self,
        *,
        email: str,
        amount_minor: int,
        currency: str,
        reference: str,
        callback_url: str | None,
        metadata: dict[str, str],
    ) -> str:
        if not REFERENCE.fullmatch(reference):
            raise ValueError("Paystack references allow letters, digits, -, . and =")
        body: dict[str, Any] = {
            "email": email,
            "amount": str(amount_minor),  # subunits (cents)
            "currency": currency,
            "reference": reference,
            "metadata": json.dumps(metadata),  # IDs only
        }
        if callback_url:
            body["callback_url"] = callback_url
        url = self._call("POST", "/transaction/initialize", body).get("authorization_url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ProviderUnavailableError("Paystack returned no checkout URL")
        return url

    def verify(self, reference: str) -> VerifiedTransaction:
        if not REFERENCE.fullmatch(reference):
            raise ValueError("not a Paystack reference")
        data = self._call("GET", f"/transaction/verify/{reference}")
        try:
            return VerifiedTransaction(
                reference=str(data["reference"]),
                status=str(data["status"]),
                amount_minor=int(data["amount"]),
                currency=str(data["currency"]),
            )
        except (KeyError, TypeError, ValueError):
            raise ProviderUnavailableError("Paystack's verify response was incomplete") from None


@dataclass(frozen=True)
class PaystackSecrets:
    secret_key: str
    signing_secrets: tuple[str, ...]  # whsec_... (two while rotating)


def parse_secret(raw: str) -> PaystackSecrets:
    """Secrets Manager JSON: {"secretKey": "sk_...", "webhookSigningSecrets": ["whsec_..."]}."""
    try:
        value = json.loads(raw)
        key = value["secretKey"]
        signing = tuple(value.get("webhookSigningSecrets") or ())
    except (ValueError, KeyError, TypeError):
        raise ValueError(
            "the Paystack secret needs secretKey (and webhookSigningSecrets)"
        ) from None
    if not isinstance(key, str) or not key.startswith("sk_"):
        raise ValueError("secretKey must be a Paystack secret key (sk_...)")
    if not all(isinstance(s, str) and s.startswith("whsec_") for s in signing):
        raise ValueError("webhookSigningSecrets must be whsec_... values")
    return PaystackSecrets(key, signing)
