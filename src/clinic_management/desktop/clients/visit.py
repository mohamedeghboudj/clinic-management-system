"""Native desktop transport for authorized requests and UI-thread refreshes."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout, WSMsgType

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.application.retry import RetryPolicy
from clinic_management.config.desktop import DesktopSettings
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)

PRIOR_WRITE_UNCERTAIN = "prior_write_uncertain"


@dataclass(frozen=True)
class VisitClient:
    """Keep short-lived tokens in memory and send writes only to the configured API."""

    settings: DesktopSettings
    session: ClientSession
    token: Callable[[], str] = field(repr=False)
    clinic_id: UUID
    retry: RetryPolicy = RetryPolicy()

    def url(self, path: str) -> str:
        """Limit requests to a path under the configured authority and API prefix."""
        if not path.startswith("/") or path.startswith("//") or any(c in path for c in "?#\\"):
            raise ValueError("Invalid API path")
        if any(piece in {".", ".."} for piece in path.split("/")) or "%" in path:
            raise ValueError("Invalid API path")
        base = self.settings.api_base_url.rstrip("/").removesuffix("/api/v1")
        return base + "/api/v1" + path

    def headers(self) -> dict[str, str]:
        """Obtain the current session and clinic for this request only."""
        return {"Authorization": "Bearer " + self.token(), "X-Clinic-ID": str(self.clinic_id)}

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Apply bounded retries to safe reads and reconcile keyed writes on response loss."""
        if not self.retry.allows_retry(method, key is not None):
            raise ValueError("Invalid method or command key")
        # Serialize once so mutations by another task cannot change a replay.
        import json

        payload = None if body is None else json.dumps(body, allow_nan=False).encode()
        params = dict(query or {})
        write_uncertain = False

        async def send(stable: UUID | None) -> dict[str, object]:
            """Issue the immutable original command with its original version and key."""
            nonlocal write_uncertain
            headers = self._request_headers(stable, version, has_body=payload is not None)
            try:
                return await self._exchange(method, path, headers, params, payload)
            except DependencyUnavailableError, TimeoutError, ConnectionError:
                write_uncertain = stable is not None
                raise
            except ClinicError as error:
                if write_uncertain:
                    raise type(error)(
                        code=error.code,
                        message_key=error.message_key,
                        safe_details={**error.safe_details, PRIOR_WRITE_UNCERTAIN: "true"},
                    ) from error
                raise

        async def lookup(stable: UUID) -> dict[str, object] | None:
            """Reconcile only the original actor's visible receipt before replay."""
            try:
                return await self._exchange(
                    "GET", "/commands/" + str(stable), self.headers(), {}, None
                )
            except NotFoundError:
                return None
            except PermissionDeniedError as error:
                raise PermissionDeniedError(
                    code=error.code, message_key="command.outcome.denied"
                ) from error

        return await self.retry.run(
            send,
            deadline=monotonic() + self.settings.request_timeout_seconds,
            key=key,
            status=lookup if key else None,
        )

    def _request_headers(
        self, key: UUID | None, version: int | None, *, has_body: bool
    ) -> dict[str, str]:
        """Attach the original command metadata to an authenticated request."""
        headers = self.headers()
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _exchange(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        query: dict[str, str],
        payload: bytes | None,
    ) -> dict[str, object]:
        """Read safe JSON and convert transport failures to stable categories."""
        errors = {
            401: AuthenticationError,
            403: PermissionDeniedError,
            404: NotFoundError,
            409: ConflictError,
            422: ValidationError,
        }
        try:
            async with self.session.request(
                method,
                self.url(path),
                headers=headers,
                params=query,
                data=payload,
                allow_redirects=False,
                timeout=ClientTimeout(total=self.settings.request_timeout_seconds),
            ) as response:
                if response.status == 408 or response.status >= 500:
                    raise DependencyUnavailableError(
                        code="DEPENDENCY_UNAVAILABLE", message_key="api.busy"
                    )
                if response.status != 200:
                    raise errors.get(response.status, ValidationError)(
                        code="REQUEST_FAILED", message_key="api.request.failed"
                    )
                data: object = await response.json()
                if not isinstance(data, dict):
                    raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
                return data
        except ClientConnectionError as exc:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="api.disconnected"
            ) from exc

    async def subscribe(
        self,
        post: Callable[[Callable[[], None]], None],
        refresh: Callable[[ChangeHint | None], None],
    ) -> None:
        """Run in the background event loop; post refresh jobs to the GUI thread.

        Each successful upgrade triggers a full authorized refetch. A caller can
        cancel the worker on sign-out. Bounded retries tolerate transient disconnects.
        """
        seen: OrderedDict[UUID, None] = OrderedDict()

        # A healthy subscription can last the whole shift. Bound consecutive reconnects.
        for attempt in range(1, self.retry.max_attempts + 1):
            try:
                await self._listen(post, refresh, seen)
                return
            except ConnectionError:
                if attempt < self.retry.max_attempts:
                    await asyncio.sleep(self.retry.delay_for(attempt, 1))
        raise DependencyUnavailableError(code="RETRY_EXHAUSTED", message_key="events.disconnected")

    async def _listen(
        self,
        post: Callable[[Callable[[], None]], None],
        refresh: Callable[[ChangeHint | None], None],
        seen: OrderedDict[UUID, None],
    ) -> None:
        """Read one authorized stream and request reconciliation after reconnection."""
        try:
            async with self.session.ws_connect(
                self.url("/events"), headers=self.headers(), max_msg_size=4096, heartbeat=20
            ) as socket:
                post(lambda: refresh(None))
                async for frame in socket:
                    if frame.type == WSMsgType.TEXT:
                        data = frame.json()
                        hint = ChangeHint(
                            event_id=UUID(data["event_id"]),
                            event_type=data["event_type"],
                            entity_id=UUID(data["entity_id"]),
                            entity_version=data["entity_version"],
                        )
                        if hint.event_id not in seen:
                            seen[hint.event_id] = None
                            if len(seen) > 1024:
                                seen.popitem(last=False)
                            from functools import partial

                            post(partial(refresh, hint))
                if socket.close_code == 1008:
                    raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        except ClientConnectionError as exc:
            raise ConnectionError("Event connection unavailable") from exc
        raise ConnectionError("Event stream disconnected")
