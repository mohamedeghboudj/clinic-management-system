"""Test-local host, jobs, Tk fakes and transport for the Sprint 3 cashier."""

from __future__ import annotations

import asyncio
import json
import tkinter as tk
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from importlib.util import find_spec
from threading import get_ident
from types import SimpleNamespace, TracebackType
from typing import TYPE_CHECKING, Self, cast
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from aiohttp import ClientConnectionError, ClientResponseError, ClientSession

from clinic_management.api.billing import ApiResponse, BillingApi
from clinic_management.application.billing.visibility import BillingVisibility
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.contracts.visit import CommandReceipt, ServiceSnapshot
from clinic_management.application.retry import RetryPolicy
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.panels import _cashier_form
from clinic_management.desktop.panels.billing import CashierPanel, mount
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
)
from tests.support.billing_fixtures import CLINIC_ID, CONSULTATION_ID, FIXED_TIME, PATIENT_ID, money
from tests.support.billing_workflow import WorkflowFactory, WorkflowState
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.unit.application.test_billing_workflow import principal
from tests.unit.desktop.cashier_references import ReferenceResponses, workstation_policy

if TYPE_CHECKING:
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        Jobs as DesktopJobs,
    )

SERVICES = (UUID(int=40), UUID(int=41))
DUE = "2027-01-20"


if TYPE_CHECKING or find_spec("clinic_management.desktop.contracts") is not None:
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        ActiveSession,
    )
    from clinic_management.desktop.contracts import (
        Selection as Selection,
    )
else:
    # Standalone #71 still needs its test doubles until the shared types land.
    @dataclass(frozen=True, slots=True)
    class Selection:
        """Supply the standalone test selection while the shell dependency is absent."""

        patient_id: UUID | None = None
        appointment_id: UUID | None = None
        consultation_id: UUID | None = None
        service_ids: tuple[UUID, ...] = ()
        invoice_id: UUID | None = None

    @dataclass(frozen=True, slots=True)
    class ActiveSession:
        """Supply the standalone test login while the shell dependency is absent."""

        principal: Principal
        client: VisitClient
        epoch: int


VISIT = Selection(patient_id=PATIENT_ID, consultation_id=CONSULTATION_ID, service_ids=SERVICES)


def Session(principal: Principal, client: VisitClient, epoch: int = 1) -> ActiveSession:
    """Keep the independent suite's session factory with a default synthetic epoch."""
    return ActiveSession(principal, client, epoch)


def _safe_worker_code(error: BaseException) -> str:
    """Match the runtime's safe worker error categories."""
    if isinstance(error, PermissionDeniedError):
        return "ACCESS_DENIED"
    if isinstance(error, AuthenticationError) or (
        isinstance(error, ClientResponseError) and error.status in (401, 403)
    ):
        return "UNAUTHENTICATED"
    return "UNAVAILABLE"


@dataclass
class Job:
    """Expose separate worker completion and UI delivery for race tests."""

    run: Callable[[], Callable[[], None]]
    cancelled: bool = False

    def cancel(self) -> None:
        """Mark queued work as cancelled."""
        self.cancelled = True


class Jobs:
    """Exercise the documented jobs semantics using a deterministic test queue."""

    def __init__(self) -> None:
        """Initialize an empty queue belonging to the test UI thread."""
        self.waiting: list[Job] = []
        self.posted: deque[Callable[[], None]] = deque()
        self.ui_thread = get_ident()

    def post(self, callback: Callable[[], None]) -> None:
        """Queue a callback for delivery on the owning UI thread."""
        self.posted.append(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Run work off-thread and return a separately delivered UI callback."""

        async def execute() -> T:
            """Construct and await the workplace coroutine off the UI thread."""
            assert get_ident() != self.ui_thread
            return await work()

        def run() -> Callable[[], None]:
            """Wait for the synthetic worker, leaving completion on the UI thread."""
            with ThreadPoolExecutor(max_workers=1) as worker:
                task = worker.submit(asyncio.run, execute())
                if error := task.exception():
                    code = _safe_worker_code(error)
                    return lambda: failed(code)
                value = task.result()
                return lambda: done(value)

        job = Job(run)
        self.waiting.append(job)
        return job.cancel

    def drain(self) -> None:
        """Deliver queued completions on the thread that owns the fake GUI."""
        assert get_ident() == self.ui_thread
        while self.posted or self.waiting:
            if self.posted:
                self.posted.popleft()()
            else:
                self.complete()

    def complete(self) -> None:
        """Run one worker task and queue delivery subject to cancellation."""
        job = self.waiting.pop(0)
        if not job.cancelled:
            deliver = job.run()
            self.post(lambda: None if job.cancelled else deliver())


class _HostAdapter:
    """Expose the active session and public jobs port over the test controls."""

    def __init__(self, fake: Host, session: ActiveSession) -> None:
        """Bind the adapter to one synthetic login."""
        self._fake = fake
        self.session = session
        self.jobs: DesktopJobs = fake.jobs

    def current(self) -> Selection:
        """Read the test host's current immutable selection."""
        return self._fake.current()

    def select(self, value: Selection) -> None:
        """Publish the new selection through the test host."""
        self._fake.select(value)

    def expire(self) -> None:
        """Close the synthetic session through the test host."""
        self._fake.expire()


class Host:
    """Hold one replaceable selection and manage the test panel lifecycle."""

    def __init__(self, session: ActiveSession, selection: Selection) -> None:
        """Initialize a synthetic active user and deterministic jobs."""
        self.jobs = Jobs()
        self.adapter = _HostAdapter(self, session)
        self.selected = selection
        self.panel: CashierPanel | None = None
        self.expirations = 0
        self.signed_out = False

    def current(self) -> Selection:
        """Return the current immutable selection."""
        return self.selected

    def select(self, value: Selection) -> None:
        """Propagate a real selection change to the mounted cashier."""
        if not self.signed_out and value != self.selected:
            self.selected = value
            if self.panel is not None:
                self.panel.show(value)

    def expire(self) -> None:
        """Invalidate the session when the panel receives a 401."""
        self.expirations += 1
        self.sign_out()

    def sign_out(self) -> None:
        """Forget the session and selection and close the mounted panel."""
        self.signed_out = True
        self.selected = Selection()
        panel, self.panel = self.panel, None
        if panel is not None:
            panel.close()
        self.jobs.posted.clear()


class Catalogue:
    """Serve synthetic finalized visit snapshots at mutable catalogue prices."""

    def __init__(self) -> None:
        """Set the two original prices to a total of 1,000 DZD."""
        self.prices = {SERVICES[0]: "700.00", SERVICES[1]: "300.00"}

    def snapshot(
        self, clinic_id: UUID, patient_id: UUID, consultation_id: UUID, service_id: UUID
    ) -> ServiceSnapshot:
        """Enforce the synthetic visit match and return the current service snapshot."""
        if (clinic_id, patient_id, consultation_id) != (CLINIC_ID, PATIENT_ID, CONSULTATION_ID):
            raise NotFoundError(code="NOT_FOUND", message_key="visit.not_found")
        return ServiceSnapshot(
            service_id=service_id,
            description="Synthetic service",
            unit_price=money(self.prices[service_id]),
        )


@dataclass(frozen=True)
class Request:
    """Capture only synthetic wire values needed to assert the original intent."""

    method: str
    path: str
    key: str | None
    version: str | None
    body: object


class Response:
    """Provide the async context and JSON methods used by VisitClient."""

    def __init__(self, response: ApiResponse) -> None:
        """Bind the fake HTTP response to the actual billing API envelope."""
        self.status = response.status
        self.body = response.body

    async def __aenter__(self) -> Self:
        """Enter the fake HTTP response context."""
        return self

    async def __aexit__(
        self,
        _kind: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Exit without keeping an open connection."""

    async def json(self) -> dict[str, object]:
        """Return the HTTP JSON object."""
        return self.body


class Transport:
    """Run real billing routes and work with synthetic transactions, without sockets."""

    def __init__(self, *, permissions: tuple[Permission, ...] | None = None) -> None:
        """Initialize the real workflow behind an in-process HTTP fake."""
        self.state = WorkflowState()
        self.catalogue = Catalogue()
        self.actor: Principal | None = principal()
        self.workstations: dict[str, Principal] = {}
        self.requests: list[Request] = []
        self.worker_threads: set[int] = set()
        self.payment_loss: int | None = None
        self.replay_rejection: int | None = None
        self._lost_payment_key: str | None = None
        self.hide_receipts = False
        self.deny_receipts = False
        self.bad_receipt: str | None = None
        self.offline_balance = False
        self.ui_thread = get_ident()
        ids = SequenceIdGenerator(tuple(UUID(int=value) for value in range(100, 450)))
        access = workstation_policy(
            permissions
            if permissions is not None
            else (
                Permission.BILLING_READ,
                Permission.BILLING_WRITE,
                Permission.PAYMENT_RECORD,
                Permission.PAYMENT_REVERSE,
            )
        )
        self.references = ReferenceResponses(self.state, access)
        self.transactions = WorkflowFactory(self.state, self.catalogue)
        self.visibility = BillingVisibility(self.transactions, access)
        self.api = BillingApi(
            BillingWorkflowService(self.transactions, access, FrozenClock(current=FIXED_TIME), ids),
            self,
            ids,
        )

    def command_status(self, actor: Principal, key: UUID) -> CommandReceipt | None:
        """Look up only the original actor's visible command receipt."""
        row = self.state.receipts.get((actor.clinic_id, actor.account_id, key))
        if row is None or self.hide_receipts:
            return None
        receipt = row.receipt
        if not self.visibility.is_visible(actor, receipt.operation, receipt.resource_id):
            return None
        if self.bad_receipt is not None:
            return replace(receipt, operation=self.bad_receipt)
        return receipt

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        data: bytes | None,
        params: dict[str, str],
        **_: object,
    ) -> Response:
        """Dispatch normal HTTP and simulate a lost response just after payment commit."""
        assert get_ident() != self.ui_thread
        self.worker_threads.add(get_ident())
        path = urlsplit(url).path
        actor = self.workstations.get(headers["Authorization"], self.actor)
        if method == "GET" and path.endswith(("/payments", "/billing-context")):
            return Response(self.references.request(actor, path, params))
        body = json.loads(data) if data is not None else None
        self.requests.append(
            Request(method, path, headers.get("Idempotency-Key"), headers.get("If-Match"), body)
        )
        if self.offline_balance and path.endswith("/balance"):
            raise ClientConnectionError("Synthetic balance outage")
        if self.deny_receipts and "/commands/" in path:
            return Response(ApiResponse(403, {}, {}))
        if (
            self.replay_rejection
            and self._lost_payment_key == headers.get("Idempotency-Key")
            and method == "POST"
        ):
            return Response(ApiResponse(self.replay_rejection, {}, {}))
        result = self.api.handle(method, path, principal=actor, headers=headers, body=body)
        if self.payment_loss is not None and result.status == 200 and path.endswith("/payments"):
            status, self.payment_loss = self.payment_loss, None
            self._lost_payment_key = headers.get("Idempotency-Key")
            if status == 0:
                raise ClientConnectionError("Synthetic post-commit response loss")
            return Response(replace(result, status=status, body={}))
        return Response(result)

    def client(
        self, *, clinic_id: UUID = CLINIC_ID, attempts: int = 1, actor: Principal | None = None
    ) -> VisitClient:
        """Wrap the fake HTTP session with the real VisitClient and retry policy."""
        token = "synthetic-cashier"
        if actor is not None:
            token = f"synthetic-workstation-{len(self.workstations) + 1}"
            self.workstations["Bearer " + token] = actor
            clinic_id = actor.clinic_id
        return VisitClient(
            settings=DesktopSettings(
                api_base_url="https://cashier.invalid/api/v1",
                request_timeout_seconds=2,
                locale="en_US",
            ),
            session=cast("ClientSession", self),
            token=lambda: token,
            clinic_id=clinic_id,
            retry=RetryPolicy(max_attempts=attempts, base_delay_seconds=0.001),
        )


class Variable:
    """In-memory stand-in for the test form's StringVar."""

    def __init__(self, **_: object) -> None:
        """Initialize empty display or input text."""
        self.value = ""

    def set(self, value: str) -> None:
        """Set the current string."""
        self.value = value

    def get(self) -> str:
        """Return the current string."""
        return self.value


class Widget:
    """Implement the ttk calls needed to exercise real form bindings headlessly."""

    def __init__(
        self, _parent: object, *, command: Callable[[], None] | None = None, **_: object
    ) -> None:
        """Record the command and teardown state."""
        self.command = command
        self.disabled = False
        self.destroyed = 0

    def pack(self, **_: object) -> None:
        """Accept a pack placement."""

    def grid(self, **_: object) -> None:
        """Accept a grid placement."""

    def grid_remove(self) -> None:
        """Accept temporary removal from the form's grid."""

    def columnconfigure(self, _column: int, **_: object) -> None:
        """Accept grid resize configuration."""

    def configure(self, **_: object) -> None:
        """Accept new selector values."""

    def bind(self, _event: str, _callback: Callable[..., None]) -> None:
        """Accept a selector's Tk callback binding."""

    def state(self, flags: list[str]) -> None:
        """Record whether action dispatch is available."""
        assert not self.destroyed
        self.disabled = "disabled" in flags

    def invoke(self) -> None:
        """Invoke a bound callback through the enabled button entry point."""
        if self.command is not None and not self.disabled:
            self.command()

    def destroy(self) -> None:
        """Record precisely one destruction of the panel container."""
        self.destroyed += 1


def fake_widgets(patch: pytest.MonkeyPatch) -> tk.Misc:
    """Inject the deterministic Tk stand-ins exclusively from the test module."""
    patch.setattr(_cashier_form, "tk", SimpleNamespace(StringVar=Variable))
    patch.setattr(
        _cashier_form,
        "ttk",
        SimpleNamespace(
            **{
                name: Widget
                for name in ("Frame", "Labelframe", "Label", "Entry", "Combobox", "Button")
            }
        ),
    )
    return cast("tk.Misc", object())


def mount_cashier(parent: tk.Misc, host: Host) -> CashierPanel:
    """Mount the production entry point and connect test-local notifications."""
    panel = cast("CashierPanel", mount(parent, host.adapter))
    host.panel = panel
    return panel
