"""Deterministic copy-isolated in-memory fakes for clinical, catalog and billing-source ports."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from uuid import UUID

from clinic_management.application.clinical.codec import (
    decode_history_cursor,
    decode_services_cursor,
    encode_history_cursor,
    encode_services_cursor,
)
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import ServiceSnapshot
from clinic_management.application.ports.clinical import (
    ClinicalRepository,
    ServiceCatalogRepository,
)
from clinic_management.application.ports.visit_transaction import BillableVisitSource
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.prescription import Prescription
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.shared.entity import Entity
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    InvalidTransitionError,
    NotFoundError,
)
from tests.support.store import MemoryStore


@dataclass(kw_only=True)
class EntryWrapper(Entity):
    """Entity wrapper so immutable ``ClinicalEntry`` records live inside ``MemoryStore``."""

    id: UUID
    payload: ClinicalEntry


@dataclass(kw_only=True)
class AmendmentWrapper(Entity):
    """Entity wrapper so immutable ``ClinicalAmendment`` records live inside ``MemoryStore``."""

    id: UUID
    payload: ClinicalAmendment


def _slice_services(
    clinic_id: UUID,
    items: list[ServiceCatalogItem],
    page: PageRequest,
) -> Page[ServiceCatalogItem]:
    """Slice ordered service catalogue records using a scoped keyset cursor."""
    if page.cursor is not None:
        cursor_code, cursor_id = decode_services_cursor(page.cursor, clinic_id=clinic_id)
        filtered = [item for item in items if (item.code, item.id) > (cursor_code, cursor_id)]
    else:
        filtered = items
    chunk = filtered[: page.limit]
    next_cursor = (
        encode_services_cursor(clinic_id, code=chunk[-1].code, service_id=chunk[-1].id)
        if len(filtered) > page.limit and chunk
        else None
    )
    return Page(items=tuple(chunk), next_cursor=next_cursor)


class InMemoryClinicalRepository(ClinicalRepository):
    """Copy-isolated in-memory ``ClinicalRepository`` backed by ``MemoryStore``."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind clinical persistence to a shared ``MemoryStore`` instance."""
        self.store = store

    def get_consultation(self, clinic_id: UUID, consultation_id: UUID) -> Consultation | None:
        """Retrieve a consultation scoped to *clinic_id*."""
        item = self.store.read_collection("consultations").get(consultation_id)
        if isinstance(item, Consultation) and item.clinic_id == clinic_id:
            return item
        return None

    def add_consultation(self, consultation: Consultation) -> None:
        """Insert a consultation, rejecting duplicate IDs or appointment duplicates."""
        rows = self.store.read_collection("consultations")
        if consultation.id in rows or any(
            isinstance(existing, Consultation)
            and existing.clinic_id == consultation.clinic_id
            and existing.appointment_id == consultation.appointment_id
            for existing in rows.values()
        ):
            raise ConflictError(
                code="CONFLICT",
                message_key="clinical.consultation.already_exists",
            )
        rows[consultation.id] = deepcopy(consultation)
        self.store.replace_collection("consultations", rows)

    def save_consultation(self, consultation: Consultation, *, expected_version: int) -> None:
        """Persist updated consultation if persisted version matches *expected_version*."""
        rows = self.store.read_collection("consultations")
        current = rows.get(consultation.id)
        if not isinstance(current, Consultation) or current.clinic_id != consultation.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="clinical.consultation.version_stale",
            )
        self.store.save_versioned("consultations", consultation, expected_version=expected_version)

    def append_entry(self, entry: ClinicalEntry) -> None:
        """Append an immutable clinical entry."""
        rows = self.store.read_collection("clinical_entries")
        if entry.id in rows:
            raise ConflictError(code="CONFLICT", message_key="clinical.entry.already_exists")
        rows[entry.id] = EntryWrapper(id=entry.id, payload=deepcopy(entry))
        self.store.replace_collection("clinical_entries", rows)

    def append_amendment(self, amendment: ClinicalAmendment) -> None:
        """Append an immutable amendment targeting an existing clinical entry."""
        entry = self.get_entry(amendment.clinic_id, amendment.entry_id)
        if entry is None or not amendment.applies_to(entry):
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.entry.not_found")
        rows = self.store.read_collection("clinical_amendments")
        if amendment.id in rows:
            raise ConflictError(code="CONFLICT", message_key="clinical.amendment.already_exists")
        rows[amendment.id] = AmendmentWrapper(id=amendment.id, payload=deepcopy(amendment))
        self.store.replace_collection("clinical_amendments", rows)

    def get_entry(self, clinic_id: UUID, entry_id: UUID) -> ClinicalEntry | None:
        """Retrieve a clinical entry scoped to *clinic_id*."""
        wrapped = self.store.read_collection("clinical_entries").get(entry_id)
        if isinstance(wrapped, EntryWrapper) and wrapped.payload.clinic_id == clinic_id:
            return wrapped.payload
        return None

    def list_amendments(self, clinic_id: UUID, entry_id: UUID) -> tuple[ClinicalAmendment, ...]:
        """List amendments for an entry in ascending chronological order."""
        matches = [
            row.payload
            for row in self.store.read_collection("clinical_amendments").values()
            if isinstance(row, AmendmentWrapper)
            and row.payload.clinic_id == clinic_id
            and row.payload.entry_id == entry_id
        ]
        matches.sort(key=lambda item: (item.recorded_at, str(item.id)))
        return tuple(matches)

    def get_amendment(self, clinic_id: UUID, amendment_id: UUID) -> ClinicalAmendment | None:
        """Retrieve a single clinical amendment scoped to *clinic_id*."""
        wrapped = self.store.read_collection("clinical_amendments").get(amendment_id)
        if isinstance(wrapped, AmendmentWrapper) and wrapped.payload.clinic_id == clinic_id:
            return wrapped.payload
        return None

    def list_history(
        self, clinic_id: UUID, patient_id: UUID, page: PageRequest
    ) -> Page[ClinicalEntrySummary]:
        """Return reverse-chronological patient entry summaries without clinical narrative."""
        cursor_bounds: tuple[object, UUID] | None = None
        if page.cursor is not None:
            cursor_bounds = decode_history_cursor(
                page.cursor, clinic_id=clinic_id, patient_id=patient_id
            )
        amendment_rows = self.store.read_collection("clinical_amendments").values()
        amended_ids = {
            row.payload.entry_id
            for row in amendment_rows
            if isinstance(row, AmendmentWrapper) and row.payload.clinic_id == clinic_id
        }
        entries = [
            row.payload
            for row in self.store.read_collection("clinical_entries").values()
            if isinstance(row, EntryWrapper)
            and row.payload.clinic_id == clinic_id
            and row.payload.patient_id == patient_id
        ]
        entries.sort(key=lambda e: (e.recorded_at, e.id), reverse=True)
        summaries = [
            ClinicalEntrySummary(
                entry_id=entry.id,
                patient_id=entry.patient_id,
                kind=entry.kind,
                author_id=entry.author_id,
                recorded_at=entry.recorded_at,
                amended=entry.id in amended_ids,
            )
            for entry in entries
        ]
        if cursor_bounds is not None:
            cursor_ts, cursor_id = cursor_bounds
            summaries = [
                s for s in summaries if (s.recorded_at, s.entry_id) < (cursor_ts, cursor_id)
            ]
        chunk = summaries[: page.limit]
        next_cursor = None
        if len(summaries) > page.limit and chunk:
            last = chunk[-1]
            next_cursor = encode_history_cursor(
                clinic_id, patient_id, recorded_at=last.recorded_at, entry_id=last.entry_id
            )
        return Page(items=tuple(chunk), next_cursor=next_cursor)

    def get_prescription(self, clinic_id: UUID, prescription_id: UUID) -> Prescription | None:
        """Retrieve a prescription scoped to *clinic_id* with ordered items preserved."""
        item = self.store.read_collection("prescriptions").get(prescription_id)
        if isinstance(item, Prescription) and item.clinic_id == clinic_id:
            return item
        return None

    def add_prescription(self, prescription: Prescription) -> None:
        """Insert a prescription while preserving ordered items."""
        rows = self.store.read_collection("prescriptions")
        if prescription.id in rows:
            raise ConflictError(
                code="CONFLICT",
                message_key="clinical.prescription.already_exists",
            )
        rows[prescription.id] = deepcopy(prescription)
        self.store.replace_collection("prescriptions", rows)

    def save_prescription(self, prescription: Prescription, *, expected_version: int) -> None:
        """Persist updated prescription if persisted version matches *expected_version*."""
        rows = self.store.read_collection("prescriptions")
        current = rows.get(prescription.id)
        if not isinstance(current, Prescription) or current.clinic_id != prescription.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.prescription.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="clinical.prescription.version_stale",
            )
        self.store.save_versioned("prescriptions", prescription, expected_version=expected_version)


class InMemoryServiceCatalogRepository(ServiceCatalogRepository):
    """Copy-isolated in-memory ``ServiceCatalogRepository`` backed by ``MemoryStore``."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind catalog persistence to a shared ``MemoryStore`` instance."""
        self.store = store

    def get(self, clinic_id: UUID, service_id: UUID) -> ServiceCatalogItem | None:
        """Retrieve a catalog item scoped to *clinic_id*."""
        item = self.store.read_collection("services").get(service_id)
        if isinstance(item, ServiceCatalogItem) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, service: ServiceCatalogItem) -> None:
        """Insert a catalog item enforcing clinic-level code uniqueness."""
        rows = self.store.read_collection("services")
        if service.id in rows or any(
            isinstance(existing, ServiceCatalogItem)
            and existing.clinic_id == service.clinic_id
            and existing.code == service.code
            for existing in rows.values()
        ):
            raise ConflictError(code="CONFLICT", message_key="clinical.service.already_exists")
        rows[service.id] = deepcopy(service)
        self.store.replace_collection("services", rows)

    def save(self, service: ServiceCatalogItem, *, expected_version: int) -> None:
        """Persist catalog item edits with optimistic concurrency control."""
        rows = self.store.read_collection("services")
        current = rows.get(service.id)
        if not isinstance(current, ServiceCatalogItem) or current.clinic_id != service.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.service.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="clinical.service.version_stale",
            )
        self.store.save_versioned("services", service, expected_version=expected_version)

    def list_active(self, clinic_id: UUID, page: PageRequest) -> Page[ServiceCatalogItem]:
        """Return active catalog items sorted deterministically by ``(code, id)``."""
        active = [
            item
            for item in self.store.read_collection("services").values()
            if isinstance(item, ServiceCatalogItem) and item.clinic_id == clinic_id and item.active
        ]
        active.sort(key=lambda item: (item.code, item.id))
        return _slice_services(clinic_id, active, page)


class InMemoryBillableVisitSource(BillableVisitSource):
    """Deterministic clinical-to-billing projection enforcing finality and patient match."""

    def __init__(
        self,
        clinical: ClinicalRepository,
        catalog: ServiceCatalogRepository,
    ) -> None:
        """Compose the projection from clinical and catalog repositories."""
        self.clinical = clinical
        self.catalog = catalog

    def snapshot(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        consultation_id: UUID,
        service_id: UUID,
    ) -> ServiceSnapshot:
        """Return billing-safe ``ServiceSnapshot`` after checking finality and linkage."""
        consultation = self.clinical.get_consultation(clinic_id, consultation_id)
        if consultation is None or consultation.patient_id != patient_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        if consultation.status is not ConsultationStatus.FINAL:
            raise InvalidTransitionError(
                code="INVALID_TRANSITION",
                message_key="clinical.consultation.not_final",
            )
        service = self.catalog.get(clinic_id, service_id)
        if service is None or not service.active:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.service.not_found")
        return ServiceSnapshot(
            service_id=service.id,
            description=service.description,
            unit_price=service.price,
        )
