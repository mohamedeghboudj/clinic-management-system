"""Unit tests for Supabase JWT verification and principal resolution."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from clinic_management.config.server import ServerSettings
from clinic_management.domain.access.enums import Role
from clinic_management.domain.shared.errors import AuthenticationError
from clinic_management.infrastructure.identity.jwt import verify_hs256_jwt
from clinic_management.infrastructure.identity.supabase import (
    AuthTokenResponse,
    SupabaseIdentityProvider,
)
from clinic_management.infrastructure.persistence.postgres import Database
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    CLINIC_B_ID,
    DOCTOR_ACCOUNT_ID,
    DOCTOR_MEMBERSHIP_ID,
    DOCTOR_STAFF_ID,
    FIXED_NOW,
    TEST_AUDIENCE,
    TEST_ISSUER,
    TEST_SIGNING_KEY,
    mint_hs256_jwt,
)


def _settings() -> ServerSettings:
    """Create valid synthetic ServerSettings for identity tests."""
    return ServerSettings(
        database_url="postgresql://user:pass@db.example.com:5432/postgres?sslmode=verify-full",
        environment="test",
        log_level="INFO",
        connect_timeout_seconds=5.0,
        token_issuer=TEST_ISSUER,
        token_audience=TEST_AUDIENCE,
        signing_key=TEST_SIGNING_KEY,
    )


def _mock_db(
    *,
    account: dict[str, object] | None,
    membership: dict[str, object] | None,
    roles: list[dict[str, object]],
) -> Database:
    """Build a Database wrapper backed by a mocked psycopg connection."""
    conn = MagicMock()
    cursor_account = MagicMock()
    cursor_account.fetchone.return_value = account
    cursor_membership = MagicMock()
    cursor_membership.fetchone.return_value = membership
    cursor_roles = MagicMock()
    cursor_roles.fetchall.return_value = roles

    def execute(sql: str, params: tuple[object, ...] | None = None) -> MagicMock:
        """Route SQL queries to deterministic synthetic rows."""
        if "FROM clinic_app.account" in sql:
            return cursor_account
        if "FROM clinic_app.membership_role" in sql:
            return cursor_roles
        if "FROM clinic_app.membership" in sql:
            return cursor_membership
        return MagicMock()

    conn.execute.side_effect = execute
    return Database(lambda: conn)


def test_verify_hs256_jwt_accepts_valid_and_rejects_bad_tokens() -> None:
    """Verify valid tokens and reject expired, wrong-issuer, wrong-audience, and tampered JWTs."""
    session_id = uuid4()
    token = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID, session_id=session_id, auth_version=2)
    claims = verify_hs256_jwt(
        token,
        signing_key=TEST_SIGNING_KEY,
        issuer=TEST_ISSUER,
        audience=TEST_AUDIENCE,
        at=FIXED_NOW,
    )
    assert claims.sub == DOCTOR_ACCOUNT_ID
    assert claims.session_id == session_id
    assert claims.auth_version == 2

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            "not-a-jwt",
            signing_key=TEST_SIGNING_KEY,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            token,
            signing_key="wrong-key",
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            token,
            signing_key=TEST_SIGNING_KEY,
            issuer="https://other.example.com/auth/v1",
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            token,
            signing_key=TEST_SIGNING_KEY,
            issuer=TEST_ISSUER,
            audience="anon",
            at=FIXED_NOW,
        )

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            token,
            signing_key=TEST_SIGNING_KEY,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW + timedelta(hours=2),
        )


def test_resolve_principal_succeeds_for_active_account_and_membership() -> None:
    """Construct a verified Principal from DB account, membership, and roles."""
    db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": True,
        },
        roles=[{"role": "DOCTOR"}],
    )
    provider = SupabaseIdentityProvider(db=db, settings=_settings())
    token = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID)
    principal = provider.resolve_principal(token, clinic_id=CLINIC_A_ID, at=FIXED_NOW)

    assert principal.account_id == DOCTOR_ACCOUNT_ID
    assert principal.clinic_id == CLINIC_A_ID
    assert principal.membership_id == DOCTOR_MEMBERSHIP_ID
    assert principal.staff_id == DOCTOR_STAFF_ID
    assert principal.roles == frozenset({Role.DOCTOR})


def test_resolve_principal_rejects_disabled_missing_cross_clinic_and_revoked() -> None:
    """Reject disabled accounts, inactive memberships, auth_version mismatch, and revokes."""
    token = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID, session_id=UUID(int=99), auth_version=1)

    disabled_db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": False, "auth_version": 1},
        membership=None,
        roles=[],
    )
    with pytest.raises(AuthenticationError):
        SupabaseIdentityProvider(db=disabled_db, settings=_settings()).resolve_principal(
            token, clinic_id=CLINIC_A_ID, at=FIXED_NOW
        )

    stale_ver_db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 2},
        membership=None,
        roles=[],
    )
    with pytest.raises(AuthenticationError):
        SupabaseIdentityProvider(db=stale_ver_db, settings=_settings()).resolve_principal(
            token, clinic_id=CLINIC_A_ID, at=FIXED_NOW
        )

    no_membership_db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership=None,
        roles=[],
    )
    with pytest.raises(AuthenticationError):
        SupabaseIdentityProvider(db=no_membership_db, settings=_settings()).resolve_principal(
            token, clinic_id=CLINIC_B_ID, at=FIXED_NOW
        )

    inactive_membership_db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": False,
        },
        roles=[],
    )
    with pytest.raises(AuthenticationError):
        SupabaseIdentityProvider(db=inactive_membership_db, settings=_settings()).resolve_principal(
            token, clinic_id=CLINIC_A_ID, at=FIXED_NOW
        )

    valid_db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": True,
        },
        roles=[{"role": "DOCTOR"}],
    )
    provider = SupabaseIdentityProvider(db=valid_db, settings=_settings())
    provider.revoke(UUID(int=99), at=FIXED_NOW)
    with pytest.raises(AuthenticationError):
        provider.revoke(UUID(int=99), at=FIXED_NOW)
    with pytest.raises(AuthenticationError):
        provider.resolve_principal(token, clinic_id=CLINIC_A_ID, at=FIXED_NOW)


def test_authenticate_exchanges_credentials_and_resolves_principal() -> None:
    """Authenticate through the injected auth client and return an AuthenticatedSession."""
    db = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": True,
        },
        roles=[{"role": "DOCTOR"}],
    )
    token = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID)
    auth_client = MagicMock()
    auth_client.sign_in_with_password.return_value = AuthTokenResponse(
        access_token=token,
        refresh_token="refresh-tok",
        expires_at=FIXED_NOW + timedelta(hours=1),
    )
    provider = SupabaseIdentityProvider(
        db=db,
        settings=_settings(),
        default_clinic_id=CLINIC_A_ID,
        auth_client=auth_client,
    )
    session = provider.authenticate("doctor@synthetic.test", "secret", at=FIXED_NOW)
    assert session.principal.account_id == DOCTOR_ACCOUNT_ID
    assert session.access_token == token
