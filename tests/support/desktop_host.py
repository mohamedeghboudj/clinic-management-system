"""Network-free host and deterministic queues for the desktop panel suites."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from unittest.mock import MagicMock
from uuid import uuid4

from aiohttp import ClientSession

from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.contracts import ActiveSession, Jobs, Selection
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal


@dataclass
class _Ticket:
    """Represent cancelable work including an already queued callback."""

    cancelled: bool = False

    def cancel(self) -> None:
        """Suppress pending work or delivery."""
        self.cancelled = True


class FakeJobs:
    """Split worker execution from UI delivery to reproduce races without threads."""

    def __init__(self) -> None:
        """Start with no queued work."""
        self.work: list[Callable[[], None]] = []
        self.posted: list[Callable[[], None]] = []

    def post(self, callback: Callable[[], None]) -> None:
        """Enqueue an action until drain is called."""
        self.posted.append(callback)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Defer a worker task until complete is called."""
        ticket = _Ticket()

        def execute() -> None:
            """Simulate the worker completing before the next Tk poll."""
            if ticket.cancelled:
                return
            try:
                result = asyncio.run(work())
            except Exception:  # noqa: BLE001
                self.post(lambda: None if ticket.cancelled else failed("UNAVAILABLE"))
            else:
                self.post(lambda: None if ticket.cancelled else done(result))

        self.work.append(execute)
        return ticket.cancel

    def complete(self, index: int = 0) -> None:
        """Finish one worker task, allowing completions in reverse order."""
        self.work.pop(index)()

    def drain(self) -> None:
        """Deliver all posted callbacks."""
        while self.posted:
            self.posted.pop(0)()


def synthetic_session(epoch: int = 1, role: Role = Role.DOCTOR) -> ActiveSession:
    """Create a synthetic staff member and an inspectable fake aiohttp transport."""
    principal = Principal(
        account_id=uuid4(),
        clinic_id=uuid4(),
        membership_id=uuid4(),
        staff_id=uuid4(),
        patient_id=None,
        roles=frozenset({role}),
        auth_version=1,
    )
    client = VisitClient(
        DesktopSettings(
            api_base_url="https://clinic.invalid/api/v1", request_timeout_seconds=5, locale="en"
        ),
        MagicMock(spec=ClientSession),
        lambda: "synthetic",
        principal.clinic_id,
    )
    return ActiveSession(principal, client, epoch)


class FakeHost:
    """Record the selection and expiry without opening a display."""

    def __init__(self, session: ActiveSession | None = None) -> None:
        """Bind a fake staff session and an empty selection."""
        self.session = session or synthetic_session()
        self.jobs: Jobs = FakeJobs()
        self.value = Selection()
        self.expired = False

    def current(self) -> Selection:
        """Return the latest published selection."""
        return self.value

    def select(self, value: Selection) -> None:
        """Record a panel's proposed selection unchanged for assertions."""
        if not self.expired:
            self.value = value

    def expire(self) -> None:
        """Drop the current references."""
        self.expired = True
        self.value = Selection()


class FakeLoginPort:
    """Capture activation transitions for login adapter tests."""

    def __init__(self) -> None:
        """Start signed out."""
        self.jobs: Jobs = FakeJobs()
        self.active: ActiveSession | None = None
        self.epoch = 0

    def activate(self, principal: Principal, client: VisitClient) -> None:
        """Reject clinic mismatches and allocate a new epoch."""
        self.clear()
        if principal.clinic_id != client.clinic_id or principal.staff_id is None:
            raise ValueError("Invalid staff context")
        self.epoch += 1
        self.active = ActiveSession(principal, client, self.epoch)

    def clear(self) -> None:
        """Reset the port without reusing the last epoch."""
        self.active = None
