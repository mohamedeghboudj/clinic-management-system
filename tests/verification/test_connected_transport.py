"""Exercise the real HTTP and WebSocket transports on two independent client sessions."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from clinic_management.api.platform import (
    PREFIX,
    command_context,
    expected_version,
    make_app,
    receipt_json,
)
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.application.retry import RetryPolicy
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.visit import PRIOR_WRITE_UNCERTAIN, VisitClient
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from tests.verification.test_platform_storage import actor


class VisitFixture:
    """Synthetic peer adapter simulating a lost response after a payment commits."""

    def __init__(self) -> None:
        """Set up an issued invoice fixture with two authorized desktop sessions."""
        self.actor = actor()
        self.other = replace(self.actor, account_id=uuid4())
        self.receipt: CommandReceipt | None = None
        self.rows: list[tuple[int, ChangeHint]] = []
        self.calls = 0
        self.paid = 0
        self.revoked = False
        self.allowed = True

    def resolve(self, token: str, *, clinic_id: UUID, at: datetime) -> Principal:
        """Resolve distinct users and allow live revocation during the test."""
        if token not in {"first", "second"} or self.revoked:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        return self.actor if token == "first" else self.other

    def lookup(self, who: Principal, key: UUID) -> CommandReceipt | None:
        """Include the authenticated account and key in the fixture lookup."""
        if who == self.actor and self.receipt and key == self.receipt.key:
            return self.receipt
        return None

    async def pay(self, req: web.Request) -> web.Response:
        """Drop the first HTTP response after recording one synthetic payment."""
        ctx = command_context(req)
        self.calls += 1
        if expected_version(req) != 1:
            raise ConflictError(code="STALE_VERSION", message_key="version.stale")
        data = await req.json()
        assert data == {"amount": "400.00"}
        self.paid += 400
        self.receipt = CommandReceipt(
            key=ctx.key,
            operation="BillingWorkflow.pay",
            resource_id=uuid4(),
            resource_version=2,
            committed_at=datetime.now(UTC),
        )
        hint = ChangeHint(
            event_id=uuid4(),
            event_type="PAYMENT_RECORDED",
            entity_id=self.receipt.resource_id,
            entity_version=2,
        )
        self.rows.extend([(1, hint), (2, hint)])
        assert req.transport
        req.transport.close()
        return web.json_response(receipt_json(self.receipt))

    def app(self) -> web.Application:
        """Serve the actual M1 endpoints with synthetic identity and billing adapters."""
        healthy = ComponentHealth(
            component="backend", status=HealthStatus.OK, checked_at=datetime.now(UTC), code=None
        )
        gateway = ConnectedGateway(
            lambda: healthy,
            self.lookup,
            lambda who, op, resource: self.allowed,
            lambda clinic: len(self.rows),
            lambda clinic, after: [r for r in self.rows if r[0] > after],
        )
        identity = Mock()
        identity.resolve_principal.side_effect = self.resolve
        return make_app(gateway, identity, [web.post(PREFIX + "/payments", self.pay)])


async def two_workstations() -> None:
    """Reconcile a dropped payment ACK and refresh a second GUI over a real socket."""
    fixture = VisitFixture()
    async with TestServer(fixture.app()) as server, ClientSession() as a, ClientSession() as b:
        settings = DesktopSettings(
            api_base_url=str(server.make_url(PREFIX)),
            request_timeout_seconds=4,
            locale="en",
            allow_insecure_localhost=True,
        )
        first = VisitClient(settings, a, lambda: "first", fixture.actor.clinic_id)
        second = VisitClient(settings, b, lambda: "second", fixture.actor.clinic_id)
        inbox: asyncio.Queue[ChangeHint | None] = asyncio.Queue()

        def post(callback: Callable[[], None]) -> None:
            """Queue work on the UI event loop."""
            asyncio.get_running_loop().call_soon_threadsafe(callback)

        task = asyncio.create_task(second.subscribe(post, inbox.put_nowait))
        try:
            assert await asyncio.wait_for(inbox.get(), 3) is None
            key = uuid4()
            result = await first.request(
                "POST", "/payments", key=key, version=1, body={"amount": "400.00"}
            )
            assert result["key"] == str(key)
            hint = await asyncio.wait_for(inbox.get(), 3)
            assert hint and str(hint.entity_id) == result["resource_id"]
            assert (fixture.calls, fixture.paid, 1000 - fixture.paid) == (1, 400, 600)
            assert not inbox.qsize()
            with pytest.raises(NotFoundError):
                await second.request("GET", "/commands/" + str(key))
            fixture.allowed = False
            with pytest.raises(NotFoundError):
                await first.request("GET", "/commands/" + str(key))
            fixture.revoked = True
            with pytest.raises(AuthenticationError):
                await asyncio.wait_for(task, 4)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def test_two_workstations() -> None:
    """Exercise two-client recovery without a local database or a real patient."""
    asyncio.run(two_workstations())


def test_denied_and_malformed_requests() -> None:
    """Deny missing credentials, foreign clinics, bad versions and malformed keys."""

    async def run() -> None:
        """Verify error envelopes without reflecting request content."""
        fixture = VisitFixture()
        async with TestServer(fixture.app()) as server, ClientSession() as session:
            url = str(server.make_url(PREFIX))
            settings = DesktopSettings(
                api_base_url=url,
                request_timeout_seconds=2,
                locale="en",
                allow_insecure_localhost=True,
            )
            client = VisitClient(settings, session, lambda: "first", fixture.actor.clinic_id)
            assert (await client.request("GET", "/health/ready"))["status"] == "OK"
            for path in ("//elsewhere", "/../x"):
                with pytest.raises(ValueError):
                    client.url(path)
            with pytest.raises(ValueError):
                await client.request("POST", "/patients")
            with pytest.raises(PermissionDeniedError):
                await replace(client, clinic_id=uuid4()).request("GET", "/commands/" + str(uuid4()))
            with pytest.raises(ValidationError):
                await client.request("GET", "/commands/no-uuid")
            with pytest.raises(ValidationError):
                await client.request("POST", "/payments", key=uuid4())
            with pytest.raises(ConflictError):
                await client.request("POST", "/payments", key=uuid4(), version=9)
            async with session.get(url + "/commands/x") as response:
                assert response.status == 401
                assert set(await response.json()) == {"code", "message_key", "correlation_id"}
            async with session.post(url + "/payments", headers=client.headers()) as response:
                assert response.status == 422
            async with session.get(
                url + "/events", headers={"Authorization": "Bearer first"}
            ) as response:
                assert response.status == 422

    asyncio.run(run())


def test_event_reconnect_exhaustion() -> None:
    """Fail explicitly once repeated connection failures exhaust the desktop retry budget."""

    async def verify() -> None:
        """Exercise both failure and clean shutdown paths of the background worker."""
        async with ClientSession() as session:
            settings = DesktopSettings(
                api_base_url="https://example.invalid", request_timeout_seconds=2, locale="en"
            )
            client = VisitClient(
                settings,
                session,
                lambda: "fixture",
                uuid4(),
                RetryPolicy(max_attempts=2, base_delay_seconds=0.001),
            )
            with patch.object(VisitClient, "_listen", new_callable=AsyncMock) as listen:
                listen.side_effect = ConnectionError()
                with pytest.raises(DependencyUnavailableError):
                    await client.subscribe(Mock(), Mock())
                assert listen.await_count == 2
                listen.side_effect = None
                await client.subscribe(Mock(), Mock())

    asyncio.run(verify())


@pytest.mark.parametrize("status,error_type", [(403, PermissionDeniedError), (404, NotFoundError)])
@pytest.mark.parametrize("prior_loss", [False, True])
def test_final_write_denial_is_distinct_from_receipt_denial(
    status: int, error_type: type[PermissionDeniedError | NotFoundError], prior_loss: bool
) -> None:
    """Classify the last send independently and retain uncertainty only after loss."""

    async def verify() -> None:
        """Use the real HTTP client and inspect the immutable retry request."""
        key = uuid4()
        payload: dict[str, object] = {"amount": "400.00"}
        trace: list[tuple[str, str, bytes, str | None, str | None]] = []

        async def respond(request: web.Request) -> web.Response:
            """Lose one write response, hide its receipt and then deny replay."""
            trace.append(
                (
                    request.method,
                    request.path,
                    await request.read(),
                    request.headers.get("Idempotency-Key"),
                    request.headers.get("If-Match"),
                )
            )
            if request.method == "GET":
                return web.Response(status=404)
            if prior_loss and len(trace) == 1:
                payload["amount"] = "999.00"
                return web.Response(status=503)
            return web.Response(status=status)

        invoice_path = f"/invoices/{uuid4()}/payments"
        app = web.Application()
        app.router.add_post(PREFIX + invoice_path, respond)
        app.router.add_get(PREFIX + "/commands/{key}", respond)
        async with TestServer(app) as server, ClientSession() as session:
            client = VisitClient(
                DesktopSettings(
                    api_base_url=str(server.make_url(PREFIX)),
                    request_timeout_seconds=2,
                    locale="en",
                    allow_insecure_localhost=True,
                ),
                session,
                lambda: "synthetic",
                uuid4(),
                RetryPolicy(max_attempts=2, base_delay_seconds=0.001),
            )
            with pytest.raises(error_type) as denial:
                await client.request("POST", invoice_path, key=key, version=2, body=payload)
        assert denial.value.message_key == "api.request.failed"
        assert denial.value.safe_details.get(PRIOR_WRITE_UNCERTAIN) == (
            "true" if prior_loss else None
        )
        write = (
            "POST",
            PREFIX + invoice_path,
            json.dumps({"amount": "400.00"}).encode(),
            str(key),
            '"2"',
        )
        lookup = ("GET", PREFIX + f"/commands/{key}", b"", None, None)
        assert trace == ([write, lookup, write] if prior_loss else [write])

    asyncio.run(verify())


@pytest.mark.parametrize("status", [408, 502, 503])
def test_nonbilling_transport_follows_shared_retry_rules(status: int) -> None:
    """Bound non-billing reads and writes and stop replay when status access is denied."""

    async def verify() -> None:
        """Drive real HTTP requests to synthetic patient and command routes."""
        requests: list[tuple[str, str, str | None]] = []
        key = uuid4()

        async def reply(request: web.Request) -> web.Response:
            """Return transient patient failures and deny an authorized receipt lookup."""
            requests.append((request.method, request.path, request.headers.get("Idempotency-Key")))
            if request.path.startswith(PREFIX + "/commands/"):
                return web.Response(status=403)
            return web.Response(status=status)

        app = web.Application()
        app.router.add_route("*", PREFIX + "/patients", reply)
        app.router.add_get(PREFIX + "/commands/{key}", reply)
        async with TestServer(app) as server, ClientSession() as session:
            client = VisitClient(
                DesktopSettings(
                    api_base_url=str(server.make_url(PREFIX)),
                    request_timeout_seconds=2,
                    locale="en",
                    allow_insecure_localhost=True,
                ),
                session,
                lambda: "synthetic",
                uuid4(),
                RetryPolicy(max_attempts=2, base_delay_seconds=0.001),
            )
            with pytest.raises(DependencyUnavailableError) as exhausted:
                await client.request("GET", "/patients")
            assert exhausted.value.message_key == "transport.retry.exhausted"
            with pytest.raises(ValueError, match="command key"):
                await client.request("POST", "/patients")
            with pytest.raises(PermissionDeniedError) as denied:
                await client.request("POST", "/patients", key=key)
            assert denied.value.message_key == "command.outcome.denied"
        assert requests == [
            ("GET", PREFIX + "/patients", None),
            ("GET", PREFIX + "/patients", None),
            ("POST", PREFIX + "/patients", str(key)),
            ("GET", PREFIX + f"/commands/{key}", None),
        ]

    asyncio.run(verify())
