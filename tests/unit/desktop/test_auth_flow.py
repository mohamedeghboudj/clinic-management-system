"""Unit tests for desktop staff authentication, recovery, and sign-out."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.auth import DesktopAuthTokens, SupabaseAuthClient
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.presenters.auth import AuthPresenter, AuthState, principal_from_json
from clinic_management.domain.access.enums import Role
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConfigurationError,
    DependencyUnavailableError,
)
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    SECRETARY_ACCOUNT_ID,
    SECRETARY_MEMBERSHIP_ID,
    SECRETARY_STAFF_ID,
)


def _me_payload() -> dict[str, object]:
    """Return a synthetic /api/v1/me JSON payload."""
    return {
        "account_id": str(SECRETARY_ACCOUNT_ID),
        "clinic_id": str(CLINIC_A_ID),
        "membership_id": str(SECRETARY_MEMBERSHIP_ID),
        "staff_id": str(SECRETARY_STAFF_ID),
        "patient_id": None,
        "roles": ["SECRETARY"],
        "auth_version": 1,
    }


async def _exercise_auth_presenter() -> None:
    """Verify sign-in, failed sign-in, session recovery, and sign-out."""
    auth_client = MagicMock()
    auth_client.sign_in = AsyncMock(
        return_value=DesktopAuthTokens(
            access_token="access-1", refresh_token="refresh-1", expires_in=3600
        )
    )
    auth_client.refresh = AsyncMock(
        return_value=DesktopAuthTokens(
            access_token="access-2", refresh_token="refresh-2", expires_in=3600
        )
    )
    auth_client.sign_out = AsyncMock()

    settings = DesktopSettings(
        api_base_url="https://api.example.com/api/v1",
        request_timeout_seconds=5.0,
        locale="en",
    )
    visit_client = MagicMock(spec=VisitClient)
    visit_client.settings = settings
    visit_client.request = AsyncMock(return_value=_me_payload())

    states: list[AuthState] = []
    presenter = AuthPresenter(
        auth_client=auth_client,
        visit_client=visit_client,
        on_state=states.append,
    )
    with pytest.raises(AuthenticationError):
        presenter.current_token()

    no_tok_recovery = await presenter.recover_session()
    assert not no_tok_recovery.signed_in
    assert no_tok_recovery.error_key == "auth.session.expired"

    state = await presenter.sign_in("secretary.a@synthetic.test", "secret")
    assert state.signed_in
    assert state.principal is not None
    assert state.principal.roles == frozenset({Role.SECRETARY})
    assert presenter.current_token() == "access-1"

    recovered = await presenter.recover_session()
    assert recovered.signed_in
    assert presenter.current_token() == "access-2"

    auth_client.refresh.side_effect = AuthenticationError(
        code="UNAUTHENTICATED", message_key="auth.session.expired"
    )
    failed_recovery = await presenter.recover_session()
    assert not failed_recovery.signed_in
    assert failed_recovery.error_key == "auth.session.expired"

    auth_client.refresh.side_effect = None
    await presenter.sign_in("secretary.a@synthetic.test", "secret")
    signed_out = await presenter.sign_out()
    assert not signed_out.signed_in
    assert signed_out.principal is None
    auth_client.sign_out.assert_awaited()

    auth_client.sign_in.side_effect = AuthenticationError(
        code="UNAUTHENTICATED", message_key="auth.credentials.invalid"
    )
    failed = await presenter.sign_in("secretary.a@synthetic.test", "wrong")
    assert not failed.signed_in
    assert failed.error_key == "auth.credentials.invalid"

    with pytest.raises(AuthenticationError):
        principal_from_json({"roles": "not-a-list"})
    with pytest.raises(AuthenticationError):
        principal_from_json({"roles": [], "auth_version": "bad"})


async def _exercise_supabase_auth_client() -> None:
    """Verify SupabaseAuthClient HTTP calls and error mapping against a local TestServer."""
    status_box = {"status": 200}
    body_box: dict[str, object] = {"access_token": "a1", "refresh_token": "r1", "expires_in": 60}

    async def token_handler(request: web.Request) -> web.Response:
        """Simulate Supabase /auth/v1/token."""
        return web.json_response(body_box, status=status_box["status"])

    async def logout_handler(request: web.Request) -> web.Response:
        """Simulate Supabase /auth/v1/logout."""
        return web.Response(status=status_box["status"])

    app = web.Application()
    app.router.add_post("/auth/v1/token", token_handler)
    app.router.add_post("/auth/v1/logout", logout_handler)

    async with TestServer(app) as server, ClientSession() as session:
        with pytest.raises(ConfigurationError):
            SupabaseAuthClient(
                supabase_url="http://insecure.example.com",
                publishable_key="pub",
                session=session,
            )
        client = SupabaseAuthClient(
            supabase_url="https://auth.example.test",
            publishable_key="sb_publishable_test",
            session=session,
        )
        # Point client.base_url at the local TestServer for HTTP transport coverage.
        client.base_url = str(server.make_url("")).rstrip("/")

        with pytest.raises(AuthenticationError):
            await client.sign_in("", "pw")
        with pytest.raises(AuthenticationError):
            await client.refresh("")

        tokens = await client.sign_in("staff@synthetic.test", "pw")
        assert tokens.access_token == "a1"
        assert "a1" not in repr(tokens)

        refreshed = await client.refresh("r1")
        assert refreshed.refresh_token == "r1"

        await client.sign_out("")
        await client.sign_out("a1")

        status_box["status"] = 401
        with pytest.raises(AuthenticationError):
            await client.sign_in("staff@synthetic.test", "bad")

        status_box["status"] = 503
        with pytest.raises(DependencyUnavailableError):
            await client.sign_in("staff@synthetic.test", "pw")
        with pytest.raises(DependencyUnavailableError):
            await client.sign_out("a1")

        status_box["status"] = 200
        body_box.clear()
        body_box["unexpected"] = "shape"
        with pytest.raises(AuthenticationError):
            await client.sign_in("staff@synthetic.test", "pw")


def test_desktop_auth_presenter_lifecycle() -> None:
    """Run desktop authentication, client transport, and recovery lifecycle tests."""
    asyncio.run(_exercise_auth_presenter())
    asyncio.run(_exercise_supabase_auth_client())
