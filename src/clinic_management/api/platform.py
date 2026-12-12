"""HTTP and WebSocket adapters for the shared visit API."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

from aiohttp import web
from psycopg import OperationalError
from psycopg import errors as db_errors

from clinic_management.application.contracts.health import HealthStatus
from clinic_management.application.contracts.visit import ChangeHint, CommandContext, CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConflictError,
    DependencyUnavailableError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)


class Resolver(Protocol):
    """Only the identity method consumed by the HTTP boundary."""

    def resolve_principal(self, access_token: str, *, clinic_id: UUID, at: datetime) -> Principal:
        """Resolve a current principal using verified credentials and membership."""
        ...


PRINCIPAL = web.RequestKey("principal", Principal)
CORRELATION = web.RequestKey("correlation", UUID)
PREFIX = "/api/v1"
type Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
type Observe = Callable[[str, float], None]


def status_for(error: ClinicError) -> int:
    """Map domain failures to stable transport status codes."""
    codes = {
        AuthenticationError: 401,
        PermissionDeniedError: 403,
        NotFoundError: 404,
        ConflictError: 409,
        InvalidTransitionError: 409,
        ValidationError: 422,
        DependencyUnavailableError: 503,
    }
    return next((code for kind, code in codes.items() if isinstance(error, kind)), 500)


def command_context(request: web.Request) -> CommandContext:
    """Build mutation metadata from the authenticated request and validated key."""
    try:
        key = UUID(request.headers["Idempotency-Key"])
    except (ValueError, KeyError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid") from exc
    return CommandContext(
        principal=request[PRINCIPAL], key=key, correlation_id=request[CORRELATION]
    )


def expected_version(request: web.Request) -> int:
    """Require a strong quoted nonnegative integer If-Match value."""
    value = request.headers.get("If-Match", "")
    digits = value[1:-1]
    if (
        not value.startswith('"')
        or not value.endswith('"')
        or not digits.isascii()
        or not digits.isdecimal()
        or len(digits) > 10
    ):
        raise ValidationError(code="INVALID_VALUE", message_key="version.invalid")
    return int(digits)


def receipt_json(receipt: CommandReceipt) -> dict[str, object]:
    """Project a committed receipt into its public metadata contract."""
    return {
        "key": str(receipt.key),
        "operation": receipt.operation,
        "resource_id": str(receipt.resource_id),
        "resource_version": receipt.resource_version,
        "committed_at": receipt.committed_at.isoformat(),
    }


def hint_json(hint: ChangeHint) -> dict[str, object]:
    """Project only the four authorized invalidation fields."""
    return {
        "event_id": str(hint.event_id),
        "event_type": hint.event_type,
        "entity_id": str(hint.entity_id),
        "entity_version": hint.entity_version,
    }


@dataclass(frozen=True)
class PlatformHTTP:
    """HTTP handlers sharing one authorization policy and visit gateway."""

    gateway: ConnectedGateway
    identity: Resolver
    observe: Observe

    async def principal(self, request: web.Request) -> Principal:
        """Resolve the token and requested clinic through the current identity provider."""
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        try:
            clinic = UUID(request.headers.get("X-Clinic-ID", ""))
        except ValueError as exc:
            raise ValidationError(code="INVALID_VALUE", message_key="clinic.invalid") from exc
        actor = await asyncio.to_thread(
            self.identity.resolve_principal, token, clinic_id=clinic, at=datetime.now(UTC)
        )
        if actor.clinic_id != clinic:
            raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")
        return actor

    @web.middleware
    async def boundary(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        """Translate safe errors and measure durations without recording sensitive paths."""
        start = monotonic()
        request[CORRELATION] = uuid4()
        try:
            if request.path != PREFIX + "/health/ready":
                request[PRINCIPAL] = await self.principal(request)
            return await handler(request)
        except ClinicError as exc:
            return web.json_response(
                {
                    "code": exc.code,
                    "message_key": exc.message_key,
                    "correlation_id": str(request[CORRELATION]),
                },
                status=status_for(exc),
            )
        except (
            db_errors.UniqueViolation,
            db_errors.ExclusionViolation,
            db_errors.SerializationFailure,
            db_errors.DeadlockDetected,
        ):
            return web.json_response(
                {
                    "code": "CONFLICT",
                    "message_key": "command.conflict",
                    "correlation_id": str(request[CORRELATION]),
                },
                status=409,
            )
        except OperationalError:
            return web.json_response(
                {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "message_key": "db.unavailable",
                    "correlation_id": str(request[CORRELATION]),
                },
                status=503,
            )
        except web.HTTPException:
            raise
        except Exception:  # noqa: BLE001 -- raw adapter errors may carry protected row values
            return web.json_response(
                {
                    "code": "UNEXPECTED_FAILURE",
                    "message_key": "server.failure",
                    "correlation_id": str(request[CORRELATION]),
                },
                status=500,
            )
        finally:
            self.observe("request_seconds", monotonic() - start)

    async def ready(self, request: web.Request) -> web.Response:
        """Report readiness from actual dependencies through the public allowlist."""
        health = await asyncio.to_thread(self.gateway.ready)
        return web.json_response(
            {
                "component": health.component,
                "status": health.status.value,
                "checked_at": health.checked_at.isoformat(),
                "code": health.code,
            },
            status=200 if health.status == HealthStatus.OK else 503,
        )

    async def command(self, request: web.Request) -> web.Response:
        """Read a committed receipt only when it is still visible."""
        try:
            key = UUID(request.match_info["key"])
        except ValueError as exc:
            raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid") from exc
        result = await asyncio.to_thread(self.gateway.command_status, request[PRINCIPAL], key)
        if result is None:
            raise NotFoundError(code="NOT_FOUND", message_key="command.missing")
        return web.json_response(receipt_json(result), headers={"Cache-Control": "no-store"})

    async def events(self, request: web.Request) -> web.WebSocketResponse:
        """Subscribe before upgrade and revalidate idle sessions and every delivery."""
        actor = request[PRINCIPAL]
        cursor = await asyncio.to_thread(self.gateway.watermark, actor.clinic_id)
        socket = web.WebSocketResponse(heartbeat=20, max_msg_size=1024)
        await socket.prepare(request)
        try:
            while not socket.closed:
                current = await self.principal(request)
                cursor, hints = await asyncio.to_thread(self.gateway.poll, current, cursor)
                for hint in hints:
                    latest = await self.principal(request)
                    if await asyncio.to_thread(
                        self.gateway.visible, latest, hint.event_type, hint.entity_id
                    ):
                        await socket.send_json(hint_json(hint))
                try:
                    await socket.receive(timeout=0.5)
                    break
                except TimeoutError:
                    continue
        except ClinicError as exc:
            await socket.close(code=1008 if status_for(exc) in {401, 403} else 1011)
        finally:
            await socket.close()
        return socket


def make_app(
    gateway: ConnectedGateway,
    identity: Resolver,
    features: Iterable[web.RouteDef] = (),
    *,
    observe: Observe = lambda name, seconds: None,
) -> web.Application:
    """Authenticate each feature route and assemble one shared application."""
    http = PlatformHTTP(gateway, identity, observe)
    app = web.Application(middlewares=[http.boundary], client_max_size=64 * 1024)
    app.add_routes(
        [
            web.get(PREFIX + "/health/ready", http.ready),
            web.get(PREFIX + "/commands/{key}", http.command),
            web.get(PREFIX + "/events", http.events),
            *features,
        ]
    )
    return app
