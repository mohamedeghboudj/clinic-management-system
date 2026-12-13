"""JWT verification utilities for hosted Supabase Auth (ES256/JWKS and HS256)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

import jwt
from jwt import PyJWK

from clinic_management.domain.shared._invariants import require_utc
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConfigurationError,
    DependencyUnavailableError,
)


@dataclass(frozen=True, kw_only=True)
class JwtClaims:
    """Verified claims extracted from a Supabase Auth access token."""

    sub: UUID
    iss: str
    aud: str
    exp: datetime
    iat: datetime | None = None
    session_id: UUID | None = None
    auth_version: int | None = None


def _default_jwks_fetch(jwks_url: str, timeout: float = 5.0) -> dict[str, object]:
    """Fetch a JWKS JSON document over HTTPS."""
    req = Request(jwks_url, headers={"Accept": "application/json"}, method="GET")  # noqa: S310
    try:
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- HTTPS validated at init
            data: object = json.loads(resp.read().decode("utf-8"))
    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as exc:
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="auth.jwks.unavailable"
        ) from exc
    if not isinstance(data, dict):
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="auth.jwks.unavailable"
        )
    return data


class JwksClient:
    """Bounded-cache JWKS client supporting key rotation and fail-closed refresh."""

    def __init__(
        self,
        *,
        jwks_url: str,
        cache_ttl_seconds: int = 300,
        max_cached_keys: int = 32,
        fetcher: Callable[[str], dict[str, object]] | None = None,
    ) -> None:
        """Validate the HTTPS JWKS URL and initialize bounded key caching."""
        parts = urlsplit(jwks_url)
        if parts.scheme != "https" or not parts.hostname:
            raise ConfigurationError(code="INVALID_CONFIGURATION", message_key="config.invalid")
        if cache_ttl_seconds < 1 or max_cached_keys < 1:
            raise ConfigurationError(code="INVALID_CONFIGURATION", message_key="config.invalid")
        self.jwks_url = jwks_url
        self.cache_ttl = timedelta(seconds=cache_ttl_seconds)
        self.max_cached_keys = max_cached_keys
        self.fetcher = fetcher or _default_jwks_fetch
        self._keys: dict[str, PyJWK] = {}
        self._expires_at: datetime | None = None

    def _refresh(self, *, at: datetime) -> None:
        """Fetch and parse JWKS keys, replacing the bounded cache."""
        payload = self.fetcher(self.jwks_url)
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list):
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="auth.jwks.unavailable"
            )
        parsed: dict[str, PyJWK] = {}
        for item in raw_keys[: self.max_cached_keys]:
            if isinstance(item, dict) and isinstance(item.get("kid"), str):
                parsed[str(item["kid"])] = PyJWK.from_dict(item)
        self._keys = parsed
        self._expires_at = at + self.cache_ttl

    def get_signing_key(self, kid: str, *, at: datetime) -> PyJWK:
        """Return the PyJWK for ``kid``, refreshing on cache expiry or key rotation."""
        require_utc(at)
        if not kid.strip():
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
        if self._expires_at is None or at >= self._expires_at or kid not in self._keys:
            self._refresh(at=at)
        key = self._keys.get(kid)
        if key is None:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
        return key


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


def _validate_claims(
    payload: dict[str, object], *, issuer: str, audience: str, at: datetime
) -> JwtClaims:
    """Validate standard and custom claims against explicit reference time."""
    if payload.get("iss") != issuer or not _audience_matches(payload.get("aud"), audience):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    exp = _parse_timestamp(payload.get("exp"))
    if at >= exp:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.expired")
    if "nbf" in payload and at < _parse_timestamp(payload["nbf"]):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    raw_iat = payload.get("iat")
    iat = None if raw_iat is None else _parse_timestamp(raw_iat)
    raw_session = payload.get("session_id")
    return JwtClaims(
        sub=_parse_uuid_claim(payload.get("sub")),
        iss=issuer,
        aud=audience,
        exp=exp,
        iat=iat,
        session_id=None if raw_session is None else _parse_uuid_claim(raw_session),
        auth_version=_parse_optional_auth_version(payload),
    )


def verify_es256_jwks_jwt(
    token: str,
    *,
    jwks_client: JwksClient,
    issuer: str,
    audience: str,
    at: datetime,
) -> JwtClaims:
    """Verify an ES256 JWT against the trusted issuer's JWKS endpoint."""
    require_utc(at)
    if not isinstance(token, str) or token.count(".") != 2:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid") from exc
    if header.get("alg") != "ES256" or not isinstance(header.get("kid"), str):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    signing_key = jwks_client.get_signing_key(str(header["kid"]), at=at)
    try:
        payload: dict[str, object] = jwt.decode(
            token,
            signing_key.key,
            algorithms=["ES256"],
            audience=audience,
            issuer=issuer,
            options={
                "require": ["exp", "sub", "iss", "aud"],
                "verify_exp": False,
                "verify_nbf": False,
            },
        )
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid") from exc
    return _validate_claims(payload, issuer=issuer, audience=audience, at=at)


def verify_hs256_jwt(
    token: str,
    *,
    signing_key: str,
    issuer: str,
    audience: str,
    at: datetime,
) -> JwtClaims:
    """Verify an HS256 JWT signature, issuer, audience, and time window."""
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
    return _validate_claims(payload, issuer=issuer, audience=audience, at=at)
