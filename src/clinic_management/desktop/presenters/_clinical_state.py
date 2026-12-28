"""Immutable clinical editor state and display contract."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import (
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.prescription import PrescriptionItem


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
