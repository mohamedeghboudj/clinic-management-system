"""Supabase Auth identity provider and clinic-scoped principal resolver."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

import jwt as pyjwt
import psycopg

from clinic_management.application.contracts.access import AuthenticatedSession
from clinic_management.application.ports.identity_provider import IdentityProvider
from clinic_management.config.server import ServerSettings
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared._invariants import require_utc
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    DependencyUnavailableError,
    PermissionDeniedError,
)
from clinic_management.infrastructure.identity.jwt import (
    JwksClient,
    JwtClaims,
    verify_es256_jwks_jwt,
    verify_hs256_jwt,
)
from clinic_management.infrastructure.persistence.postgres import Database


@dataclass(frozen=True, kw_only=True)
class AuthTokenResponse:
    """Minimal token payload returned by Supabase Auth password grant."""

    access_token: str
    refresh_token: str
    expires_at: datetime


class SupabaseAuthClientProtocol(Protocol):
    """Transport boundary for Supabase Auth sign-in requests."""

    def sign_in_with_password(
        self, email: str, password: str, *, at: datetime
    ) -> AuthTokenResponse:
        """Exchange staff credentials for a Supabase Auth session."""
        ...


class UrllibSupabaseAuthClient:
    """HTTPS client calling Supabase Auth token endpoint with the public publishable key."""

    def __init__(self, *, supabase_url: str, publishable_key: str, timeout: float = 10.0) -> None:
        """Configure the Supabase Auth project URL and public publishable key."""
        self.supabase_url = supabase_url.rstrip("/")
        self.publishable_key = publishable_key
        self.timeout = timeout

    def sign_in_with_password(
        self, email: str, password: str, *, at: datetime
    ) -> AuthTokenResponse:
        """Authenticate against Supabase Auth without storing or logging passwords."""
        require_utc(at)
        body = json.dumps({"email": email, "password": password}).encode("utf-8")
        req = Request(  # noqa: S310 -- scheme validated at startup (https)
            f"{self.supabase_url}/auth/v1/token?grant_type=password",
            data=body,
            headers={
                "apikey": self.publishable_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 -- https endpoint
                data = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code in {400, 401, 403}:
                raise AuthenticationError(
                    code="UNAUTHENTICATED", message_key="auth.credentials.invalid"
                ) from exc
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
            ) from exc
        except URLError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
            ) from exc

        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_in = data.get("expires_in", 3600)
        if not isinstance(access_token, str) or not isinstance(refresh_token, str):
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.provider.invalid")
        expires_at = datetime.fromtimestamp(at.timestamp() + int(expires_in), tz=UTC)
        return AuthTokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )


class SupabaseIdentityProvider(IdentityProvider):
    """Verify Supabase JWTs and resolve clinic-scoped Principals from PostgreSQL."""

    def __init__(
        self,
        *,
        db: Database,
        settings: ServerSettings,
        default_clinic_id: UUID | None = None,
        auth_client: SupabaseAuthClientProtocol | None = None,
        jwks_client: JwksClient | None = None,
        algorithms: tuple[str, ...] = ("ES256", "HS256"),
    ) -> None:
        """Initialize the provider with the runtime database and token settings."""
        self.db = db
        self.settings = settings
        self.default_clinic_id = default_clinic_id
        self.auth_client = auth_client
        self.algorithms = algorithms
        self.jwks_client = jwks_client or JwksClient(
            jwks_url=f"{settings.token_issuer.rstrip('/')}/.well-known/jwks.json"
        )

    def authenticate(
        self,
        username: str,
        password: str,
        *,
        at: datetime,
    ) -> AuthenticatedSession:
        """Authenticate a staff user via Supabase Auth and resolve their clinic Principal."""
        require_utc(at)
        if self.auth_client is None or self.default_clinic_id is None:
            raise AuthenticationError(
                code="UNAUTHENTICATED", message_key="auth.client.unconfigured"
            )
        tokens = self.auth_client.sign_in_with_password(username, password, at=at)
        principal = self.resolve_principal(
            tokens.access_token,
            clinic_id=self.default_clinic_id,
            at=at,
        )
        return AuthenticatedSession(
            principal=principal,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_at=tokens.expires_at,
        )

    def _verify_token(self, access_token: str, *, at: datetime) -> JwtClaims:
        """Verify the token using an explicitly allowed algorithm."""
        try:
            header = pyjwt.get_unverified_header(access_token)
        except pyjwt.InvalidTokenError as exc:
            raise AuthenticationError(
                code="UNAUTHENTICATED", message_key="auth.token.invalid"
            ) from exc
        alg = header.get("alg")
        if alg == "ES256" and "ES256" in self.algorithms:
            return verify_es256_jwks_jwt(
                access_token,
                jwks_client=self.jwks_client,
                issuer=self.settings.token_issuer,
                audience=self.settings.token_audience,
                at=at,
            )
        if alg == "HS256" and "HS256" in self.algorithms:
            return verify_hs256_jwt(
                access_token,
                signing_key=self.settings.signing_key,
                issuer=self.settings.token_issuer,
                audience=self.settings.token_audience,
                at=at,
            )
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.token.invalid")

    @staticmethod
    def _ensure_session_active(
        conn: psycopg.Connection[Any],
        claims: JwtClaims,
        account: dict[str, Any],
    ) -> None:
        """Reject revoked sessions, stale auth_version claims, and account-wide resets."""
        if claims.auth_version is not None and claims.auth_version != int(account["auth_version"]):
            raise AuthenticationError(
                code="UNAUTHENTICATED", message_key="auth.session.invalidated"
            )
        invalidation = conn.execute(
            "SELECT invalidated_before FROM clinic_app.account_invalidation WHERE account_id = %s",
            (claims.sub,),
        ).fetchone()
        if invalidation is not None:
            invalidated_before = invalidation["invalidated_before"]
            if (
                not isinstance(invalidated_before, datetime)
                or claims.iat is None
                or claims.iat <= invalidated_before
            ):
                raise AuthenticationError(
                    code="UNAUTHENTICATED", message_key="auth.session.invalidated"
                )

    def resolve_principal(
        self,
        access_token: str,
        *,
        clinic_id: UUID,
        at: datetime,
    ) -> Principal:
        """Verify the token, account, active clinic membership, and roles."""
        require_utc(at)
        claims = self._verify_token(access_token, at=at)

        try:
            with self.db.session(clinic_id) as conn:
                if claims.session_id is not None:
                    revoked = conn.execute(
                        "SELECT 1 FROM clinic_app.revoked_session WHERE session_id = %s",
                        (claims.session_id,),
                    ).fetchone()
                    if revoked:
                        raise AuthenticationError(
                            code="UNAUTHENTICATED", message_key="auth.session.revoked"
                        )
                account = conn.execute(
                    "SELECT id, enabled, auth_version FROM clinic_app.account WHERE id = %s",
                    (claims.sub,),
                ).fetchone()
                if not account:
                    # Clinic-scoped RLS also hides the account when membership is absent.
                    raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
                if not account["enabled"]:
                    raise AuthenticationError(
                        code="UNAUTHENTICATED", message_key="auth.account.disabled"
                    )
                self._ensure_session_active(conn, claims, account)

                membership = conn.execute(
                    "SELECT id, staff_id, patient_id, active FROM clinic_app.membership "
                    "WHERE clinic_id = %s AND account_id = %s",
                    (clinic_id, claims.sub),
                ).fetchone()
                if not membership or not membership["active"]:
                    raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")

                role_rows = conn.execute(
                    "SELECT role FROM clinic_app.membership_role "
                    "WHERE clinic_id = %s AND membership_id = %s",
                    (clinic_id, membership["id"]),
                ).fetchall()
        except psycopg.OperationalError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="db.unavailable"
            ) from exc

        roles = frozenset(Role(str(row["role"])) for row in role_rows)
        return Principal(
            account_id=account["id"],
            clinic_id=clinic_id,
            membership_id=membership["id"],
            staff_id=membership["staff_id"],
            patient_id=membership["patient_id"],
            roles=roles,
            auth_version=int(account["auth_version"]),
        )

    def revoke(self, session_id: UUID, *, at: datetime) -> None:
        """Persist session revocation durably so all API processes reject the session."""
        require_utc(at)
        try:
            with self.db.session() as conn:
                conn.execute(
                    "INSERT INTO clinic_app.revoked_session (session_id, revoked_at) "
                    "VALUES (%s, %s)",
                    (session_id, at),
                )
                conn.commit()
        except psycopg.errors.UniqueViolation as exc:
            raise AuthenticationError(
                code="UNAUTHENTICATED", message_key="session.already_revoked"
            ) from exc
        except psycopg.OperationalError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="db.unavailable"
            ) from exc

    def revoke_account(self, account_id: UUID, *, at: datetime) -> None:
        """Invalidate all tokens for an account issued at or before ``at``."""
        require_utc(at)
        try:
            with self.db.session() as conn:
                conn.execute(
                    "INSERT INTO clinic_app.account_invalidation (account_id, invalidated_before) "
                    "VALUES (%s, %s) "
                    "ON CONFLICT (account_id) DO UPDATE "
                    "SET invalidated_before = GREATEST("
                    "clinic_app.account_invalidation.invalidated_before, "
                    "EXCLUDED.invalidated_before)",
                    (account_id, at),
                )
                conn.commit()
        except psycopg.OperationalError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="db.unavailable"
            ) from exc
