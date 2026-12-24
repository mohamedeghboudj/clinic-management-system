"""Desktop presenter coordinating clinical editor, prescriptions, corrections and sync."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import (
    ChangeHint,
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.desktop.clients.clinical import ClinicalApiClient
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)


@dataclass(frozen=True, kw_only=True)
class ClinicalViewState:
    """Immutable view snapshot rendered by the clinical desktop screen."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation: ConsultationView | None = None
    local_note: str = ""
    prescription_items: tuple[PrescriptionItem, ...] = ()
    history: Page[ClinicalEntrySummary] | None = None
    entry_history: EntryHistory | None = None
    services: tuple[ServiceSnapshot, ...] = ()
    selected_service_ids: tuple[UUID, ...] = ()
    stale_conflict: bool = False
    loading: bool = False
    dirty: bool = False
    last_refreshed_at: datetime | None = None
    server_note_snapshot: str | None = None
    status_key: str | None = None
    error_code: str | None = None
    last_receipt: CommandReceipt | None = None

    @property
    def note_editable(self) -> bool:
        """Return whether the consultation note editor allows draft modifications."""
        return (
            self.consultation is not None
            and self.consultation.status is ConsultationStatus.DRAFT
            and not self.stale_conflict
        )


class ClinicalViewPort(Protocol):
    """GUI view contract updated safely on the UI thread by the presenter."""

    def render(self, state: ClinicalViewState) -> None:
        """Render the complete immutable clinical view state."""
        ...


@dataclass
class ClinicalPresenter:
    """Coordinate clinical desktop workflows through ``ClinicalApiClient`` without local SQL."""

    client: ClinicalApiClient
    view: ClinicalViewPort
    state: ClinicalViewState = field(default_factory=ClinicalViewState)
    is_current: Callable[[], bool] | None = None

    def _emit(self, next_state: ClinicalViewState) -> ClinicalViewState:
        """Persist updated UI state and push it to the view."""
        if self.is_current is not None and not self.is_current():
            return self.state
        self.state = next_state
        self.view.render(next_state)
        return next_state

    def _record_error(self, exc: ClinicError, *, stale: bool = False) -> ClinicalViewState:
        """Surface safe domain error code and message key; wipe data on access denial."""
        if isinstance(exc, AuthenticationError):
            return self._emit(
                ClinicalViewState(
                    status_key=exc.message_key,
                    error_code="UNAUTHENTICATED",
                )
            )
        if isinstance(exc, PermissionDeniedError | NotFoundError):
            default_code = "NOT_FOUND" if isinstance(exc, NotFoundError) else "PERMISSION_DENIED"
            code = (
                default_code
                if isinstance(exc, NotFoundError) and exc.code in {None, "", "REQUEST_FAILED"}
                else (exc.code or default_code)
            )
            return self._emit(
                ClinicalViewState(
                    status_key=exc.message_key,
                    error_code=code,
                )
            )
        return self._emit(
            replace(
                self.state,
                stale_conflict=stale,
                loading=False,
                error_code=exc.code,
                status_key=exc.message_key,
            )
        )

    def reset_context(
        self,
        *,
        patient_id: UUID | None = None,
        appointment_id: UUID | None = None,
        status_key: str | None = None,
        error_code: str | None = None,
    ) -> ClinicalViewState:
        """Clear clinical content unconditionally when switching context or signing out."""
        next_state = ClinicalViewState(
            patient_id=patient_id,
            appointment_id=appointment_id,
            status_key=status_key,
            error_code=error_code,
        )
        self.state = next_state
        if self.is_current is None or self.is_current():
            self.view.render(next_state)
        return next_state

    def mark_dirty(self, note: str) -> ClinicalViewState:
        """Record unsaved local note changes without mutating server consultation state."""
        return self._emit(
            replace(
                self.state,
                local_note=note,
                dirty=True,
                error_code=None,
                status_key="clinical.ui.draft_modified",
            )
        )

    def set_selected_services(self, service_ids: tuple[UUID, ...]) -> ClinicalViewState:
        """Store unique ordered service identifiers selected for billing handoff."""
        unique = tuple(dict.fromkeys(service_ids))
        return self._emit(replace(self.state, selected_service_ids=unique))

    async def start_consultation(
        self, appointment_id: UUID, note: str, *, patient_id: UUID | None = None
    ) -> ClinicalViewState:
        """Start an assigned draft consultation and immediately load its authoritative view."""
        try:
            receipt = await self.client.start_consultation(appointment_id, note)
            view = await self.client.get_consultation(receipt.resource_id)
            return self._emit(
                replace(
                    self.state,
                    patient_id=patient_id if patient_id is not None else self.state.patient_id,
                    appointment_id=appointment_id,
                    consultation=view,
                    local_note=view.note,
                    stale_conflict=False,
                    loading=False,
                    dirty=False,
                    last_refreshed_at=datetime.now(UTC),
                    server_note_snapshot=None,
                    error_code=None,
                    status_key="clinical.ui.consultation_started",
                    last_receipt=receipt,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def load_consultation(
        self,
        consultation_id: UUID,
        *,
        expected_appointment_id: UUID | None = None,
        expected_patient_id: UUID | None = None,
    ) -> ClinicalViewState:
        """Load authoritative consultation and validate encounter consistency before emit."""
        if expected_patient_id is not None and expected_appointment_id is None:
            return self._emit(
                ClinicalViewState(
                    status_key="clinical.ui.context_mismatch",
                    error_code="CONTEXT_MISMATCH",
                )
            )
        try:
            view = await self.client.get_consultation(consultation_id)
            req_appt = (
                expected_appointment_id
                if expected_appointment_id is not None
                else self.state.appointment_id
            )
            if req_appt is not None and view.appointment_id != req_appt:
                return self._emit(
                    ClinicalViewState(
                        status_key="clinical.ui.context_mismatch",
                        error_code="CONTEXT_MISMATCH",
                    )
                )
            return self._emit(
                replace(
                    self.state,
                    patient_id=(
                        expected_patient_id
                        if expected_patient_id is not None
                        else self.state.patient_id
                    ),
                    appointment_id=view.appointment_id,
                    consultation=view,
                    local_note=view.note,
                    stale_conflict=False,
                    loading=False,
                    dirty=False,
                    last_refreshed_at=datetime.now(UTC),
                    server_note_snapshot=None,
                    error_code=None,
                    status_key="clinical.ui.consultation_loaded",
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def inspect_server_conflict(self) -> ClinicalViewState:
        """Fetch latest server note for comparison while preserving unsaved local draft."""
        current = self.state.consultation
        if current is None:
            return self.state
        try:
            server_view = await self.client.get_consultation(current.consultation_id)
            return self._emit(
                replace(
                    self.state,
                    server_note_snapshot=server_view.note,
                    last_refreshed_at=datetime.now(UTC),
                    loading=False,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def save_draft(self, note: str) -> ClinicalViewState:
        """Save edited draft note using ``If-Match``; preserve text and flag conflict on stale."""
        current = self.state.consultation
        if current is None:
            return self.state
        try:
            receipt = await self.client.save_note(current.consultation_id, note, current.version)
            refreshed = await self.client.get_consultation(current.consultation_id)
            return self._emit(
                replace(
                    self.state,
                    consultation=refreshed,
                    local_note=refreshed.note,
                    stale_conflict=False,
                    loading=False,
                    dirty=False,
                    last_refreshed_at=datetime.now(UTC),
                    server_note_snapshot=None,
                    error_code=None,
                    status_key="clinical.ui.note_saved",
                    last_receipt=receipt,
                )
            )
        except ConflictError as exc:
            return self._emit(
                replace(
                    self.state,
                    local_note=note,
                    stale_conflict=True,
                    loading=False,
                    dirty=True,
                    error_code=exc.code,
                    status_key="clinical.ui.stale_reload_required",
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def finalize_current(self) -> ClinicalViewState:
        """Finalize active consultation once confirmed and free of unsaved or stale edits."""
        current = self.state.consultation
        if (
            current is None
            or current.status is not ConsultationStatus.DRAFT
            or self.state.dirty
            or self.state.stale_conflict
            or self.state.local_note != current.note
        ):
            return self.state
        try:
            receipt = await self.client.finalize_consultation(
                current.consultation_id, current.version
            )
            refreshed = await self.client.get_consultation(current.consultation_id)
            history = (
                await self.client.get_history(self.state.patient_id)
                if self.state.patient_id is not None
                else self.state.history
            )
            return self._emit(
                replace(
                    self.state,
                    consultation=refreshed,
                    local_note=refreshed.note,
                    history=history,
                    stale_conflict=False,
                    loading=False,
                    dirty=False,
                    last_refreshed_at=datetime.now(UTC),
                    server_note_snapshot=None,
                    error_code=None,
                    status_key="clinical.ui.consultation_finalized",
                    last_receipt=receipt,
                )
            )
        except ConflictError as exc:
            return self._emit(
                replace(
                    self.state,
                    stale_conflict=True,
                    error_code=exc.code,
                    status_key="clinical.ui.stale_reload_required",
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    def add_prescription_item(self, item: PrescriptionItem) -> ClinicalViewState:
        """Append one medication line item to the ordered draft list in UI state."""
        return self._emit(
            replace(
                self.state,
                prescription_items=(*self.state.prescription_items, item),
                error_code=None,
            )
        )

    def remove_prescription_item(self, index: int) -> ClinicalViewState:
        """Remove a draft prescription item by zero-based index."""
        items = list(self.state.prescription_items)
        if 0 <= index < len(items):
            del items[index]
        return self._emit(replace(self.state, prescription_items=tuple(items)))

    def move_prescription_item(self, index: int, *, delta: int) -> ClinicalViewState:
        """Reorder a prescription item upward or downward inside the ordered editor."""
        items = list(self.state.prescription_items)
        target = index + delta
        if 0 <= index < len(items) and 0 <= target < len(items):
            items[index], items[target] = items[target], items[index]
        return self._emit(replace(self.state, prescription_items=tuple(items)))

    async def issue_prescription(self) -> ClinicalViewState:
        """Submit the ordered prescription items for the active consultation."""
        current = self.state.consultation
        if current is None:
            return self.state
        try:
            receipt = await self.client.issue_prescription(
                current.consultation_id, self.state.prescription_items
            )
            return self._emit(
                replace(
                    self.state,
                    prescription_items=(),
                    error_code=None,
                    status_key="clinical.ui.prescription_issued",
                    last_receipt=receipt,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def append_amendment(
        self, entry_id: UUID, reason: str, replacement_content: str
    ) -> ClinicalViewState:
        """Append an immutable correction and immediately reload the entry history."""
        try:
            receipt = await self.client.amend_entry(entry_id, reason, replacement_content)
            history_detail = await self.client.get_corrections(entry_id)
            history_index = (
                await self.client.get_history(self.state.patient_id)
                if self.state.patient_id is not None
                else self.state.history
            )
            return self._emit(
                replace(
                    self.state,
                    entry_history=history_detail,
                    history=history_index,
                    error_code=None,
                    status_key="clinical.ui.amendment_recorded",
                    last_receipt=receipt,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def load_patient_history(self, patient_id: UUID) -> ClinicalViewState:
        """Load bounded narrative-free entry history for the patient."""
        try:
            page = await self.client.get_history(patient_id)
            return self._emit(
                replace(
                    self.state,
                    patient_id=patient_id,
                    history=page,
                    error_code=None,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def load_entry_corrections(self, entry_id: UUID) -> ClinicalViewState:
        """Load an original clinical entry together with ordered amendments."""
        try:
            detail = await self.client.get_corrections(entry_id)
            return self._emit(replace(self.state, entry_history=detail, error_code=None))
        except ClinicError as exc:
            return self._record_error(exc)

    async def load_services(self) -> ClinicalViewState:
        """Load billing-safe active service descriptions and DZD prices."""
        try:
            page = await self.client.list_services()
            return self._emit(replace(self.state, services=page.items, error_code=None))
        except ClinicError as exc:
            return self._record_error(exc)

    async def handle_change_hint(self, hint: ChangeHint | None) -> ClinicalViewState:
        """Refetch visible clinical data after WebSocket reconnect or relevant commit hint."""
        if hint is None:
            if self.state.consultation is not None:
                await self._refresh_consultation_preserving_draft(
                    self.state.consultation.consultation_id
                )
            if self.state.patient_id is not None:
                await self.load_patient_history(self.state.patient_id)
            if self.state.entry_history is not None:
                await self.load_entry_corrections(self.state.entry_history.original.id)
            return self.state
        if (
            self.state.consultation is not None
            and hint.entity_id == self.state.consultation.consultation_id
        ):
            await self._refresh_consultation_preserving_draft(
                self.state.consultation.consultation_id
            )
        if self.state.patient_id is not None and hint.event_type in {
            "CONSULTATION_FINALIZED",
            "PRESCRIPTION_ISSUED",
        }:
            await self.load_patient_history(self.state.patient_id)
        return self.state

    async def _refresh_consultation_preserving_draft(
        self, consultation_id: UUID
    ) -> ClinicalViewState:
        """Refetch consultation without overwriting unsaved local draft text."""
        if not self.state.dirty:
            return await self.load_consultation(consultation_id)
        try:
            remote = await self.client.get_consultation(consultation_id)
        except ClinicError as exc:
            return self._record_error(exc)
        current = self.state.consultation
        if current is None or remote.version == current.version:
            return self._emit(
                replace(
                    self.state,
                    last_refreshed_at=datetime.now(UTC),
                    loading=False,
                )
            )
        return self._emit(
            replace(
                self.state,
                stale_conflict=True,
                server_note_snapshot=remote.note,
                last_refreshed_at=datetime.now(UTC),
                loading=False,
                error_code="STALE_VERSION",
                status_key="clinical.ui.stale_reload_required",
            )
        )
