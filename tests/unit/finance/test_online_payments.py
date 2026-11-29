"""Online payments (Paystack) end to end on moto, and the webhook's signature rules."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest

from finance.handlers.paystack_webhook import handle
from finance.ledger.accounts import chart_of_accounts
from finance.ledger.memory import InMemoryLedger
from finance.online_payments import OnlinePayments
from finance.payments import Payments
from finance.posting_worker import PostingWorker
from finance.providers.paystack import (
    PaystackClient,
    PaystackSecrets,
    ProviderUnavailableError,
    VerifiedTransaction,
    parse_secret,
    verify_signature,
)
from finance.store import account_pk, from_item, to_item
from tests.unit.finance.finance_harness import AUDIT_TABLE, FINANCE_TABLE, NOW, FinanceHarness
from tests.unit.finance.test_fees_service import ANN, BEN, SID, School

SECRETS = PaystackSecrets("sk_test_abc", ("whsec_current",))
CHECKOUT = "https://checkout.paystack.com/abc123"


# --- signatures, exactly as Paystack documents them ------------------------------------------


def _v1(body: bytes, t: int, secret: str = "whsec_current") -> str:
    return hmac.new(secret.encode(), str(t).encode() + b"." + body, hashlib.sha512).hexdigest()


def _check(body: bytes, headers: dict[str, str], now: int = 1_760_270_400) -> str | None:
    return verify_signature(
        body,
        headers,
        signing_secrets=SECRETS.signing_secrets,
        legacy_secret_key=SECRETS.secret_key,
        now=now,
    )


BODY = b'{"event":"charge.success","data":{"reference":"PAY-1","amount":500000}}'
T = 1_760_270_400


def test_current_signature_scheme() -> None:
    assert _check(BODY, {"Paystack-Signature": f"t={T},v1=whk_3f9a:{_v1(BODY, T)}"}) == "v1"
    assert (
        _check(BODY, {"paystack-signature": f"t={T},v1=whk_3f9a:{_v1(BODY, T)}"}) == "v1"
    )  # any header case


def test_rotation_carries_two_signatures() -> None:
    header = f"t={T},v1=whk_old:{_v1(BODY, T, 'whsec_previous')},v1=whk_new:{_v1(BODY, T)}"
    assert _check(BODY, {"Paystack-Signature": header}) == "v1"


@pytest.mark.parametrize(
    "headers",
    [
        {"Paystack-Signature": f"t={T},v1=whk_3f9a:{_v1(BODY + b' ', T)}"},  # body changed
        {"Paystack-Signature": f"t={T},v1=whk_3f9a:{_v1(BODY, T, 'whsec_other')}"},  # wrong secret
        {
            "Paystack-Signature": f"t={T - 301},v1=whk_3f9a:{_v1(BODY, T - 301)}"
        },  # replayed: too old
        {"Paystack-Signature": f"t={T + 301},v1=whk_3f9a:{_v1(BODY, T + 301)}"},  # from the future
        {"Paystack-Signature": f"t={T},t={T},v1=whk_3f9a:{_v1(BODY, T)}"},  # two timestamps
        {"Paystack-Signature": f"v1=whk_3f9a:{_v1(BODY, T)}"},  # no timestamp
        {"Paystack-Signature": f"t={T},v1=whk_3f9a:{_v1(BODY, T).upper()}"},  # not lower-case hex
        {},  # no signature at all
    ],
)
def test_invalid_signatures_are_rejected(headers: dict[str, str]) -> None:
    assert _check(BODY, headers) is None


def test_the_deprecated_header_is_a_fallback_only() -> None:
    legacy = hmac.new(b"sk_test_abc", BODY, hashlib.sha512).hexdigest()
    assert _check(BODY, {"X-Paystack-Signature": legacy}) == "legacy"
    # When the current header is present it decides alone: an invalid one isn't rescued.
    assert (
        _check(
            BODY,
            {"Paystack-Signature": f"t={T},v1=whk:{'0' * 128}", "X-Paystack-Signature": legacy},
        )
        is None
    )
    assert _check(BODY + b"x", {"X-Paystack-Signature": legacy}) is None


def test_secret_parsing() -> None:
    parsed = parse_secret(
        json.dumps({"secretKey": "sk_live_x", "webhookSigningSecrets": ["whsec_a", "whsec_b"]})
    )
    assert parsed == PaystackSecrets("sk_live_x", ("whsec_a", "whsec_b"))
    for bad in (
        {"secretKey": "pk_live_x"},
        {"secretKey": "sk_x", "webhookSigningSecrets": ["nope"]},
        {},
    ):
        with pytest.raises(ValueError):  # noqa: PT011 - the message differs by case
            parse_secret(json.dumps(bad))


# --- the HTTP client against Paystack's documented responses --------------------------------------


def test_initialize_and_verify_requests() -> None:
    seen: list[httpx.Request] = []

    def paystack(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/transaction/initialize":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "message": "Authorization URL created",
                    "data": {
                        "authorization_url": CHECKOUT,
                        "access_code": "abc123",
                        "reference": "PAY-1",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "status": True,
                "message": "Verification successful",
                "data": {
                    "reference": "PAY-1",
                    "status": "success",
                    "amount": 500000,
                    "currency": "ZAR",
                },
            },
        )

    client = PaystackClient(
        lambda: "sk_test_abc",
        httpx.Client(base_url="https://api.paystack.co", transport=httpx.MockTransport(paystack)),
    )
    assert (
        client.initialize(
            email="p@example.com",
            amount_minor=500_000,
            currency="ZAR",
            reference="PAY-1",
            callback_url=None,
            metadata={"paymentId": "PAY-1"},
        )
        == CHECKOUT
    )
    assert client.verify("PAY-1") == VerifiedTransaction("PAY-1", "success", 500_000, "ZAR")
    init = json.loads(seen[0].content)
    assert seen[0].headers["Authorization"] == "Bearer sk_test_abc"
    assert (init["amount"], init["currency"], init["reference"]) == (
        "500000",
        "ZAR",
        "PAY-1",
    )  # subunits
    assert seen[1].url.path == "/transaction/verify/PAY-1"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"status": False, "message": "Invalid key"}),
        httpx.Response(503, text="down"),
        httpx.Response(200, json={"status": True}),
    ],
)
def test_unhelpful_answers_are_unavailable(response: httpx.Response) -> None:
    client = PaystackClient(
        lambda: "sk",
        httpx.Client(
            base_url="https://api.paystack.co", transport=httpx.MockTransport(lambda r: response)
        ),
    )
    with pytest.raises(ProviderUnavailableError):
        client.verify("PAY-1")


# --- the flow -----------------------------------------------------------------------------


class FakePaystack:
    def __init__(self) -> None:
        self.verified: dict[str, VerifiedTransaction] = {}
        self.initialized: list[dict[str, Any]] = []
        self.down = False

    def initialize(self, **kwargs: Any) -> str:
        if self.down:
            raise ProviderUnavailableError("down")
        self.initialized.append(kwargs)
        return CHECKOUT

    def verify(self, reference: str) -> VerifiedTransaction:
        if self.down:
            raise ProviderUnavailableError("down")
        return self.verified[reference]


class Online:
    def __init__(
        self, school: School, *, prepay: bool = False, providers: tuple[str, ...] = ("PAYSTACK",)
    ) -> None:
        self.school, self.fh = school, school.fh
        config = from_item(self.fh.item(FINANCE_TABLE, f"SCHOOL#{SID}", "CONFIG#v1"))  # type: ignore[arg-type]
        config.update(
            {
                "SK": "CONFIG#v2",
                "version": 2,
                "paymentProviders": list(providers),
                "allowOnlinePrepayment": prepay,
            }
        )
        self.fh.dynamodb.put_item(TableName=FINANCE_TABLE, Item=to_item(config))
        self.paystack = FakePaystack()
        self.clock = [NOW]
        self.online = OnlinePayments(
            self.fh.dynamodb,
            FINANCE_TABLE,
            AUDIT_TABLE,
            lambda: self.paystack,
            self.fh.metrics,
            now=lambda: self.clock[0],
        )
        school.api.online = lambda: self.online
        self.ledger = InMemoryLedger()
        for account in chart_of_accounts(SID, ("PAYSTACK",)):
            self.ledger.open_account(account.account_id, account.opening_balance_major)
        payments = Payments(self.fh.dynamodb, FINANCE_TABLE, AUDIT_TABLE, now=lambda: NOW)
        self.worker = PostingWorker(
            dynamodb=self.fh.dynamodb,
            table_name=FINANCE_TABLE,
            ledger=self.ledger,
            metrics=self.fh.metrics,
            logger=self.fh.logger,
            now=lambda: NOW,
            on_settled=payments.on_posting_settled,
        )

    def parent(
        self,
        route: str,
        body: Any = None,
        path: dict[str, str] | None = None,
        guardian: str = "GRD-1",
    ) -> tuple[int, Any]:
        self.school.api.handle  # noqa: B018 - keep the API wired
        claims = {
            "sub": f"USR-{guardian}",
            "custom:school_id": SID,
            "cognito:groups": "[parent]",
            "custom:guardian_id": guardian,
            "email": "parent@example.com",
        }
        result = self.school.api.handle(
            {
                "routeKey": route,
                "requestContext": {"authorizer": {"jwt": {"claims": claims}}},
                "pathParameters": path or {},
                "body": json.dumps(body) if body is not None else None,
            }
        )
        return result["statusCode"], json.loads(result["body"])

    def start(
        self, amount: int = 500_000, guardian: str = "GRD-1", student: str = ANN
    ) -> tuple[int, Any]:
        return self.parent(
            "POST /fees/accounts/{studentId}/payments/online",
            {"amountMinor": amount},
            {"studentId": student},
            guardian,
        )

    def webhook(
        self, payload: dict[str, Any], *, secret: str = "whsec_current", now: int | None = None
    ) -> int:
        body = json.dumps(payload).encode()
        t = int(time.time()) if now is None else now
        event = {
            "body": body.decode(),
            "headers": {"paystack-signature": f"t={t},v1=whk_1:{_v1(body, t, secret)}"},
        }
        return int(handle(event, self.online, lambda: SECRETS, int(time.time()))["statusCode"])

    def payment(self, payment_id: str, student: str = ANN) -> dict[str, Any]:
        return from_item(
            self.fh.item(FINANCE_TABLE, account_pk(SID, student), f"PAYMENT#{payment_id}")
        )  # type: ignore[arg-type]

    def events(self, detail_type: str) -> list[dict[str, Any]]:
        return [
            json.loads(i["detail"]["S"])["data"]
            for i in self.fh.outbox()
            if i["detailType"]["S"] == detail_type
        ]


@pytest.fixture
def online(fh: FinanceHarness) -> Online:
    school = School(fh)
    school.enrol(ANN, "4", "GRD-1")
    school.issue(school.run(version=school.publish_fees()))  # Ann owes R13,000
    return Online(school)


def test_a_parent_pays_online_end_to_end(online: Online) -> None:
    status, body = online.start(500_000)
    assert (status, body["status"], body["authorizationUrl"]) == (201, "PENDING_PROVIDER", CHECKOUT)
    payment_id = body["paymentId"]
    (init,) = online.paystack.initialized
    assert (init["email"], init["amount_minor"], init["reference"], init["currency"]) == (
        "parent@example.com",
        500_000,
        payment_id,
        "ZAR",
    )
    assert online.payment(payment_id)["paymentStatus"] == "PENDING_PROVIDER"

    online.paystack.verified[payment_id] = VerifiedTransaction(
        payment_id, "success", 500_000, "ZAR"
    )
    assert online.webhook({"event": "charge.success", "data": {"reference": payment_id}}) == 200
    assert (
        online.payment(payment_id)["paymentStatus"] == "PENDING_LEDGER"
    )  # settled only by the verified webhook

    online.worker.process(SID, f"{SID}:payment:{payment_id}")
    assert online.payment(payment_id)["paymentStatus"] == "ALLOCATED"
    transfer = online.ledger.transactions[f"{SID}:payment:{payment_id}"]
    assert (transfer.amount, transfer.destination_account) == (
        "5000.00",
        f"{SID}:PROVIDER:PAYSTACK",
    )
    (settled,) = online.events("PaymentSettled")
    assert (
        settled["method"],
        settled["provider"],
        settled["providerReference"],
        settled["balanceAfterCents"],
    ) == ("PAYSTACK", "PAYSTACK", payment_id, 800_000)


def test_duplicate_webhooks_change_nothing(online: Online) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.verified[payment_id] = VerifiedTransaction(
        payment_id, "success", 500_000, "ZAR"
    )
    for _ in range(3):  # Paystack retries and resends: normal
        assert online.webhook({"event": "charge.success", "data": {"reference": payment_id}}) == 200
    postings = [
        i for i in online.fh.scan(FINANCE_TABLE) if i.get("itemType", {}).get("S") == "POSTING"
    ]
    assert len(postings) == 1
    assert (
        "UnknownPaymentReference",
        {},
    ) not in online.fh.metrics.counts  # a duplicate is not unknown


@pytest.mark.parametrize(
    ("verified", "reason"),
    [
        (VerifiedTransaction("X", "success", 50_000, "ZAR"), "AMOUNT_MISMATCH"),
        (VerifiedTransaction("X", "success", 500_000, "NGN"), "CURRENCY_MISMATCH"),
    ],
)
def test_a_mismatch_is_disputed_never_credited(
    online: Online, verified: VerifiedTransaction, reason: str
) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.verified[payment_id] = verified
    online.webhook({"event": "charge.success", "data": {"reference": payment_id}})
    payment = online.payment(payment_id)
    assert (payment["paymentStatus"], payment["disputeReason"]) == ("DISPUTED", reason)
    assert ("PaymentDisputed", {}) in online.fh.metrics.counts
    assert online.school.account(ANN)["balanceMinor"] == 1_300_000


def test_a_failed_charge_is_found_by_the_status_check(online: Online) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.verified[payment_id] = VerifiedTransaction(payment_id, "failed", 500_000, "ZAR")
    status, body = online.parent(
        "GET /fees/accounts/{studentId}/payments/{paymentId}",
        path={"studentId": ANN, "paymentId": payment_id},
    )
    assert (status, body["paymentStatus"], body["failureCode"]) == (200, "FAILED", "FAILED")
    (failed,) = online.events("PaymentFailed")
    assert failed == {
        "paymentId": payment_id,
        "accountId": f"ACC-{ANN}",
        "studentId": ANN,
        "amountCents": 500_000,
        "currency": "ZAR",
        "provider": "PAYSTACK",
        "failureCode": "FAILED",
    }


def test_abandoned_checkouts_fail_only_after_a_day(online: Online) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.verified[payment_id] = VerifiedTransaction(
        payment_id, "abandoned", 500_000, "ZAR"
    )
    online.clock[0] = NOW + timedelta(hours=2)
    assert online.online.sweep() == {"checked": 1}
    assert (
        online.payment(payment_id)["paymentStatus"] == "PENDING_PROVIDER"
    )  # they may still come back
    online.clock[0] = NOW + timedelta(hours=25)
    online.online.sweep()
    assert online.payment(payment_id)["paymentStatus"] == "FAILED"
    assert online.online.sweep() == {"checked": 0}  # resolved: no longer swept


def test_unknown_references_and_other_events(online: Online) -> None:
    assert online.webhook({"event": "charge.success", "data": {"reference": "PAY-NOT-OURS"}}) == 200
    assert ("UnknownPaymentReference", {}) in online.fh.metrics.counts
    assert online.webhook({"event": "transfer.success", "data": {"reference": "X"}}) == 200


def test_bad_signatures_are_refused_and_counted(online: Online) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.verified[payment_id] = VerifiedTransaction(
        payment_id, "success", 500_000, "ZAR"
    )
    assert (
        online.webhook(
            {"event": "charge.success", "data": {"reference": payment_id}}, secret="whsec_forged"
        )
        == 401
    )
    assert (
        online.webhook(
            {"event": "charge.success", "data": {"reference": payment_id}},
            now=int(time.time()) - 3600,
        )
        == 401
    )
    assert online.fh.metrics.counts.count(("WebhookSignatureRejected", {})) == 2
    assert online.payment(payment_id)["paymentStatus"] == "PENDING_PROVIDER"


def test_paystack_down_during_verification_means_retry(online: Online) -> None:
    payment_id = online.start()[1]["paymentId"]
    online.paystack.down = True
    assert online.webhook({"event": "charge.success", "data": {"reference": payment_id}}) == 500
    assert online.payment(payment_id)["paymentStatus"] == "PENDING_PROVIDER"


# --- starting: limits and settings --------------------------------------------------------


def test_no_more_than_is_owed_unless_prepayment_is_allowed(fh: FinanceHarness) -> None:
    school = School(fh)
    school.enrol(ANN, "4", "GRD-1")
    school.issue(school.run(version=school.publish_fees()))
    online = Online(school)
    assert online.start(1_300_001)[1] == {"error": "AMOUNT_EXCEEDS_OUTSTANDING"}
    assert online.start(1_300_000)[0] == 201
    Online(school, prepay=True)  # a newer config version allows it
    assert school.api.online is not None


def test_prepayment_allowed(fh: FinanceHarness) -> None:
    school = School(fh)
    school.enrol(ANN, "4", "GRD-1")
    online = Online(school, prepay=True)
    assert online.start(100_000)[0] == 201  # nothing owed yet: credit for next term


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ({"providers": ()}, (409, "ONLINE_PAYMENTS_NOT_ENABLED")),
        ({"down": True}, (502, "PROVIDER_UNAVAILABLE")),
    ],
)
def test_starting_can_fail_cleanly(
    fh: FinanceHarness, setup: dict[str, Any], expected: tuple[int, str]
) -> None:
    school = School(fh)
    school.enrol(ANN, "4", "GRD-1")
    school.issue(school.run(version=school.publish_fees()))
    online = Online(school, providers=setup.get("providers", ("PAYSTACK",)))
    online.paystack.down = setup.get("down", False)
    status, body = online.start()
    assert (status, body["error"]) == expected


# --- who may pay --------------------------------------------------------------------------


def test_only_authorised_guardians(online: Online) -> None:
    online.school.enrol(BEN, "2", "GRD-9")
    assert online.start(guardian="GRD-2")[0] == 403  # not Ann's guardian
    assert online.start(student=BEN)[0] == 403  # someone else's child
    assert online.start(student="STU-2026-77777")[0] == 403  # no such student: the same answer
    assert (
        online.parent("GET /fees/accounts/{studentId}/statement", path={"studentId": ANN})[0] == 200
    )


def test_a_relative_pays_for_a_while(online: Online) -> None:
    bursar = online.school.call
    assert online.start(guardian="GRD-AUNT")[0] == 403
    status, _ = bursar(
        "PUT /fees/accounts/{studentId}/payers/{guardianId}",
        {"until": "2027-06-30"},
        {"studentId": ANN, "guardianId": "GRD-AUNT"},
    )
    assert status == 200
    assert online.start(guardian="GRD-AUNT")[0] == 201
    online.school.api.now = lambda: NOW.replace(month=7, day=1)  # the arrangement ended
    assert online.start(guardian="GRD-AUNT")[0] == 403


def test_a_linked_guardian_can_be_revoked(online: Online) -> None:
    status, _ = online.school.call(
        "POST /fees/accounts/{studentId}/payers/{guardianId}/revoke",
        path={"studentId": ANN, "guardianId": "GRD-1"},
    )
    assert status == 200
    assert online.start()[0] == 403
    assert (
        online.parent("GET /fees/accounts/{studentId}/statement", path={"studentId": ANN})[0] == 403
    )
    actions = {from_item(a)["action"] for a in online.fh.scan(AUDIT_TABLE)}
    assert "PAYER_REVOKED" in actions


@pytest.mark.parametrize(
    ("path", "body", "error"),
    [
        ({"studentId": ANN, "guardianId": "bob"}, {}, "INVALID_GUARDIAN_ID"),
        ({"studentId": ANN, "guardianId": "GRD-2"}, {"until": "2020-01-01"}, "INVALID_UNTIL"),
        ({"studentId": ANN, "guardianId": "GRD-2"}, {"until": "soon"}, "INVALID_UNTIL"),
    ],
)
def test_payer_changes_are_validated(
    online: Online, path: dict[str, str], body: dict[str, Any], error: str
) -> None:
    assert (
        online.school.call("PUT /fees/accounts/{studentId}/payers/{guardianId}", body, path)[1][
            "error"
        ]
        == error
    )


def test_parents_cannot_manage_payers(online: Online) -> None:
    assert (
        online.parent(
            "PUT /fees/accounts/{studentId}/payers/{guardianId}",
            {},
            {"studentId": ANN, "guardianId": "GRD-1"},
        )[0]
        == 403
    )
