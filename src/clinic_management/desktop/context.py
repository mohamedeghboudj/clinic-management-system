"""Selection rules and lifetime checks independent of the widget toolkit."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import replace
from typing import Protocol, runtime_checkable
from uuid import UUID

from clinic_management.desktop.contracts import ActiveSession, Jobs, Selection

type Cancel = Callable[[], None]
_origin: ContextVar[int | None] = ContextVar("selection_generation", default=None)


@runtime_checkable
class NavigationGuard(Protocol):
    """Optional hook for a panel with unsaved input, invoked before the host changes."""

    def can_leave(self, target: Selection) -> bool:
        """Return false to retain the entire current selection and panel."""
        ...


def transition(old: Selection, new: Selection) -> Selection:
    """Clear carried references and reject structurally inconsistent combinations."""
    ids = (
        new.patient_id,
        new.appointment_id,
        new.consultation_id,
        new.invoice_id,
        *new.service_ids,
    )
    if any(i is not None and (not isinstance(i, UUID) or not i.int) for i in ids):
        raise ValueError("Invalid identifier")
    if type(new.service_ids) is not tuple or len(set(new.service_ids)) != len(new.service_ids):
        raise ValueError("Invalid services")
    if (
        new.patient_id != old.patient_id
        and old.patient_id is not None
        and new.patient_id is not None
    ):
        return Selection(patient_id=new.patient_id)
    if new.appointment_id != old.appointment_id and old.appointment_id and new.patient_id:
        new = Selection(new.patient_id, new.appointment_id)
    if old.consultation_id and new.consultation_id != old.consultation_id and new.patient_id:
        new = replace(new, service_ids=(), invoice_id=None)
    if new.service_ids != old.service_ids and new.invoice_id == old.invoice_id:
        new = replace(new, invoice_id=None)
    if (new.appointment_id or new.consultation_id) and not new.patient_id:
        raise ValueError("Select a patient first")
    if new.service_ids and not new.consultation_id:
        raise ValueError("Select a consultation first")
    return new


class ScopedJobs:
    """Suppress both posted presenter updates and completion callbacks after navigation."""

    def __init__(self, parent: Jobs) -> None:
        """Create an independent dispatch generation for a session."""
        self.parent = parent
        self.generation = 0
        self.closed = False
        self.pending: set[Cancel] = set()

    def post(self, callback: Callable[[], None]) -> None:
        """Carry the original visit generation through worker-side presenter posts."""
        generation = _origin.get()
        if generation is None:
            generation = self.generation

        def deliver() -> None:
            """Check validity on Tk, immediately before rendering."""
            if not self.closed and generation == self.generation:
                callback()

        self.parent.post(deliver)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Cancel:
        """Associate worker and Tk delivery with the generation at submission."""
        if self.closed:
            return lambda: None
        generation = self.generation

        async def run() -> T:
            """Propagate a visit token even to presenter callbacks inside work."""
            token = _origin.set(generation)
            try:
                return await work()
            finally:
                _origin.reset(token)

        def finish[V](callback: Callable[[V], None], value: V) -> None:
            """Deliver at most once while still in scope."""
            if cancel in self.pending:
                self.pending.remove(cancel)
                callback(value)

        def cancel() -> None:
            """Cancel the local wait only."""
            self.pending.discard(cancel)
            stop()

        self.pending.add(cancel)
        stop = self.parent.submit(
            run, lambda value: finish(done, value), lambda code: finish(failed, code)
        )
        return cancel

    def reset(self, *, close: bool = False) -> None:
        """Invalidate callbacks before cancelling the underlying waits."""
        self.generation += 1
        self.closed |= close
        for cancel in tuple(self.pending):
            cancel()


class SessionHost:
    """Keep each panel bound to one verified session for its entire lifetime."""

    def __init__(
        self,
        session: ActiveSession,
        jobs: ScopedJobs,
        select: Callable[[Selection], None],
        expire: Cancel,
    ) -> None:
        """Bind a fresh host without copying a prior session's selection."""
        self.session = session
        self.jobs: Jobs = jobs
        self.value = Selection()
        self._select = select
        self._expire = expire
        self.active = True

    def current(self) -> Selection:
        """Return an immutable set of references."""
        return self.value

    def select(self, value: Selection) -> None:
        """Send a navigation request only if still signed in."""
        if self.active:
            self._select(transition(self.value, value))

    def expire(self) -> None:
        """Ignore late expiry callbacks from an old login."""
        if self.active:
            self._expire()
