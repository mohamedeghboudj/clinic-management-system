"""Job tracking, origin capture and error formatting for ``ClinicalPanel``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar, Token
from tkinter import messagebox
from typing import Protocol
from uuid import UUID

from clinic_management.desktop.panels._clinical_helpers import (
    DENIED_OR_UNAVAILABLE_CODES,
    ActiveSessionLike,
    JobsLike,
    SelectionLike,
    StatusKind,
)
from clinic_management.desktop.presenters.clinical import ClinicalViewState
from clinic_management.domain.clinical.enums import ConsultationStatus

_JOB_ORIGIN: ContextVar[tuple[int, int] | None] = ContextVar("clinical_job_origin", default=None)
_DRAFT_GUARD: ContextVar[tuple[int, bool] | None] = ContextVar("clinical_draft_guard", default=None)


def bind_job_origin(epoch: int, visit_token: int) -> Token[tuple[int, int] | None]:
    """Capture session epoch and visit token inside an active worker job."""
    return _JOB_ORIGIN.set((epoch, visit_token))


def reset_job_origin(token: Token[tuple[int, int] | None]) -> None:
    """Restore previous job origin token when worker coroutine exits."""
    _JOB_ORIGIN.reset(token)


def current_job_origin() -> tuple[int, int] | None:
    """Return captured ``(epoch, visit_token)`` if executing inside a tracked job."""
    return _JOB_ORIGIN.get()


def _extract_failure_code(error: str | Exception) -> str:
    """Normalize a string error code or typed exception into a safe short status code."""
    if isinstance(error, str):
        return error
    from clinic_management.domain.shared.errors import (
        AuthenticationError,
        NotFoundError,
        PermissionDeniedError,
    )

    if isinstance(error, AuthenticationError):
        return "UNAUTHENTICATED"
    if isinstance(error, PermissionDeniedError):
        return error.code or "PERMISSION_DENIED"
    if isinstance(error, NotFoundError):
        return "NOT_FOUND"
    return str(getattr(error, "code", None) or "UNAVAILABLE")


def format_job_failure(error: str | Exception) -> tuple[str, StatusKind]:
    """Map a safe worker error code or exception to an actionable status message."""
    code = _extract_failure_code(error)
    messages: dict[str, tuple[str, StatusKind]] = {
        "UNAUTHENTICATED": (
            "[Denied] Session expired (UNAUTHENTICATED) — sign in again",
            "error",
        ),
        "ACCESS_DENIED": (
            "[Denied] Access refused (ACCESS_DENIED) — select an authorized visit",
            "error",
        ),
        "PERMISSION_DENIED": (
            "[Denied] Permission refused — select an authorized visit",
            "error",
        ),
        "UNAVAILABLE": (
            "[! Error] Clinic service unavailable — retry or reconnect safely",
            "warning",
        ),
        "DEPENDENCY_UNAVAILABLE": (
            "[! Error] Clinic service unavailable — retry or reconnect safely",
            "warning",
        ),
        "TIMEOUT": (
            "[! Error] Request timed out — verify saved state before retrying",
            "warning",
        ),
    }
    return messages.get(
        code,
        (f"[! Error] Action failed ({code}) — reload before retrying", "error"),
    )


def _detach_view_callbacks(view_frame: object) -> None:
    """Clear view-frame handler references so Tk variables release without cycles."""
    for attr in (
        "_on_save_note",
        "_on_finalize",
        "_on_reload",
        "_on_issue_prescription",
        "_on_amend",
    ):
        if hasattr(view_frame, attr):
            setattr(view_frame, attr, None)


def release_widget_tree(
    timers: list[str],
    root: object,
    filter_entry: object,
    note_text: object,
    buttons: tuple[object, ...],
    view_frame: object,
) -> None:
    """Cancel timers, unbind widget events and detach button/view closures safely."""
    after_cancel = getattr(root, "after_cancel", None)
    if callable(after_cancel):
        for tid in tuple(timers):
            with suppress(Exception):
                after_cancel(tid)
    timers.clear()
    note_seqs = (
        "<KeyRelease>",
        "<ButtonRelease-1>",
        "<FocusOut>",
        "<<Modified>>",
        "<<Paste>>",
        "<<Cut>>",
    )
    for widget, seqs in (
        (root, ("<Control-f>", "<Control-F>", "<Escape>", "<Configure>")),
        (filter_entry, ("<Escape>", "<KeyRelease>")),
        (note_text, note_seqs),
    ):
        unbind = getattr(widget, "unbind", None)
        if callable(unbind):
            for seq in seqs:
                with suppress(Exception):
                    unbind(seq)
    for btn in buttons:
        cfg = getattr(btn, "configure", None)
        if callable(cfg):
            with suppress(Exception):
                cfg(command="")
    _detach_view_callbacks(view_frame)


def same_encounter_selection(state: ClinicalViewState, value: SelectionLike) -> bool:
    """Return True when ``value`` refers to the already-loaded encounter."""
    cons = state.consultation
    cur_cons_id = cons.consultation_id if cons else None
    same_patient = value.patient_id == state.patient_id
    same_appt = value.appointment_id == state.appointment_id
    same_cons = value.consultation_id == cur_cons_id or (
        value.consultation_id is None and cur_cons_id is not None and same_patient and same_appt
    )
    return same_patient and same_appt and same_cons


def should_prompt_before_leave(
    state: ClinicalViewState,
    target: SelectionLike,
    editor_text: str,
    *,
    expired: bool,
) -> bool:
    """Determine whether navigating to ``target`` could discard unsaved draft text."""
    if expired or state.error_code in DENIED_OR_UNAVAILABLE_CODES:
        return False
    cons = state.consultation
    has_draft = state.dirty or (
        cons is not None and cons.status is ConsultationStatus.DRAFT and editor_text != cons.note
    )
    if not has_draft:
        return False
    return not same_encounter_selection(state, target)


def finalize_snapshot(
    state: ClinicalViewState, *, epoch: int, visit_token: int
) -> tuple[int, int, UUID, int, str] | None:
    """Extract immutable finalize guard tuple when a clean ``DRAFT`` exists."""
    cons = state.consultation
    if cons is None or cons.status is not ConsultationStatus.DRAFT or state.stale_conflict:
        return None
    return (epoch, visit_token, cons.consultation_id, cons.version, cons.note)


def finalize_matches_snapshot(
    state: ClinicalViewState,
    obs: tuple[int, int, UUID, int, str],
    *,
    epoch: int,
    visit_token: int,
    editor_text: str,
) -> bool:
    """Verify state, version and editor buffer stayed identical across confirmation."""
    cons = state.consultation
    if cons is None or cons.status is not ConsultationStatus.DRAFT or state.dirty:
        return False
    return (epoch, visit_token, cons.consultation_id, cons.version, editor_text) == obs


class PanelJobTracker:
    """Track cancellable jobs submitted to M1's ``Jobs`` bridge."""

    def __init__(self) -> None:
        """Initialize active job cancellation registry."""
        self._cancels: dict[int, Callable[[], None]] = {}
        self._next_id = 0

    def submit(
        self,
        jobs: JobsLike,
        work: Callable[[], Awaitable[object]],
        on_done: Callable[[object], None],
        on_error: Callable[[str | Exception], None],
    ) -> None:
        """Register and submit async work, unregistering upon completion."""
        self._next_id += 1
        job_id = self._next_id

        def _handle_done(result: object) -> None:
            """Pop tracking slot and forward result."""
            self._cancels.pop(job_id, None)
            on_done(result)

        def _handle_error(code: str | Exception) -> None:
            """Pop tracking slot and forward safe error code."""
            self._cancels.pop(job_id, None)
            on_error(code)

        self._cancels[job_id] = jobs.submit(work, _handle_done, _handle_error)

    def submit_guarded(
        self,
        jobs: JobsLike,
        *,
        epoch: int,
        visit_token: int,
        work: Callable[[], Awaitable[object]],
        on_done: Callable[[object], None],
        on_error: Callable[[str | Exception], None],
        edit_seq: int = 0,
        preserve_draft: bool = False,
    ) -> None:
        """Capture job identity on entry so delayed responses never acquire a new visit."""

        async def _guarded() -> object:
            """Execute coroutine bound to the submission epoch and visit token."""
            token = bind_job_origin(epoch, visit_token)
            draft_tok = _DRAFT_GUARD.set((edit_seq, preserve_draft))
            try:
                return await work()
            finally:
                _DRAFT_GUARD.reset(draft_tok)
                reset_job_origin(token)

        self.submit(jobs, _guarded, on_done, on_error)

    def cancel_all(self) -> None:
        """Cancel all still-pending jobs and clear registry."""
        for cancel in tuple(self._cancels.values()):
            with suppress(Exception):
                cancel()
        self._cancels.clear()


ConfirmCallback = Callable[[str, str], bool]


def default_confirm(title: str, message: str) -> bool:
    """Ask confirmation defaulting focus to the safe negative button."""
    return bool(messagebox.askyesno(title, message, default="no"))


class _ReadHost(Protocol):
    """Read-only host subset needed by viewport and failure dispatchers."""

    @property
    def jobs(self) -> JobsLike:
        """Return job bridge."""

    @property
    def session(self) -> ActiveSessionLike:
        """Return active session."""

    def expire(self) -> None:
        """Expire active session."""


class _GuardedPanelTarget(Protocol):
    """Panel interface consumed by ``EpochGuardedViewPort``."""

    @property
    def epoch(self) -> int:
        """Return session epoch."""

    @property
    def visit_token(self) -> int:
        """Return active visit token."""

    @property
    def closed(self) -> bool:
        """Return whether panel was closed."""

    @property
    def session_expired(self) -> bool:
        """Return whether session expiration locked the panel."""

    @property
    def host(self) -> _ReadHost:
        """Return host."""

    def apply_state(
        self,
        state: ClinicalViewState,
        *,
        expected_epoch: int,
        expected_visit: int,
        expected_edit_seq: int = 0,
        preserve_draft: bool = False,
    ) -> None:
        """Apply state on Tk thread."""


class EpochGuardedViewPort:
    """Marshall presenter updates onto Tk via ``Jobs.post`` with epoch and visit guards."""

    def __init__(self, panel: _GuardedPanelTarget) -> None:
        """Bind adapter to the owning panel."""
        self._panel: _GuardedPanelTarget | None = panel

    def release(self) -> None:
        """Detach the owning panel to break GC cycles on close."""
        self._panel = None

    def is_current(self) -> bool:
        """Check captured job identity against active panel, session epoch and visit token."""
        panel = self._panel
        if (
            panel is None
            or panel.closed
            or panel.session_expired
            or panel.host.session.epoch != panel.epoch
        ):
            return False
        origin = current_job_origin()
        return True if origin is None else origin == (panel.epoch, panel.visit_token)

    def render(self, state: ClinicalViewState) -> None:
        """Schedule widget update on Tk only if epoch and visit remain current."""
        panel = self._panel
        if panel is None or panel.closed or panel.session_expired:
            return
        origin = current_job_origin()
        if origin is not None:
            expected_epoch, expected_visit = origin
            if (
                panel.host.session.epoch != expected_epoch
                or expected_epoch != panel.epoch
                or expected_visit != panel.visit_token
            ):
                return
        else:
            expected_epoch = panel.epoch
            expected_visit = panel.visit_token
        expected_edit_seq, preserve_draft = _DRAFT_GUARD.get() or (0, False)

        def _apply() -> None:
            """Apply state on Tk if panel, epoch and active visit still match."""
            target = self._panel
            if target is not None:
                target.apply_state(
                    state,
                    expected_epoch=expected_epoch,
                    expected_visit=expected_visit,
                    expected_edit_seq=expected_edit_seq,
                    preserve_draft=preserve_draft,
                )

        panel.host.jobs.post(_apply)


def run_panel_failure(
    panel: _FailureTarget, error: str | Exception, *, exp_epoch: int, exp_visit: int
) -> None:
    """Apply safe worker failure code to presenter, widgets and host expiry."""
    if (
        panel.closed
        or panel.session_expired
        or panel.host.session.epoch != exp_epoch
        or exp_epoch != panel.epoch
    ):
        return
    code = _extract_failure_code(error)
    if code == "UNAUTHENTICATED":
        if panel.mark_expired():
            panel.sync_panel_view(None, clear=True, reset=("auth.expired", "UNAUTHENTICATED"))
            panel.host.expire()
    elif panel.visit_token != exp_visit:
        return
    elif code in DENIED_OR_UNAVAILABLE_CODES:
        panel.sync_panel_view(None, clear=True, reset=("clinical.denied", code))
    text, kind = format_job_failure(code)
    panel.sync_panel_view(None, clear=False, status=(text, kind))


class _FailureTarget(Protocol):
    """Panel subset updated by ``run_panel_failure`` and ``apply_panel_state``."""

    @property
    def epoch(self) -> int:
        """Return session epoch."""
        ...

    @property
    def visit_token(self) -> int:
        """Return active visit token."""
        ...

    @property
    def closed(self) -> bool:
        """Return whether panel is closed."""
        ...

    @property
    def host(self) -> _ReadHost:
        """Return active host."""
        ...

    def mark_expired(self) -> bool:
        """Record first expiration on Tk; return True only on first transition."""
        ...

    @property
    def session_expired(self) -> bool:
        """Return whether session expiration locked the panel."""
        ...

    @property
    def note_edit_seq(self) -> int:
        """Return monotonic Tk editor mutation count."""
        ...

    @property
    def state(self) -> ClinicalViewState:
        """Return latest presenter view state."""
        ...

    def preserve_local_draft(self, next_state: ClinicalViewState) -> ClinicalViewState:
        """Merge newer Tk draft onto ``next_state`` and update presenter state."""
        ...

    def sync_panel_view(
        self,
        state: ClinicalViewState | None,
        *,
        clear: bool,
        reset: tuple[str, str] | None = None,
        status: tuple[str, StatusKind] | None = None,
    ) -> None:
        """Update presenter/widgets, chrome and filters on the Tk thread."""
        ...


def apply_panel_state(
    panel: _FailureTarget,
    state: ClinicalViewState,
    *,
    expected_epoch: int,
    expected_visit: int,
    expected_edit_seq: int = 0,
    preserve_draft: bool = False,
) -> None:
    """Update Tk widgets when epoch and visit match; expire at most once on 401."""
    if (
        panel.closed
        or panel.session_expired
        or panel.host.session.epoch != expected_epoch
        or expected_epoch != panel.epoch
    ):
        return
    if state.error_code == "UNAUTHENTICATED":
        if panel.mark_expired():
            panel.sync_panel_view(state, clear=True)
            panel.host.expire()
        return
    if panel.visit_token != expected_visit:
        return
    next_state = state
    if (
        preserve_draft
        and panel.state.dirty
        and panel.note_edit_seq != expected_edit_seq
        and state.error_code not in DENIED_OR_UNAVAILABLE_CODES
    ):
        next_state = panel.preserve_local_draft(state)
    panel.sync_panel_view(next_state, clear=next_state.error_code in DENIED_OR_UNAVAILABLE_CODES)
