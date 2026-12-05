"""Supabase Auth desktop client for staff sign-in, refresh, and sign-out."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout

from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConfigurationError,
    DependencyUnavailableError,
)


@dataclass(frozen=True, kw_only=True)
class DesktopAuthTokens:
    """In-memory staff session tokens excluded from default diagnostic representations."""

    access_token: str
    refresh_token: str
    expires_in: int

    def __repr__(self) -> str:
        """Exclude raw tokens from representations and logs."""
        return f"DesktopAuthTokens(expires_in={self.expires_in!r})"


class AuthClientProtocol(Protocol):
    """Protocol for desktop authentication and session recovery."""

    async def sign_in(self, email: str, password: str) -> DesktopAuthTokens:
        """Authenticate staff credentials and return short-lived session tokens."""
        ...

    async def refresh(self, refresh_token: str) -> DesktopAuthTokens:
        """Exchange a refresh token for a fresh access token."""
        ...

    async def sign_out(self, access_token: str) -> None:
        """Revoke the active Supabase Auth session."""
        ...


class SupabaseAuthClient:
    """HTTPS client for Supabase Auth using only the public project URL and publishable key."""

    def __init__(
        self,
        *,
        supabase_url: str,
        publishable_key: str,
        session: ClientSession,
        timeout_seconds: float = 10.0,
    ) -> None:
        """Validate the HTTPS Supabase URL and store client dependencies."""
        parts = urlsplit(supabase_url.rstrip("/"))
        if parts.scheme != "https" or not parts.hostname or not publishable_key.strip():
            raise ConfigurationError(code="INVALID_CONFIGURATION", message_key="config.invalid")
        self.base_url = supabase_url.rstrip("/")
        self.publishable_key = publishable_key
        self.session = session
        self.timeout_seconds = timeout_seconds

    async def _post_token(self, grant_type: str, payload: dict[str, str]) -> DesktopAuthTokens:
        """Call Supabase Auth token endpoint for password or refresh_token grants."""
        try:
            async with self.session.post(
                f"{self.base_url}/auth/v1/token",
                params={"grant_type": grant_type},
                headers={"apikey": self.publishable_key, "Content-Type": "application/json"},
                json=payload,
                allow_redirects=False,
                timeout=ClientTimeout(total=self.timeout_seconds),
            ) as response:
                if response.status in {400, 401, 403}:
                    raise AuthenticationError(
                        code="UNAUTHENTICATED", message_key="auth.credentials.invalid"
                    )
                if response.status >= 500:
                    raise DependencyUnavailableError(
                        code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
                    )
                data: object = await response.json()
        except ClientConnectionError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
            ) from exc

        if not isinstance(data, dict):
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.provider.invalid")
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        expires_in = data.get("expires_in", 3600)
        if (
            not isinstance(access, str)
            or not isinstance(refresh, str)
            or type(expires_in) is not int
        ):
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.provider.invalid")
        return DesktopAuthTokens(access_token=access, refresh_token=refresh, expires_in=expires_in)

    async def sign_in(self, email: str, password: str) -> DesktopAuthTokens:
        """Sign in with staff email and password."""
        if not email.strip() or not password:
            raise AuthenticationError(
                code="UNAUTHENTICATED", message_key="auth.credentials.invalid"
            )
        return await self._post_token("password", {"email": email.strip(), "password": password})

    async def refresh(self, refresh_token: str) -> DesktopAuthTokens:
        """Recover an expired session using the in-memory refresh token."""
        if not refresh_token.strip():
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.session.expired")
        return await self._post_token("refresh_token", {"refresh_token": refresh_token})

    async def sign_out(self, access_token: str) -> None:
        """Revoke the current session at Supabase Auth."""
        if not access_token.strip():
            return
        try:
            async with self.session.post(
                f"{self.base_url}/auth/v1/logout",
                headers={
                    "apikey": self.publishable_key,
                    "Authorization": f"Bearer {access_token}",
                },
                allow_redirects=False,
                timeout=ClientTimeout(total=self.timeout_seconds),
            ) as response:
                if response.status >= 500:
                    raise DependencyUnavailableError(
                        code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
                    )
        except ClientConnectionError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="auth.provider.unavailable"
            ) from exc
