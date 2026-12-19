"""Desktop presenter coordinating clinical editor, prescriptions, corrections and sync."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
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
from clinic_management.domain.shared.errors import ClinicError, ConflictError


@dataclass(frozen=True, kw_only=True)
class ClinicalViewState:
    """Immutable view snapshot rendered by the clinical desktop screen."""

    patient_id: UUID | None = None
    consultation: ConsultationView | None = None
    local_note: str = ""
    prescription_items: tuple[PrescriptionItem, ...] = ()
    history: Page[ClinicalEntrySummary] | None = None
    entry_history: EntryHistory | None = None
    services: tuple[ServiceSnapshot, ...] = ()
    stale_conflict: bool = False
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

    def _emit(self, next_state: ClinicalViewState) -> ClinicalViewState:
        """Persist updated UI state and push it to the view."""
        self.state = next_state
        self.view.render(next_state)
        return next_state

    def _record_error(self, exc: ClinicError, *, stale: bool = False) -> ClinicalViewState:
        """Surface safe domain error code and message key without logging clinical text."""
        return self._emit(
            replace(
                self.state,
                stale_conflict=stale,
                error_code=exc.code,
                status_key=exc.message_key,
            )
        )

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
                    consultation=view,
                    local_note=view.note,
                    stale_conflict=False,
                    error_code=None,
                    status_key="clinical.ui.consultation_started",
                    last_receipt=receipt,
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def load_consultation(self, consultation_id: UUID) -> ClinicalViewState:
        """Load authoritative consultation text and optimistic version from the API."""
        try:
            view = await self.client.get_consultation(consultation_id)
            return self._emit(
                replace(
                    self.state,
                    consultation=view,
                    local_note=view.note,
                    stale_conflict=False,
                    error_code=None,
                    status_key="clinical.ui.consultation_loaded",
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
                    error_code=exc.code,
                    status_key="clinical.ui.stale_reload_required",
                )
            )
        except ClinicError as exc:
            return self._record_error(exc)

    async def finalize_current(self) -> ClinicalViewState:
        """Finalize active consultation at current version and reload history index."""
        current = self.state.consultation
        if current is None:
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
                await self.load_consultation(self.state.consultation.consultation_id)
            if self.state.patient_id is not None:
                await self.load_patient_history(self.state.patient_id)
            if self.state.entry_history is not None:
                await self.load_entry_corrections(self.state.entry_history.original.id)
            return self.state
        if (
            self.state.consultation is not None
            and hint.entity_id == self.state.consultation.consultation_id
        ):
            await self.load_consultation(self.state.consultation.consultation_id)
        if self.state.patient_id is not None and hint.event_type in {
            "CONSULTATION_FINALIZED",
            "PRESCRIPTION_ISSUED",
        }:
            await self.load_patient_history(self.state.patient_id)
        return self.state
