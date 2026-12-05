"""JWT verification utilities for hosted Supabase Auth access tokens."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from clinic_management.domain.shared._invariants import require_utc
from clinic_management.domain.shared.errors import AuthenticationError


@dataclass(frozen=True, kw_only=True)
class JwtClaims:
    """Verified claims extracted from a Supabase Auth access token."""

    sub: UUID
    iss: str
    aud: str
    exp: datetime
    session_id: UUID | None = None
    auth_version: int | None = None


def _b64url_decode(segment: str) -> bytes:
    """Decode an unpadded base64url segment."""
    if not segment or not segment.isascii():
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid") from exc


def _parse_json_object(raw: bytes) -> dict[str, object]:
    """Parse a JSON object without accepting non-dict payloads."""
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid") from exc
    if not isinstance(parsed, dict):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    return parsed


def _parse_uuid_claim(value: object) -> UUID:
    """Parse a required UUID claim."""
    if not isinstance(value, str):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    try:
        return UUID(value)
    except ValueError as exc:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid") from exc


def _parse_timestamp(value: object) -> datetime:
    """Parse a numeric UNIX timestamp claim into an aware UTC datetime."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    return datetime.fromtimestamp(value, tz=UTC)


def _audience_matches(aud_claim: object, expected: str) -> bool:
    """Check whether the JWT audience claim matches the expected audience."""
    if isinstance(aud_claim, str):
        return aud_claim == expected
    if isinstance(aud_claim, list):
        return expected in aud_claim
    return False


def _parse_optional_auth_version(payload: dict[str, object]) -> int | None:
    """Parse an optional positive integer auth_version claim."""
    raw_ver = payload.get("auth_version")
    if raw_ver is None:
        return None
    if type(raw_ver) is not int or raw_ver < 1:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    return raw_ver


def verify_hs256_jwt(
    token: str,
    *,
    signing_key: str,
    issuer: str,
    audience: str,
    at: datetime,
) -> JwtClaims:
    """Verify an HS256 JWT signature, issuer, audience, and time window.

    Args:
        token: Raw bearer JWT string.
        signing_key: Shared HMAC signing secret.
        issuer: Expected ``iss`` claim.
        audience: Expected ``aud`` claim.
        at: Explicit UTC reference time for expiry and not-before checks.

    Returns:
        Validated ``JwtClaims`` extracted from the token payload.

    Raises:
        AuthenticationError: If the token is malformed, expired, or fails verification.
    """
    require_utc(at)
    if not isinstance(token, str) or token.count(".") != 2:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    header_b64, payload_b64, sig_b64 = token.split(".")
    header = _parse_json_object(_b64url_decode(header_b64))
    if header.get("alg") != "HS256":
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(signing_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(expected_sig, _b64url_decode(sig_b64)):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    payload = _parse_json_object(_b64url_decode(payload_b64))
    if payload.get("iss") != issuer or not _audience_matches(payload.get("aud"), audience):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    exp = _parse_timestamp(payload.get("exp"))
    if at >= exp:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.expired")
    if "nbf" in payload and at < _parse_timestamp(payload["nbf"]):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    raw_session = payload.get("session_id")
    return JwtClaims(
        sub=_parse_uuid_claim(payload.get("sub")),
        iss=issuer,
        aud=audience,
        exp=exp,
        session_id=None if raw_session is None else _parse_uuid_claim(raw_session),
        auth_version=_parse_optional_auth_version(payload),
    )
