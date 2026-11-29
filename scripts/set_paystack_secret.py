"""Store the Paystack keys the finance service uses, in Secrets Manager.

    python scripts/set_paystack_secret.py

Prompts (without echoing) for the secret key (sk_test_... or sk_live_...) and the webhook
signing secret (whsec_..., Paystack Dashboard > Developers > API configuration > Webhook
signing secret; leave blank if your integration has none yet: the deprecated
X-Paystack-Signature header is then verified with the secret key). Writes JSON
{"secretKey": ..., "webhookSigningSecrets": [...]} to the secret named by cdk.json's
financePaystackSecretName (default finance/paystack). Keys never touch disk or the screen.
"""

from __future__ import annotations

import getpass
import json
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from finance.providers.paystack import parse_secret  # noqa: E402


def main() -> None:
    context = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
    name = context.get("financePaystackSecretName") or "finance/paystack"
    secret_key = getpass.getpass("Paystack secret key (sk_...): ").strip()
    signing = getpass.getpass("Webhook signing secret (whsec_..., blank if none yet): ").strip()
    value = json.dumps(
        {"secretKey": secret_key, "webhookSigningSecrets": [signing] if signing else []}
    )
    try:
        parse_secret(value)
    except ValueError as exc:
        sys.exit(str(exc))
    client = boto3.client("secretsmanager")
    try:
        client.put_secret_value(SecretId=name, SecretString=value)
        print(f"Updated {name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        client.create_secret(
            Name=name, SecretString=value, Description="Paystack keys for the finance service"
        )
        print(f"Created {name}")


if __name__ == "__main__":
    main()
