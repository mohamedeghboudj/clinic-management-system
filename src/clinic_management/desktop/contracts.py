"""Session-scoped desktop ports shared by independently developed feature panels."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from tkinter import Misc
from typing import Protocol
from uuid import UUID

from aiohttp import ClientSession

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.access.principal import Principal


@dataclass(frozen=True, slots=True)
class Selection:
    """Keep only the current workstation's references, never authorization or cached records."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ActiveSession:
    """Bind the verified identity and HTTP client to one login lifetime."""

    principal: Principal
    client: VisitClient
    epoch: int


class Jobs(Protocol):
    """Schedule work on the worker and dispatch results on Tk."""

    def post(self, callback: Callable[[], None]) -> None:
        """Queue a main-thread action."""

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Run a factory and return a cancellation callback that suppresses pending delivery."""
        ...


class LoginPort(Protocol):
    """Allow only the login panel to start an authenticated session."""

    jobs: Jobs

    def activate(self, principal: Principal, client: VisitClient) -> None:
        """Bind a verified staff account to a fresh epoch."""

    def clear(self) -> None:
        """Discard the active workspace, even when invoked repeatedly."""


class Host(Protocol):
    """Expose the active epoch and immutable selection to feature panels."""

    jobs: Jobs
    session: ActiveSession

    def current(self) -> Selection:
        """Read the complete selection."""
        ...

    def select(self, value: Selection) -> None:
        """Request a change of context on the Tk thread."""

    def expire(self) -> None:
        """Immediately hide data and require a fresh login."""


class Panel(Protocol):
    """Lifecycle of a single feature inside a shell-owned container."""

    def show(self, value: Selection) -> None:
        """Present the active selection without issuing commands."""

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refetch authorized data, using None for full reconciliation."""

    def close(self) -> None:
        """Cancel work and clear sensitive fields idempotently."""


class LoginPanel(Protocol):
    """Retain the login adapter for explicit sign-out."""

    def sign_out(self) -> None:
        """Forget local credentials and sign out through the identity adapter."""

    def close(self) -> None:
        """Release login resources."""


type PanelFactory = Callable[[Misc, Host], Panel]
type LoginFactory = Callable[[Misc, LoginPort, ClientSession, Mapping[str, str]], LoginPanel]
