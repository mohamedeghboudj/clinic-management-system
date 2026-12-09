"""Unit tests for Supabase JWT verification and principal resolution."""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import psycopg
import pytest

from clinic_management.config.server import ServerSettings
from clinic_management.domain.access.enums import Role
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    DependencyUnavailableError,
)
from clinic_management.infrastructure.identity.jwt import verify_hs256_jwt
from clinic_management.infrastructure.identity.supabase import (
    AuthTokenResponse,
    SupabaseIdentityProvider,
    UrllibSupabaseAuthClient,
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
    db_user, db_cred = "role_fixture", "placeholder"
    return ServerSettings(
        database_url=f"postgresql://{db_user}:{db_cred}@db.example.com:5432/postgres?sslmode=verify-full",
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

    for bad_token in ("", "a.b.c", "!!!.bbb.ccc"):
        with pytest.raises(AuthenticationError):
            verify_hs256_jwt(
                bad_token,
                signing_key=TEST_SIGNING_KEY,
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
                at=FIXED_NOW,
            )


def test_verify_hs256_jwt_handles_list_audience_and_invalid_claims() -> None:
    """Support list audiences and reject invalid nbf, sub, alg, and auth_version claims."""
    import base64
    import hashlib
    import hmac
    import json

    def raw_jwt(hdr: dict[str, object], body: dict[str, object]) -> str:
        """Encode a raw HS256 JWT with arbitrary claims."""
        h = base64.urlsafe_b64encode(json.dumps(hdr).encode()).rstrip(b"=").decode()
        p = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
        sig = hmac.new(TEST_SIGNING_KEY.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        s = base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
        return f"{h}.{p}.{s}"

    base_claims: dict[str, object] = {
        "sub": str(DOCTOR_ACCOUNT_ID),
        "iss": TEST_ISSUER,
        "aud": [TEST_AUDIENCE, "other"],
        "exp": int((FIXED_NOW + timedelta(hours=1)).timestamp()),
    }
    claims = verify_hs256_jwt(
        raw_jwt({"alg": "HS256"}, base_claims),
        signing_key=TEST_SIGNING_KEY,
        issuer=TEST_ISSUER,
        audience=TEST_AUDIENCE,
        at=FIXED_NOW,
    )
    assert claims.aud == TEST_AUDIENCE

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            raw_jwt({"alg": "RS256"}, base_claims),
            signing_key=TEST_SIGNING_KEY,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    with pytest.raises(AuthenticationError):
        verify_hs256_jwt(
            raw_jwt(
                {"alg": "HS256"},
                {**base_claims, "nbf": int((FIXED_NOW + timedelta(minutes=5)).timestamp())},
            ),
            signing_key=TEST_SIGNING_KEY,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    for bad_claims in (
        {**base_claims, "aud": 123},
        {**base_claims, "sub": "not-a-uuid"},
        {**base_claims, "auth_version": 0},
        {**base_claims, "exp": True},
    ):
        with pytest.raises(AuthenticationError):
            verify_hs256_jwt(
                raw_jwt({"alg": "HS256"}, bad_claims),
                signing_key=TEST_SIGNING_KEY,
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
                at=FIXED_NOW,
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
    session = provider.authenticate("doctor@synthetic.test", "opaque-pw", at=FIXED_NOW)
    assert session.principal.account_id == DOCTOR_ACCOUNT_ID
    assert session.access_token == token

    unconfigured = SupabaseIdentityProvider(db=db, settings=_settings())
    with pytest.raises(AuthenticationError):
        unconfigured.authenticate("doctor@synthetic.test", "opaque-pw", at=FIXED_NOW)

    err_conn = MagicMock()
    err_conn.execute.side_effect = psycopg.OperationalError("down")
    err_provider = SupabaseIdentityProvider(db=Database(lambda: err_conn), settings=_settings())
    with pytest.raises(DependencyUnavailableError):
        err_provider.resolve_principal(token, clinic_id=CLINIC_A_ID, at=FIXED_NOW)

    urllib_client = UrllibSupabaseAuthClient(
        supabase_url="https://omkjoxfboatmkudybpvm.supabase.co",
        publishable_key="sb_publishable_test",
    )
    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = BytesIO(
        b'{"access_token":"tok","refresh_token":"ref","expires_in":3600}'
    )
    with patch(
        "clinic_management.infrastructure.identity.supabase.urlopen", return_value=fake_resp
    ):
        res = urllib_client.sign_in_with_password("a@b.test", "opaque", at=FIXED_NOW)
        assert res.access_token == "tok"


def test_es256_jwks_verification_rotation_and_fail_closed() -> None:
    """Verify ES256 tokens via JWKS, handle key rotation, and fail closed on JWKS errors."""
    import json

    import jwt as pyjwt
    from cryptography.hazmat.primitives.asymmetric import ec

    from clinic_management.infrastructure.identity.jwt import JwksClient, verify_es256_jwks_jwt

    priv1 = ec.generate_private_key(ec.SECP256R1())
    priv2 = ec.generate_private_key(ec.SECP256R1())
    jwk1 = json.loads(pyjwt.algorithms.ECAlgorithm.to_jwk(priv1.public_key()))
    jwk1["kid"] = "key-1"
    jwk2 = json.loads(pyjwt.algorithms.ECAlgorithm.to_jwk(priv2.public_key()))
    jwk2["kid"] = "key-2"

    jwks_state: dict[str, object] = {"keys": [jwk1]}
    jwks_client = JwksClient(
        jwks_url=f"{TEST_ISSUER}/.well-known/jwks.json",
        fetcher=lambda _url: jwks_state,
    )

    claims = {
        "sub": str(DOCTOR_ACCOUNT_ID),
        "iss": TEST_ISSUER,
        "aud": TEST_AUDIENCE,
        "iat": int(FIXED_NOW.timestamp()),
        "exp": int((FIXED_NOW + timedelta(hours=1)).timestamp()),
    }
    tok1 = pyjwt.encode(claims, priv1, algorithm="ES256", headers={"kid": "key-1"})
    verified = verify_es256_jwks_jwt(
        tok1, jwks_client=jwks_client, issuer=TEST_ISSUER, audience=TEST_AUDIENCE, at=FIXED_NOW
    )
    assert verified.sub == DOCTOR_ACCOUNT_ID

    jwks_state["keys"] = [jwk1, jwk2]
    tok2 = pyjwt.encode(claims, priv2, algorithm="ES256", headers={"kid": "key-2"})
    assert (
        verify_es256_jwks_jwt(
            tok2, jwks_client=jwks_client, issuer=TEST_ISSUER, audience=TEST_AUDIENCE, at=FIXED_NOW
        ).sub
        == DOCTOR_ACCOUNT_ID
    )

    tok_unknown = pyjwt.encode(claims, priv2, algorithm="ES256", headers={"kid": "key-999"})
    with pytest.raises(AuthenticationError):
        verify_es256_jwks_jwt(
            tok_unknown,
            jwks_client=jwks_client,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    tok_bad_sig = pyjwt.encode(claims, priv1, algorithm="ES256", headers={"kid": "key-2"})
    with pytest.raises(AuthenticationError):
        verify_es256_jwks_jwt(
            tok_bad_sig,
            jwks_client=jwks_client,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
        )

    def _fail_fetch(_url: str) -> dict[str, object]:
        """Simulate JWKS endpoint outage."""
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE", message_key="auth.jwks.unavailable"
        )

    failing_jwks = JwksClient(
        jwks_url=f"{TEST_ISSUER}/.well-known/jwks.json",
        fetcher=_fail_fetch,
    )
    with pytest.raises(DependencyUnavailableError):
        verify_es256_jwks_jwt(
            tok1, jwks_client=failing_jwks, issuer=TEST_ISSUER, audience=TEST_AUDIENCE, at=FIXED_NOW
        )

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
    provider = SupabaseIdentityProvider(db=db, settings=_settings(), jwks_client=jwks_client)
    principal = provider.resolve_principal(tok1, clinic_id=CLINIC_A_ID, at=FIXED_NOW)
    assert principal.account_id == DOCTOR_ACCOUNT_ID
