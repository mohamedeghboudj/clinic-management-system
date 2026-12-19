"""Desktop presenter for staff authentication, session recovery, and sign-out."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from clinic_management.desktop.clients.auth import AuthClientProtocol, DesktopAuthTokens
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import AuthenticationError, ClinicError


@dataclass(frozen=True, kw_only=True)
class AuthState:
    """UI-bindable authentication state without exposing raw tokens."""

    signed_in: bool = False
    principal: Principal | None = None
    busy: bool = False
    error_key: str | None = None


def principal_from_json(data: dict[str, object]) -> Principal:
    """Deserialize a server-verified /api/v1/me response into a Principal."""
    raw_roles = data.get("roles")
    if not isinstance(raw_roles, list):
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.principal.invalid")
    staff_raw = data.get("staff_id")
    patient_raw = data.get("patient_id")
    auth_ver = data.get("auth_version")
    if type(auth_ver) is not int:
        raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.principal.invalid")
    return Principal(
        account_id=UUID(str(data["account_id"])),
        clinic_id=UUID(str(data["clinic_id"])),
        membership_id=UUID(str(data["membership_id"])),
        staff_id=UUID(str(staff_raw)) if staff_raw is not None else None,
        patient_id=UUID(str(patient_raw)) if patient_raw is not None else None,
        roles=frozenset(Role(str(item)) for item in raw_roles),
        auth_version=auth_ver,
    )


class AuthPresenter:
    """Coordinate staff sign-in, in-memory token storage, and session recovery."""

    def __init__(
        self,
        *,
        auth_client: AuthClientProtocol,
        visit_client: VisitClient,
        on_state: Callable[[AuthState], None] | None = None,
    ) -> None:
        """Initialize the presenter with auth and API clients."""
        self.auth_client = auth_client
        self.visit_client = visit_client
        self.on_state = on_state
        self._tokens: DesktopAuthTokens | None = None
        self.state = AuthState()

    def _emit(self, state: AuthState) -> AuthState:
        """Update and publish the current AuthState."""
        self.state = state
        if self.on_state is not None:
            self.on_state(state)
        return state

    def current_token(self) -> str:
        """Return the active in-memory bearer token for VisitClient requests."""
        if self._tokens is None:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        return self._tokens.access_token

    async def sign_in(self, email: str, password: str) -> AuthState:
        """Sign in via Supabase Auth and verify clinic membership via GET /me."""
        self._emit(AuthState(busy=True))
        try:
            tokens = await self.auth_client.sign_in(email, password)
            self._tokens = tokens
            me_payload = await self.visit_client.request("GET", "/me")
            principal = principal_from_json(me_payload)
        except ClinicError as exc:
            self._tokens = None
            return self._emit(AuthState(signed_in=False, principal=None, error_key=exc.message_key))
        return self._emit(AuthState(signed_in=True, principal=principal))

    async def recover_session(self) -> AuthState:
        """Refresh an expired access token and re-verify clinic membership."""
        if self._tokens is None:
            return self._emit(AuthState(signed_in=False, error_key="auth.session.expired"))
        self._emit(AuthState(signed_in=False, principal=self.state.principal, busy=True))
        try:
            tokens = await self.auth_client.refresh(self._tokens.refresh_token)
            self._tokens = tokens
            me_payload = await self.visit_client.request("GET", "/me")
            principal = principal_from_json(me_payload)
        except ClinicError as exc:
            self._tokens = None
            return self._emit(AuthState(signed_in=False, principal=None, error_key=exc.message_key))
        return self._emit(AuthState(signed_in=True, principal=principal))

    async def sign_out(self) -> AuthState:
        """Revoke the remote session and clear all in-memory tokens."""
        token = self._tokens.access_token if self._tokens else ""
        self._tokens = None
        if token:
            try:
                await self.auth_client.sign_out(token)
            except ClinicError:
                pass
        return self._emit(AuthState(signed_in=False, principal=None))
