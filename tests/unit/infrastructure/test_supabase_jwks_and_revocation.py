"""Unit tests for Supabase ES256/JWKS verification and cross-instance revocation."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConfigurationError,
    DependencyUnavailableError,
)
from clinic_management.infrastructure.identity.jwt import JwksClient, verify_es256_jwks_jwt
from clinic_management.infrastructure.identity.supabase import SupabaseIdentityProvider
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    DOCTOR_ACCOUNT_ID,
    DOCTOR_MEMBERSHIP_ID,
    DOCTOR_STAFF_ID,
    FIXED_NOW,
    TEST_AUDIENCE,
    TEST_ISSUER,
    mint_hs256_jwt,
)
from tests.unit.infrastructure.test_supabase_identity import _mock_db, _settings


def test_es256_jwks_verification_rotation_and_fail_closed() -> None:
    """Verify ES256 tokens via JWKS, handle key rotation, and fail closed on JWKS errors."""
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

    with pytest.raises(ConfigurationError):
        JwksClient(jwks_url="http://insecure.test/jwks.json")
    with pytest.raises(ConfigurationError):
        JwksClient(jwks_url=f"{TEST_ISSUER}/.well-known/jwks.json", cache_ttl_seconds=0)
    with pytest.raises(AuthenticationError):
        verify_es256_jwks_jwt(
            "bad-token",
            jwks_client=jwks_client,
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            at=FIXED_NOW,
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


def test_cross_instance_durable_revocation_and_account_invalidation() -> None:
    """Verify revocation on instance A is enforced by a brand-new instance B."""
    shared_revoked: set[UUID] = set()
    db_a = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": True,
        },
        roles=[{"role": "DOCTOR"}],
        revoked_sessions=shared_revoked,
    )
    db_b = _mock_db(
        account={"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 1},
        membership={
            "id": DOCTOR_MEMBERSHIP_ID,
            "staff_id": DOCTOR_STAFF_ID,
            "patient_id": None,
            "active": True,
        },
        roles=[{"role": "DOCTOR"}],
        revoked_sessions=shared_revoked,
    )
    sid1, sid2 = uuid4(), uuid4()
    tok1 = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID, session_id=sid1)
    tok2 = mint_hs256_jwt(sub=DOCTOR_ACCOUNT_ID, session_id=sid2)

    provider_a = SupabaseIdentityProvider(db=db_a, settings=_settings())
    provider_a.revoke(sid1, at=FIXED_NOW)

    provider_b = SupabaseIdentityProvider(db=db_b, settings=_settings())
    with pytest.raises(AuthenticationError):
        provider_b.resolve_principal(tok1, clinic_id=CLINIC_A_ID, at=FIXED_NOW)
    assert provider_b.resolve_principal(tok2, clinic_id=CLINIC_A_ID, at=FIXED_NOW).account_id == (
        DOCTOR_ACCOUNT_ID
    )


def test_account_wide_invalidation_without_auth_version_claim() -> None:
    """Reject pre-reset hosted tokens without auth_version and accept newly issued tokens."""
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(pyjwt.algorithms.ECAlgorithm.to_jwk(priv.public_key()))
    jwk["kid"] = "key-1"
    jwks_client = JwksClient(
        jwks_url=f"{TEST_ISSUER}/.well-known/jwks.json",
        fetcher=lambda _url: {"keys": [jwk]},
    )
    shared_invalidations: dict[UUID, datetime] = {}
    account_row: dict[str, object] = {"id": DOCTOR_ACCOUNT_ID, "enabled": True, "auth_version": 2}
    membership_row: dict[str, object] = {
        "id": DOCTOR_MEMBERSHIP_ID,
        "staff_id": DOCTOR_STAFF_ID,
        "patient_id": None,
        "active": True,
    }
    db_a = _mock_db(
        account=account_row,
        membership=membership_row,
        roles=[{"role": "DOCTOR"}],
        account_invalidations=shared_invalidations,
    )
    db_b = _mock_db(
        account=account_row,
        membership=membership_row,
        roles=[{"role": "DOCTOR"}],
        account_invalidations=shared_invalidations,
    )

    old_claims = {
        "sub": str(DOCTOR_ACCOUNT_ID),
        "iss": TEST_ISSUER,
        "aud": TEST_AUDIENCE,
        "iat": int(FIXED_NOW.timestamp()),
        "exp": int((FIXED_NOW + timedelta(hours=1)).timestamp()),
    }
    old_token = pyjwt.encode(old_claims, priv, algorithm="ES256", headers={"kid": "key-1"})
    provider_a = SupabaseIdentityProvider(db=db_a, settings=_settings(), jwks_client=jwks_client)
    pre_reset = provider_a.resolve_principal(old_token, clinic_id=CLINIC_A_ID, at=FIXED_NOW)
    assert pre_reset.account_id == DOCTOR_ACCOUNT_ID

    reset_at = FIXED_NOW + timedelta(minutes=5)
    provider_a.revoke_account(DOCTOR_ACCOUNT_ID, at=reset_at)

    provider_b = SupabaseIdentityProvider(db=db_b, settings=_settings(), jwks_client=jwks_client)
    with pytest.raises(AuthenticationError):
        provider_b.resolve_principal(old_token, clinic_id=CLINIC_A_ID, at=reset_at)

    # Tokens minted in the reset second, or without an issuance time, cannot prove freshness.
    for issued_at in (None, int(reset_at.timestamp())):
        claims = dict(old_claims)
        if issued_at is None:
            del claims["iat"]
        else:
            claims["iat"] = issued_at
        token = pyjwt.encode(claims, priv, algorithm="ES256", headers={"kid": "key-1"})
        with pytest.raises(AuthenticationError) as denied:
            provider_b.resolve_principal(token, clinic_id=CLINIC_A_ID, at=reset_at)
        assert denied.value.message_key == "auth.session.invalidated"

    fresh_claims = {
        **old_claims,
        "iat": int((reset_at + timedelta(seconds=1)).timestamp()),
        "exp": int((reset_at + timedelta(hours=1)).timestamp()),
    }
    fresh_token = pyjwt.encode(fresh_claims, priv, algorithm="ES256", headers={"kid": "key-1"})
    assert (
        provider_b.resolve_principal(
            fresh_token, clinic_id=CLINIC_A_ID, at=reset_at + timedelta(seconds=1)
        ).account_id
        == DOCTOR_ACCOUNT_ID
    )

    stale_version_token = mint_hs256_jwt(
        sub=DOCTOR_ACCOUNT_ID,
        issued_at=reset_at + timedelta(seconds=2),
        expires_at=reset_at + timedelta(hours=1),
        auth_version=1,
    )
    with pytest.raises(AuthenticationError):
        provider_b.resolve_principal(
            stale_version_token, clinic_id=CLINIC_A_ID, at=reset_at + timedelta(seconds=2)
        )
