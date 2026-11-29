"""The caller, from the JWT claims API Gateway has already verified (never the body)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class Unauthenticated(PermissionError):
    pass


@dataclass(frozen=True)
class Caller:
    sub: str
    school_id: str
    groups: frozenset[str]
    guardian_id: str | None = None  # custom:guardian_id: parents only, set at sign-up, immutable
    email: str | None = None  # Paystack requires one to start a payment; never stored here

    def is_any(self, *groups: str) -> bool:
        return bool(self.groups & set(groups))


def caller_from(event: dict[str, Any]) -> Caller:
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
        sub, school = claims["sub"], claims["custom:school_id"]
    except (KeyError, TypeError):
        raise Unauthenticated("no verified identity") from None
    raw = claims.get("cognito:groups", [])
    # HTTP APIs pass groups as a string like "[bursar admin]".
    groups = raw.strip("[]").replace(",", " ").split() if isinstance(raw, str) else list(raw)
    return Caller(
        sub=sub,
        school_id=school,
        groups=frozenset(groups),
        guardian_id=claims.get("custom:guardian_id") or None,
        email=claims.get("email") or None,
    )
