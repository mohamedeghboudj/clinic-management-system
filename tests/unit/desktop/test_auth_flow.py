"""Unit tests for desktop staff authentication, recovery, and sign-out."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.auth import DesktopAuthTokens
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.presenters.auth import AuthPresenter
from clinic_management.domain.access.enums import Role
from clinic_management.domain.shared.errors import AuthenticationError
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

    presenter = AuthPresenter(auth_client=auth_client, visit_client=visit_client)
    with pytest.raises(AuthenticationError):
        presenter.current_token()

    state = await presenter.sign_in("secretary.a@synthetic.test", "secret")
    assert state.signed_in
    assert state.principal is not None
    assert state.principal.roles == frozenset({Role.SECRETARY})
    assert presenter.current_token() == "access-1"

    recovered = await presenter.recover_session()
    assert recovered.signed_in
    assert presenter.current_token() == "access-2"

    signed_out = await presenter.sign_out()
    assert not signed_out.signed_in
    assert signed_out.principal is None
    auth_client.sign_out.assert_awaited_once_with("access-2")

    auth_client.sign_in.side_effect = AuthenticationError(
        code="UNAUTHENTICATED", message_key="auth.credentials.invalid"
    )
    failed = await presenter.sign_in("secretary.a@synthetic.test", "wrong")
    assert not failed.signed_in
    assert failed.error_key == "auth.credentials.invalid"


def test_desktop_auth_presenter_lifecycle() -> None:
    """Run desktop authentication and recovery lifecycle tests."""
    asyncio.run(_exercise_auth_presenter())
