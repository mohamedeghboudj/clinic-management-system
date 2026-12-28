"""Shared styles, validation, formatting and structural protocols for ``ClinicalPanel``."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from tkinter import ttk
from typing import Literal, Protocol, cast
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.visit import ChangeHint, ServiceSnapshot
from clinic_management.desktop.clients.clinical import JsonTransport
from clinic_management.desktop.presenters.clinical import ClinicalViewState
from clinic_management.desktop.views.clinical import format_service_line
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.shared.errors import ValidationError

BASE_UNIT = 8
PANEL_PADDING = 16
SECTION_GAP = 24

COLOR_SURFACE = "#FFFFFF"
COLOR_BACKGROUND = "#F4F7FA"
COLOR_TEXT = "#142C3B"
COLOR_SECONDARY = "#42586A"
COLOR_PRIMARY = "#075E65"
COLOR_ON_PRIMARY = "#FFFFFF"
COLOR_ERROR = "#94241D"
COLOR_WARNING = "#754500"

StatusKind = Literal["info", "success", "warning", "error"]


class _SelectionBuilder(Protocol):
    """Callable protocol matching M1's frozen ``Selection`` constructor."""

    def __call__(
        self,
        *,
        patient_id: UUID | None = None,
        appointment_id: UUID | None = None,
        consultation_id: UUID | None = None,
        service_ids: tuple[UUID, ...] = (),
        invoice_id: UUID | None = None,
    ) -> SelectionLike:
        """Build a replacement selection instance."""
        ...


class SelectionLike(Protocol):
    """Structural match for M1's immutable desktop ``Selection`` state."""

    @property
    def patient_id(self) -> UUID | None:
        """Return currently selected patient ID."""
        ...

    @property
    def appointment_id(self) -> UUID | None:
        """Return currently selected appointment ID."""
        ...

    @property
    def consultation_id(self) -> UUID | None:
        """Return currently selected consultation ID."""
        ...

    @property
    def service_ids(self) -> tuple[UUID, ...]:
        """Return confirmed billable service IDs."""
        ...

    @property
    def invoice_id(self) -> UUID | None:
        """Return currently selected invoice ID."""
        ...


class ActiveSessionLike(Protocol):
    """Structural match for M1's authenticated desktop ``ActiveSession``."""

    @property
    def principal(self) -> Principal:
        """Return server-verified staff principal."""
        ...

    @property
    def client(self) -> JsonTransport:
        """Return clinic-scoped ``VisitClient`` transport."""
        ...

    @property
    def epoch(self) -> int:
        """Return monotonically increasing session activation epoch."""
        ...


class JobsLike(Protocol):
    """Structural match for M1's Tk/asyncio bridge ``Jobs``."""

    def post(self, callback: Callable[[], None]) -> None:
        """Enqueue a callback for execution on the Tk main thread."""
        ...

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str | Exception], None],
        /,
    ) -> Callable[[], None]:
        """Schedule async work off the Tk thread and return a cancel callable."""
        ...


class HostLike[SelT: SelectionLike](Protocol):
    """Structural match for M1's shared desktop ``Host`` interface."""

    @property
    def jobs(self) -> JobsLike:
        """Return Tk/asyncio job bridge."""
        ...

    @property
    def session(self) -> ActiveSessionLike:
        """Return active verified session and epoch."""
        ...

    def current(self) -> SelT:
        """Return current shared desktop selection."""
        ...

    def select(self, value: SelT) -> None:
        """Replace shared desktop selection on the Tk thread."""
        ...

    def expire(self) -> None:
        """Notify shell that staff authorization expired."""
        ...


@dataclass(frozen=True, slots=True)
class StatusDisplay:
    """Consolidated status banner message paired with non-color symbol text."""

    text: str
    kind: StatusKind


@dataclass(frozen=True, slots=True)
class PrescriptionFormValues:
    """Captured raw text values from the prescription item builder inputs."""

    name: str
    strength: str
    form: str
    dose: str
    route: str
    frequency: str
    duration: str
    instructions: str


def is_high_contrast_windows() -> bool:
    """Detect Windows high-contrast display mode without failing off-Windows."""
    import ctypes

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    try:

        class _HighContrast(ctypes.Structure):
            """Win32 HIGHCONTRASTW subset."""

            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("dwFlags", ctypes.c_uint),
                ("lpszDefaultScheme", ctypes.c_wchar_p),
            ]

        hc = _HighContrast()
        hc.cbSize = ctypes.sizeof(_HighContrast)
        ok = bool(windll.user32.SystemParametersInfoW(0x0042, hc.cbSize, ctypes.byref(hc), 0))
        return ok and bool(hc.dwFlags & 0x00000001)
    except OSError:
        return False


def configure_clinical_styles(widget: tk.Misc) -> None:
    """Configure accessible named ttk styles unless high-contrast mode owns colors."""
    style = ttk.Style(widget)
    style.configure("ClinicalHeading.TLabel", font=("TkDefaultFont", 16, "bold"))
    style.configure("ClinicalAmount.TLabel", font=("TkDefaultFont", 11, "bold"))
    style.configure("ClinicalBody.TLabel", font=("TkDefaultFont", 11))
    style.configure("ClinicalSecondary.TLabel", font=("TkDefaultFont", 10))
    if is_high_contrast_windows():
        return
    style.configure("Clinical.TFrame", background=COLOR_BACKGROUND)
    style.configure("ClinicalCard.TFrame", background=COLOR_SURFACE)
    style.configure("ClinicalHeading.TLabel", background=COLOR_BACKGROUND, foreground=COLOR_TEXT)
    style.configure("ClinicalBody.TLabel", background=COLOR_SURFACE, foreground=COLOR_TEXT)
    style.configure(
        "ClinicalSecondary.TLabel", background=COLOR_BACKGROUND, foreground=COLOR_SECONDARY
    )
    style.configure(
        "ClinicalPrimary.TButton", foreground=COLOR_ON_PRIMARY, background=COLOR_PRIMARY
    )
    style.map(
        "ClinicalPrimary.TButton",
        background=[("active", COLOR_PRIMARY), ("disabled", COLOR_SECONDARY)],
        foreground=[("disabled", COLOR_SURFACE)],
    )
    style.configure("ClinicalInfo.TLabel", foreground=COLOR_TEXT, background=COLOR_SURFACE)
    style.configure("ClinicalSuccess.TLabel", foreground=COLOR_PRIMARY, background=COLOR_SURFACE)
    style.configure("ClinicalWarning.TLabel", foreground=COLOR_WARNING, background=COLOR_SURFACE)
    style.configure("ClinicalError.TLabel", foreground=COLOR_ERROR, background=COLOR_SURFACE)


def status_style_name(kind: StatusKind) -> str:
    """Map status category to its ttk label style name."""
    return {
        "info": "ClinicalInfo.TLabel",
        "success": "ClinicalSuccess.TLabel",
        "warning": "ClinicalWarning.TLabel",
        "error": "ClinicalError.TLabel",
    }[kind]


DENIED_OR_UNAVAILABLE_CODES = frozenset(
    {
        "ACCESS_DENIED",
        "CLINICAL_ACCESS_DENIED",
        "PERMISSION_DENIED",
        "UNAUTHENTICATED",
        "NOT_FOUND",
        "CONTEXT_MISMATCH",
        "CONTEXT_UNAVAILABLE",
    }
)


_VERIFICATION_STATUS: dict[str, StatusDisplay] = {
    "CONTEXT_MISMATCH": StatusDisplay(
        text="[! Error] Encounter mismatch — reselect patient and appointment",
        kind="error",
    ),
    "CONTEXT_UNAVAILABLE": StatusDisplay(
        text="[! Error] Encounter verification unavailable — reload or reselect visit",
        kind="warning",
    ),
}


def describe_clinical_state(state: ClinicalViewState) -> StatusDisplay:
    """Derive single text+symbol status summary from ``ClinicalViewState``."""
    if state.error_code in _VERIFICATION_STATUS:
        return _VERIFICATION_STATUS[state.error_code]
    if (
        state.error_code in DENIED_OR_UNAVAILABLE_CODES
        or state.status_key == "access.permission_denied"
    ):
        code_label = state.error_code or state.status_key
        return StatusDisplay(text=f"[Denied] Access refused ({code_label})", kind="error")
    if state.stale_conflict:
        return StatusDisplay(
            text="[! Conflict] Newer note version exists — reload or compare before saving",
            kind="warning",
        )
    if state.error_code:
        return StatusDisplay(
            text=f"[! Error] {state.error_code}: {state.status_key or 'action failed'}",
            kind="error",
        )
    if state.loading:
        return StatusDisplay(text="[Refreshing…] Updating from clinic API", kind="info")
    if state.consultation is None:
        if state.appointment_id is not None:
            return StatusDisplay(
                text="[Ready] Checked-in appointment selected — enter note and start visit",
                kind="info",
            )
        return StatusDisplay(text="[Idle] Select a patient and appointment", kind="info")
    if state.consultation.status is ConsultationStatus.FINAL:
        return StatusDisplay(
            text=f"[Finalized] v{state.consultation.version} (read-only; use Add correction)",
            kind="success",
        )
    if state.dirty:
        return StatusDisplay(
            text=f"[Draft *] v{state.consultation.version} unsaved edits", kind="warning"
        )
    return StatusDisplay(
        text=f"[Saved] Draft v{state.consultation.version}",
        kind="success",
    )


def parse_prescription_form(
    values: PrescriptionFormValues,
) -> tuple[PrescriptionItem | None, str | None, str | None]:
    """Validate prescription item inputs, returning item or first invalid field name."""
    checks = (
        ("name", values.name, "Medication name is required."),
        ("dose", values.dose, "Dose is required (e.g. 500 mg)."),
        ("route", values.route, "Route is required (e.g. oral)."),
        ("frequency", values.frequency, "Frequency is required (e.g. tid)."),
        ("duration", values.duration, "Duration is required (e.g. 7d)."),
    )
    for field_key, raw, message in checks:
        if not raw.strip():
            return None, field_key, message
    try:
        med = Medication(
            name=values.name.strip(),
            strength=values.strength.strip() or None,
            form=values.form.strip() or None,
        )
        item = PrescriptionItem(
            medication=med,
            dose=values.dose.strip(),
            route=values.route.strip(),
            frequency=values.frequency.strip(),
            duration=values.duration.strip(),
            instructions=values.instructions.strip() or None,
        )
    except ValidationError as exc:
        return None, "name", f"Invalid prescription value ({exc.message_key})."
    return item, None, None


def format_history_row(summary: ClinicalEntrySummary) -> str:
    """Format a narrative-free entry summary line for the patient history list."""
    tag = " [Amended]" if summary.amended else ""
    return f"{summary.recorded_at.isoformat()} | {summary.kind}{tag}"


def format_hint_label(hint: ChangeHint | None) -> str:
    """Format safe diagnostic summary for refresh announcement."""
    if hint is None:
        return "Reconnected and refreshed"
    return f"Updated after {hint.event_type}"


def selected_indices(listbox: tk.Listbox) -> tuple[int, ...]:
    """Read integer selection indices cleanly across Tk stub variants."""
    raw = listbox.curselection()  # type: ignore[no-untyped-call]
    return tuple(int(idx) for idx in raw)


def build_service_handoff_selection[SelT: SelectionLike](
    current: SelT,
    *,
    patient_id: UUID,
    appointment_id: UUID,
    consultation_id: UUID,
    service_ids: tuple[UUID, ...],
) -> SelT:
    """Build immutable selection with validated encounter references and distinct services."""
    unique = tuple(dict.fromkeys(service_ids))
    builder = cast("_SelectionBuilder", type(current))
    return cast(
        "SelT",
        builder(
            patient_id=patient_id,
            appointment_id=appointment_id,
            consultation_id=consultation_id,
            service_ids=unique,
            invoice_id=None,
        ),
    )


def validate_amendment_inputs(
    target_id: UUID | None, reason: str, replacement_content: str
) -> str | None:
    """Validate selected entry and non-empty correction fields before confirmation."""
    if target_id is None:
        return "[! Error] Open an entry before adding a correction"
    if not reason.strip() or not replacement_content.strip():
        return "[! Error] Provide both correction reason and text"
    return None


def validate_handoff_preconditions(state: ClinicalViewState) -> str | None:
    """Verify finalized encounter is active cleanly before confirming billing services."""
    cons = state.consultation
    if (
        state.patient_id is None
        or cons is None
        or cons.status is not ConsultationStatus.FINAL
        or state.error_code is not None
    ):
        return "[! Error] Finalize visit before confirming billing"
    return None


def validate_start_context(patient_id: UUID | None, appointment_id: UUID | None) -> str | None:
    """Ensure active checked-in appointment and patient are selected before start."""
    if patient_id is None or appointment_id is None:
        return "[! Error] Select patient & checked-in appointment"
    return None


def validate_issue_rx_preconditions(state: ClinicalViewState) -> str | None:
    """Ensure an active visit and at least one draft medication line exist."""
    if state.consultation is None or not state.prescription_items:
        return "[! Error] Load a visit and add at least one item"
    return None


def configure_rx_controls(
    *,
    can_edit: bool,
    item_count: int,
    entries: Mapping[str, object],
    add_btn: object,
    remove_btn: object,
    up_btn: object,
    down_btn: object,
    issue_btn: object,
) -> None:
    """Enable or disable prescription builder inputs and actions consistently."""
    rx_state = "normal" if can_edit else "disabled"
    for widget in (*entries.values(), add_btn):
        cfg = getattr(widget, "configure", None)
        if callable(cfg):
            cfg(state=rx_state)
    has_items = can_edit and item_count > 0
    can_reorder = can_edit and item_count > 1
    for widget, active in (
        (remove_btn, has_items),
        (issue_btn, has_items),
        (up_btn, can_reorder),
        (down_btn, can_reorder),
    ):
        cfg = getattr(widget, "configure", None)
        if callable(cfg):
            cfg(state="normal" if active else "disabled")


def configure_amend_and_conflict_controls(
    state: ClinicalViewState,
    *,
    enabled: bool,
    blocked: bool,
    selected_history_id: UUID | None,
    amend_btn: object,
    replacement_entry: object,
    compare_btn: object,
) -> None:
    """Configure correction inputs, amendment button and conflict compare button."""
    has_entry = state.entry_history is not None or selected_history_id is not None
    amend_state = "normal" if (enabled and not blocked and has_entry) else "disabled"
    for widget in (amend_btn, replacement_entry):
        cfg = getattr(widget, "configure", None)
        if callable(cfg):
            cfg(state=amend_state)
    cfg_cmp = getattr(compare_btn, "configure", None)
    if callable(cfg_cmp):
        cfg_cmp(state="normal" if (enabled and state.stale_conflict) else "disabled")


def filter_clinical_side_lists(
    state: ClinicalViewState, term: str, history_list: object, services_list: object
) -> tuple[tuple[ClinicalEntrySummary, ...], tuple[ServiceSnapshot, ...]]:
    """Filter patient history and active services into side listboxes cleanly."""
    vis_hist = tuple(
        row
        for row in (state.history.items if state.history else ())
        if not term or term in format_history_row(row).lower()
    )
    vis_svcs = tuple(
        svc for svc in state.services if not term or term in format_service_line(svc).lower()
    )
    for lb, rows in (
        (history_list, tuple(format_history_row(r) for r in vis_hist)),
        (services_list, tuple(format_service_line(s) for s in vis_svcs)),
    ):
        delete = getattr(lb, "delete", None)
        insert = getattr(lb, "insert", None)
        if callable(delete) and callable(insert):
            delete(0, "end")
            for label in rows:
                insert("end", label)
    return vis_hist, vis_svcs
