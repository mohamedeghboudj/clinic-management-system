"""Synthetic clinical workflow, loopback HTTP and desktop scheduling fixtures."""

from __future__ import annotations

import asyncio
import tkinter as tk
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from clinic_management.api.clinical_routes import clinical_aiohttp_routes
from clinic_management.api.platform import PREFIX, PRINCIPAL, Handler, make_app
from clinic_management.application.clinical import ClinicalService
from clinic_management.application.contracts.health import ComponentHealth, HealthStatus
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.application.gateway import ConnectedGateway
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.clinical import ClinicalApiClient, JsonTransport
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels.clinical import ClinicalPanel
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.shared.errors import AuthenticationError, ValidationError
from clinic_management.domain.shared.money import Money
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clinical_transaction import (
    InMemoryReceiptRepository,
    MemoryVisitTransaction,
    memory_appointment_context,
    memory_patient_assigned_staff,
)
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.store import MemoryStore

AT = datetime(2026, 12, 21, 9, tzinfo=UTC)
CLINIC = UUID(int=610)
DOCTOR = UUID(int=611)
STAFF = UUID(int=612)
SERVICE = UUID(int=613)
PATIENT = UUID(int=614)
SECOND_PATIENT = UUID(int=615)
APPOINTMENT = UUID(int=616)
SAME_PATIENT_APPOINTMENT = UUID(int=617)
SECOND_PATIENT_APPOINTMENT = UUID(int=618)


def _actor(number: int, role: Role, staff: UUID, *, clinic: UUID = CLINIC) -> Principal:
    """Give each synthetic identity a distinct account and clinic membership."""
    return Principal(
        account_id=UUID(int=number),
        membership_id=UUID(int=number + 100),
        clinic_id=clinic,
        staff_id=staff,
        patient_id=None,
        roles=frozenset({role}),
        auth_version=1,
    )


@dataclass
class Identity:
    """Resolve opt-in test sessions without external identity or credentials."""

    actors: dict[str, Principal] = field(
        default_factory=lambda: {
            "first": _actor(630, Role.DOCTOR, STAFF),
            "second": _actor(630, Role.DOCTOR, STAFF),
            "secretary": _actor(631, Role.SECRETARY, UUID(int=632)),
            "unassigned": _actor(633, Role.DOCTOR, UUID(int=634)),
            "other-clinic": _actor(635, Role.DOCTOR, UUID(int=636), clinic=UUID(int=637)),
        }
    )
    expired: set[str] = field(default_factory=set)

    def resolve_principal(self, access_token: str, *, clinic_id: UUID, at: datetime) -> Principal:
        """Accept only active local sessions and let the production boundary check clinic scope."""
        if access_token not in self.actors or access_token in self.expired:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        return self.actors[access_token]


@dataclass(frozen=True)
class WireCall:
    """Record request and response metadata without collecting clinical content."""

    method: str
    path: str
    version: str | None
    status: int


@dataclass
class DelayedResponse:
    """Hold one successful read after the server computes its response."""

    path: str
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)


class LoopbackClinic:
    """Exercise real clinical routes and transactions against disposable memory data."""

    def __init__(self) -> None:
        """Prepare synthetic encounter data and an aiohttp application."""
        self.store = MemoryStore()
        self.clock = FrozenClock(current=AT)
        self.identity = Identity()
        self.calls: list[WireCall] = []
        self.delayed: DelayedResponse | None = None
        self._seed()
        self.workflow = ClinicalService(
            self.transaction,
            clock=self.clock,
            ids=SequenceIdGenerator([UUID(int=n) for n in range(2000, 2100)]),
            assigned_staff=memory_patient_assigned_staff,
        )

    def transaction(self, *, clinic_id: UUID = CLINIC) -> MemoryVisitTransaction:
        """Open a fresh repository view of the same synthetic store."""
        return MemoryVisitTransaction(self.store, clinic_id)

    def _seed(self) -> None:
        """Seed a catalogue and checked-in encounters with real doctor linkage."""
        with self.transaction() as tx:
            for doctor, staff in ((DOCTOR, STAFF), (UUID(int=640), UUID(int=634))):
                tx.staff.add_doctor(
                    DoctorProfile(
                        id=doctor,
                        clinic_id=CLINIC,
                        staff_id=staff,
                        specialty="Synthetic practice",
                        licence_number=f"TEST-{doctor.int}",
                    )
                )
            for offset, (appointment_id, patient_id) in enumerate(
                (
                    (APPOINTMENT, PATIENT),
                    (SAME_PATIENT_APPOINTMENT, PATIENT),
                    (SECOND_PATIENT_APPOINTMENT, SECOND_PATIENT),
                )
            ):
                start = AT + timedelta(hours=offset)
                appointment = Appointment(
                    id=appointment_id,
                    clinic_id=CLINIC,
                    patient_id=patient_id,
                    doctor_id=DOCTOR,
                    room_id=UUID(int=641),
                    slot=TimeSlot(start=start, end=start + timedelta(minutes=30)),
                    updated_at=start,
                )
                appointment.check_in(at=start)
                tx.appointments.add(appointment)
            tx.catalog.add(
                ServiceCatalogItem(
                    id=SERVICE,
                    clinic_id=CLINIC,
                    code="M5-CONSULT",
                    description="Synthetic visit service",
                    price=Money(amount=Decimal("1250.00"), currency="DZD"),
                )
            )
            tx.commit()

    def _receipt(self, actor: Principal, key: UUID) -> CommandReceipt | None:
        """Project an actor-scoped command receipt from the fixture store."""
        repository = InMemoryReceiptRepository(self.store, actor.clinic_id)
        return repository.lookup(actor.clinic_id, actor.account_id, key)

    def app(self) -> web.Application:
        """Register real clinical routes under the production HTTP boundary."""
        healthy = ComponentHealth(
            component="backend", status=HealthStatus.OK, checked_at=AT, code=None
        )
        gateway = ConnectedGateway(
            lambda: healthy,
            self._receipt,
            self.workflow.is_visible,
            lambda clinic: 0,
            lambda clinic, after: [],
        )

        async def appointment_context(request: web.Request) -> web.Response:
            """Serve #74 ``GET /appointments/{id}/context`` contract from memory."""
            try:
                appt_id = UUID(request.match_info["appointment_id"])
            except ValueError as exc:
                raise ValidationError(
                    code="INVALID_VALUE", message_key="reference.invalid"
                ) from exc
            payload = memory_appointment_context(self.store, request[PRINCIPAL], appt_id)
            return web.json_response(payload, headers={"Cache-Control": "no-store"})

        routes = [
            *cast("list[web.RouteDef]", clinical_aiohttp_routes(self.workflow)),
            web.get(PREFIX + "/appointments/{appointment_id}/context", appointment_context),
        ]
        app = make_app(gateway, self.identity, routes)

        @web.middleware
        async def observe(request: web.Request, handler: Handler) -> web.StreamResponse:
            """Keep a trace of request method, path, precondition and response status."""
            response = await handler(request)
            self.calls.append(
                WireCall(
                    request.method, request.path, request.headers.get("If-Match"), response.status
                )
            )
            gate = self.delayed
            if gate and request.method == "GET" and request.path == gate.path:
                self.delayed = None
                gate.reached.set()
                await asyncio.wait_for(gate.release.wait(), timeout=5)
            return response

        app.middlewares.insert(0, observe)
        return app


class Api:
    """Drive multiple real clients on one test-owned asyncio loop."""

    def __init__(self, clinic: LoopbackClinic, runner: asyncio.Runner) -> None:
        """Allocate an ephemeral localhost server for the synthetic application."""
        self.clinic = clinic
        self.runner = runner
        self.server = TestServer(clinic.app())
        self.sessions: list[ClientSession] = []

    async def start(self) -> None:
        """Bind the server only to loopback."""
        await self.server.start_server()

    async def close(self) -> None:
        """Close all client sessions and stop the local server."""
        for session in self.sessions:
            await session.close()
        await self.server.close()

    async def _transport(self, name: str) -> VisitClient:
        """Allocate a separate HTTP session for each transport created."""
        session = ClientSession()
        self.sessions.append(session)
        settings = DesktopSettings(
            api_base_url=str(self.server.make_url(PREFIX)),
            request_timeout_seconds=5,
            locale="en",
            allow_insecure_localhost=True,
        )
        return VisitClient(
            settings, session, lambda: name, self.clinic.identity.actors[name].clinic_id
        )

    def transport(self, name: str = "first") -> VisitClient:
        """Create a real client transport for the requested synthetic session."""
        return self.runner.run(self._transport(name))

    def client(self, name: str = "first") -> ClinicalApiClient:
        """Create the normal desktop clinical client."""
        return ClinicalApiClient(self.transport(name))

    async def raw(
        self,
        name: str,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        version: int | None = None,
    ) -> tuple[int, dict[str, object]]:
        """Read an exact HTTP outcome without the desktop exception mapping."""
        client = await self._transport(name)
        headers = client.headers()
        if version is not None:
            headers.update({"If-Match": f'"{version}"', "Idempotency-Key": str(UUID(int=651))})
        async with client.session.request(
            method, client.url(path), headers=headers, json=body
        ) as response:
            return response.status, cast("dict[str, object]", await response.json())


@dataclass(frozen=True)
class Selection:
    """Test-local host selection compatible with the panel's structural port."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass
class Session:
    """Structural stand-in for the unavailable shared active session."""

    client: JsonTransport
    principal: Principal
    epoch: int = 1


class Jobs:
    """Separate server work from delivery of callbacks already posted to Tk."""

    def __init__(self, runner: asyncio.Runner) -> None:
        """Hold work and UI callbacks until the test advances each queue."""
        self.runner = runner
        self.work: deque[Callable[[], asyncio.Task[None]]] = deque()
        self.callbacks: deque[Callable[[], None]] = deque()
        self.cancellations = 0

    def post(self, callback: Callable[[], None]) -> None:
        """Queue a callback for later delivery on the test's Tk thread."""
        self.callbacks.append(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        on_done: Callable[[T], None],
        on_error: Callable[[Exception], None],
    ) -> Callable[[], None]:
        """Enqueue cancellable work and post its result independently."""
        running: asyncio.Task[None] | None = None

        async def execute() -> None:
            """Run one job while keeping its posted callbacks pending."""
            try:
                result = await work()
            except Exception as exc:  # noqa: BLE001 -- forward job errors to the panel

                def report_error(failure: Exception = exc) -> None:
                    """Deliver the worker error on the Tk thread."""
                    on_error(failure)

                self.post(report_error)
            else:
                self.post(lambda: on_done(result))

        def start() -> asyncio.Task[None]:
            """Start a queued job on the local event loop."""
            nonlocal running
            running = asyncio.create_task(execute())
            return running

        def cancel() -> None:
            """Cancel queued or running work and leave already posted callbacks queued."""
            self.cancellations += 1
            if running is not None:
                running.cancel()
            elif start in self.work:
                self.work.remove(start)

        self.work.append(start)
        return cancel

    async def start_next(self) -> asyncio.Task[None]:
        """Start one job without waiting for its server response."""
        return self.work.popleft()()

    async def run_next(self) -> None:
        """Complete one job without delivering its queued Tk callbacks."""
        await self.work.popleft()()

    def deliver(self) -> None:
        """Deliver every queued UI callback on the current thread."""
        while self.callbacks:
            self.callbacks.popleft()()

    def drain(self) -> None:
        """Run queued server work and deliver the resulting UI callbacks."""
        self.deliver()
        while self.work:
            self.runner.run(self.run_next())
            self.deliver()


@dataclass
class Host:
    """Test-local host with observable selection publication and expiration."""

    jobs: Jobs
    session: Session
    selection: SelectionLike = field(default_factory=Selection)
    expirations: int = 0

    def current(self) -> SelectionLike:
        """Return the host's current shared selection."""
        return self.selection

    def select(self, value: SelectionLike) -> None:
        """Record a shared selection update."""
        self.selection = value

    def expire(self) -> None:
        """Record the panel's notification to expire the active shell session."""
        self.expirations += 1


@contextmanager
def mounted(root: tk.Tk, api: Api, name: str = "first") -> Iterator[tuple[ClinicalPanel, Host]]:
    """Mount the production panel and ensure real Tk widgets are released."""
    host = Host(Jobs(api.runner), Session(api.transport(name), api.clinic.identity.actors[name]))
    panel = ClinicalPanel(root, host, confirm=lambda title, message: True)
    try:
        yield panel, host
    finally:
        panel.close()
        host.jobs.deliver()
