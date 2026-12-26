"""Deterministic test stubs and headless Tk harness for M2 desktop panel suites."""

from __future__ import annotations

import asyncio
import tkinter as tk
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession

from clinic_management.application.contracts.people import PatientSummary
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.auth import DesktopAuthTokens
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.presenters.auth import AuthPresenter
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import AuthenticationError, PermissionDeniedError
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    SECRETARY_ACCOUNT_ID,
    SECRETARY_MEMBERSHIP_ID,
    SECRETARY_STAFF_ID,
)


@dataclass(frozen=True, slots=True)
class StubSelection:
    """Test-local mirror of M1's frozen Selection dataclass."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class StubActiveSession:
    """Test-local mirror of M1's ActiveSession dataclass."""

    principal: Principal
    client: VisitClient
    epoch: int


@dataclass
class _Ticket:
    """Represent cancellable work including an already queued callback."""

    cancelled: bool = False

    def cancel(self) -> None:
        """Mark pending work and delivery suppressed."""
        self.cancelled = True


class StubJobs:
    """Split worker execution from UI delivery to reproduce callback races."""

    def __init__(self) -> None:
        """Initialize empty worker and Tk callback queues."""
        self.work: list[Callable[[], None]] = []
        self.posted: list[Callable[[], None]] = []
        self.cancelled_count = 0

    def post(self, callback: Callable[[], None]) -> None:
        """Queue a callback for later delivery on the UI thread."""
        self.posted.append(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Defer execution until complete() and delivery until drain()."""
        ticket = _Ticket()

        def execute() -> None:
            """Execute coroutine and enqueue mapped outcome."""
            if ticket.cancelled:
                return
            try:
                result = asyncio.run(work())
            except PermissionDeniedError:
                self.post(lambda: None if ticket.cancelled else failed("ACCESS_DENIED"))
            except AuthenticationError:
                self.post(lambda: None if ticket.cancelled else failed("UNAUTHENTICATED"))
            except Exception:  # noqa: BLE001
                self.post(lambda: None if ticket.cancelled else failed("UNAVAILABLE"))
            else:
                self.post(lambda: None if ticket.cancelled else done(result))

        def cancel() -> None:
            """Cancel work or pending UI callback."""
            self.cancelled_count += 1
            ticket.cancel()

        self.work.append(execute)
        return cancel

    def complete(self, index: int = 0) -> None:
        """Run one queued worker task."""
        self.work.pop(index)()

    def drain(self) -> None:
        """Deliver all posted UI callbacks."""
        while self.posted:
            self.posted.pop(0)()

    def run_all(self) -> None:
        """Complete all queued worker tasks and drain UI callbacks."""
        while self.work:
            self.complete(0)
            self.drain()


def make_stub_session(
    *,
    epoch: int = 1,
    clinic_id: UUID = CLINIC_A_ID,
    role: Role = Role.SECRETARY,
    account_id: UUID = SECRETARY_ACCOUNT_ID,
) -> StubActiveSession:
    """Create a synthetic staff session bound to an inspectable VisitClient."""
    principal = Principal(
        account_id=account_id,
        clinic_id=clinic_id,
        membership_id=SECRETARY_MEMBERSHIP_ID,
        staff_id=SECRETARY_STAFF_ID,
        patient_id=None,
        roles=frozenset({role}),
        auth_version=1,
    )
    client = VisitClient(
        DesktopSettings(
            api_base_url="https://clinic.invalid/api/v1",
            request_timeout_seconds=5.0,
            locale="en",
        ),
        MagicMock(spec=ClientSession),
        lambda: "synthetic-token",
        clinic_id,
    )
    return StubActiveSession(principal, client, epoch)


class StubLoginPort:
    """Capture activation and clear transitions for StaffLoginPanel tests."""

    def __init__(self) -> None:
        """Start signed out at epoch 0."""
        self.jobs = StubJobs()
        self.active: StubActiveSession | None = None
        self.epoch = 0
        self.clear_calls = 0

    def activate(self, principal: Principal, client: VisitClient) -> None:
        """Activate a verified staff session at a strictly increasing epoch."""
        self.clear()
        if principal.clinic_id != client.clinic_id or principal.staff_id is None:
            raise ValueError("Invalid clinic or staff context")
        self.epoch += 1
        self.active = StubActiveSession(principal, client, self.epoch)

    def clear(self) -> None:
        """Discard the active session immediately."""
        self.clear_calls += 1
        self.active = None


class StubHost:
    """Fake Host recording selection changes and expiration without a display."""

    def __init__(self, session: StubActiveSession | None = None) -> None:
        """Initialize with a synthetic staff session and empty Selection."""
        self.session = session or make_stub_session()
        self.jobs = StubJobs()
        self.value = StubSelection()
        self.expired = False
        self.selected_history: list[StubSelection] = []

    def current(self) -> StubSelection:
        """Return the current Selection."""
        return self.value

    def select(self, value: StubSelection) -> None:
        """Record a non-expired Selection transition."""
        if not self.expired:
            self.value = value
            self.selected_history.append(value)

    def expire(self) -> None:
        """Mark the session expired and wipe current Selection."""
        self.expired = True
        self.value = StubSelection()


class FakeStringVar:
    """Minimal headless replacement for tk.StringVar."""

    def __init__(self, master: object = None, value: str = "") -> None:
        """Store initial string value."""
        self.master = master
        self._value = value

    def get(self) -> str:
        """Return stored string."""
        return self._value

    def set(self, value: str) -> None:
        """Update stored string."""
        self._value = value


class FakeWidget:
    """Minimal headless replacement for ttk widgets."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        """Track configuration, bindings, and visibility."""
        self.kwargs = dict(_kwargs)
        self.bindings: dict[str, Callable[..., object]] = {}
        self.destroyed = False
        self.visible = True

    def grid(self, *_args: object, **_kwargs: object) -> None:
        """Mark widget gridded."""
        self.visible = True

    def grid_remove(self) -> None:
        """Mark widget hidden."""
        self.visible = False

    def columnconfigure(self, *_args: object, **_kwargs: object) -> None:
        """No-op layout weight."""

    def rowconfigure(self, *_args: object, **_kwargs: object) -> None:
        """No-op layout weight."""

    def bind(self, sequence: str, func: Callable[..., object]) -> None:
        """Record event binding."""
        self.bindings[sequence] = func

    def configure(self, **kwargs: object) -> None:
        """Store updated widget configuration."""
        self.kwargs.update(kwargs)

    def yview(self, *_args: object) -> None:
        """No-op scroll callback."""

    def set(self, *_args: object) -> None:
        """No-op scrollbar set callback."""

    def destroy(self) -> None:
        """Mark widget destroyed."""
        self.destroyed = True


class FakeListbox(FakeWidget):
    """Minimal headless replacement for tk.Listbox supporting items and selection."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        """Initialize empty item list and empty selection."""
        super().__init__(*_args, **_kwargs)
        self.items: list[str] = []
        self._selection: tuple[int, ...] = ()

    def delete(self, _start: int, _end: object) -> None:
        """Clear all list items and selection."""
        self.items.clear()
        self._selection = ()

    def insert(self, _index: object, text: str) -> None:
        """Append one item string."""
        self.items.append(text)

    def selection_clear(self, _start: int, _end: object) -> None:
        """Clear selected index."""
        self._selection = ()

    def selection_set(self, index: int) -> None:
        """Select a row index for headless tests."""
        self._selection = (index,)

    def curselection(self) -> tuple[int, ...]:
        """Return currently selected indices."""
        return self._selection


class _FakeTkModule:
    """Fake tk namespace usable on headless CI runners without a display."""

    StringVar = FakeStringVar
    Listbox = FakeListbox
    TclError = tk.TclError
    Misc = FakeWidget


class _FakeTtkModule:
    """Fake ttk namespace usable on headless CI runners without a display."""

    Frame = FakeWidget
    LabelFrame = FakeWidget
    Label = FakeWidget
    Entry = FakeWidget
    Button = FakeWidget
    Scrollbar = FakeWidget


@contextmanager
def headless_tk_patch() -> Iterator[tk.Misc]:
    """Patch auth and patient panel Tk modules so tests run identically on Ubuntu/Windows."""
    from clinic_management.desktop.panels import _patients_helpers, auth, patients

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(auth, "tk", _FakeTkModule)
        mp.setattr(auth, "ttk", _FakeTtkModule)
        mp.setattr(patients, "tk", _FakeTkModule)
        mp.setattr(_patients_helpers, "tk", _FakeTkModule)
        mp.setattr(_patients_helpers, "ttk", _FakeTtkModule)
        yield cast("tk.Misc", FakeWidget())


def make_patient_summary(
    *,
    patient_id: UUID | None = None,
    number: str = "PAT-0001",
    name: str = "Yasmine Haddad",
    phone: str | None = "+213555010101",
    version: int = 0,
) -> PatientSummary:
    """Create a synthetic PatientSummary fixture."""
    return PatientSummary(
        patient_id=patient_id or uuid4(),
        patient_number=number,
        display_name=name,
        phone=phone,
        version=version,
    )


PUBLIC_TEST_SETTINGS: dict[str, str] = {
    "API_BASE_URL": "https://clinic.invalid/api/v1",
    "REQUEST_TIMEOUT_SECONDS": "5",
    "LOCALE": "en",
    "ALLOW_INSECURE_LOCALHOST": "false",
    "SUPABASE_URL": "https://auth.clinic.invalid",
    "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_synthetic",
    "CLINIC_ID": str(CLINIC_A_ID),
}


def me_payload(
    *, clinic_id: UUID = CLINIC_A_ID, staff_id: UUID | None = SECRETARY_STAFF_ID
) -> dict[str, object]:
    """Build a synthetic /api/v1/me response dictionary."""
    return {
        "account_id": str(SECRETARY_ACCOUNT_ID),
        "clinic_id": str(clinic_id),
        "membership_id": str(SECRETARY_MEMBERSHIP_ID),
        "staff_id": str(staff_id) if staff_id is not None else None,
        "patient_id": None,
        "roles": ["SECRETARY"],
        "auth_version": 1,
    }


def make_auth_presenter(
    *,
    clinic_id: UUID,
    auth_client: MagicMock,
    visit_client: MagicMock,
) -> AuthPresenter:
    """Create an AuthPresenter bound to mocked auth and API transports."""
    visit_client.clinic_id = clinic_id
    visit_client.settings = DesktopSettings(
        api_base_url="https://clinic.invalid/api/v1",
        request_timeout_seconds=5.0,
        locale="en",
    )
    return AuthPresenter(auth_client=auth_client, visit_client=visit_client)


def mock_auth_and_visit(*, clinic_id: UUID = CLINIC_A_ID) -> tuple[MagicMock, MagicMock]:
    """Create standard mocked SupabaseAuthClient and VisitClient instances."""
    auth_client = MagicMock()
    auth_client.sign_in = AsyncMock(
        return_value=DesktopAuthTokens(access_token="tok-1", refresh_token="ref-1", expires_in=3600)
    )
    auth_client.refresh = AsyncMock(
        return_value=DesktopAuthTokens(access_token="tok-2", refresh_token="ref-2", expires_in=3600)
    )
    auth_client.sign_out = AsyncMock()
    visit_client = MagicMock(spec=VisitClient)
    visit_client.clinic_id = clinic_id
    visit_client.request = AsyncMock(return_value=me_payload(clinic_id=clinic_id))
    return auth_client, visit_client


def active_epoch(port: StubLoginPort) -> int | None:
    """Return active session epoch without triggering mypy attribute narrowing."""
    return port.active.epoch if port.active is not None else None
