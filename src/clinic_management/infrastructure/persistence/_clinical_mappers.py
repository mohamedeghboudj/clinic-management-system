"""Row-to-domain hydration helpers for PostgreSQL clinical persistence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus, PrescriptionStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import Prescription, PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.shared.errors import PersistenceError
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence.sql import as_utc, as_uuid


def _require_str(row: Mapping[str, Any], field: str) -> str:
    """Extract a required text column from a SQL row mapping."""
    val = row.get(field)
    if not isinstance(val, str):
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.corrupt_text",
        )
    return val


def _optional_str(row: Mapping[str, Any], field: str) -> str | None:
    """Extract a nullable text column from a SQL row mapping."""
    val = row.get(field)
    if val is not None and not isinstance(val, str):
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.corrupt_text",
        )
    return val


def _require_int(row: Mapping[str, Any], field: str) -> int:
    """Extract a required integer column from a SQL row mapping."""
    val = row.get(field)
    if type(val) is not int:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.corrupt_int",
        )
    return val


def hydrate_consultation(row: Mapping[str, Any], *, clinic_id: UUID) -> Consultation:
    """Rehydrate a ``Consultation`` aggregate from a joined consultation/appointment row."""
    row_clinic = as_uuid(row["clinic_id"])
    if row_clinic != clinic_id:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.tenant_mismatch",
        )
    finalized_raw = row.get("finalized_at")
    return Consultation(
        id=as_uuid(row["id"]),
        clinic_id=row_clinic,
        patient_id=as_uuid(row["patient_id"]),
        appointment_id=as_uuid(row["appointment_id"]),
        doctor_id=as_uuid(row["doctor_id"]),
        note=_require_str(row, "note"),
        created_at=as_utc(row["created_at"]),
        updated_at=as_utc(row["updated_at"]),
        status=ConsultationStatus(_require_str(row, "status")),
        finalized_at=None if finalized_raw is None else as_utc(finalized_raw),
        version=_require_int(row, "version"),
    )


def hydrate_entry(row: Mapping[str, Any], *, clinic_id: UUID) -> ClinicalEntry:
    """Rehydrate an immutable ``ClinicalEntry`` from a SQL row."""
    row_clinic = as_uuid(row["clinic_id"])
    if row_clinic != clinic_id:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.tenant_mismatch",
        )
    consultation_raw = row.get("consultation_id")
    return ClinicalEntry(
        id=as_uuid(row["id"]),
        clinic_id=row_clinic,
        patient_id=as_uuid(row["patient_id"]),
        consultation_id=None if consultation_raw is None else as_uuid(consultation_raw),
        author_id=as_uuid(row["author_id"]),
        kind=_require_str(row, "kind"),
        content=_require_str(row, "content"),
        recorded_at=as_utc(row["recorded_at"]),
    )


def hydrate_amendment(row: Mapping[str, Any], *, clinic_id: UUID) -> ClinicalAmendment:
    """Rehydrate an immutable ``ClinicalAmendment`` from a joined amendment row."""
    row_clinic = as_uuid(row["clinic_id"])
    if row_clinic != clinic_id:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.tenant_mismatch",
        )
    return ClinicalAmendment(
        id=as_uuid(row["id"]),
        clinic_id=row_clinic,
        patient_id=as_uuid(row["patient_id"]),
        entry_id=as_uuid(row["entry_id"]),
        author_id=as_uuid(row["author_id"]),
        reason=_require_str(row, "reason"),
        replacement_content=_require_str(row, "replacement_content"),
        recorded_at=as_utc(row["recorded_at"]),
    )


def hydrate_entry_summary(row: Mapping[str, Any]) -> ClinicalEntrySummary:
    """Project a history index row (without content) into ``ClinicalEntrySummary``."""
    return ClinicalEntrySummary(
        entry_id=as_uuid(row["id"]),
        patient_id=as_uuid(row["patient_id"]),
        kind=_require_str(row, "kind"),
        author_id=as_uuid(row["author_id"]),
        recorded_at=as_utc(row["recorded_at"]),
        amended=bool(row["amended"]),
    )


def hydrate_prescription_item(row: Mapping[str, Any]) -> PrescriptionItem:
    """Rehydrate one ordered ``PrescriptionItem`` from a ``prescription_item`` row."""
    return PrescriptionItem(
        medication=Medication(
            name=_require_str(row, "medication_name"),
            strength=_optional_str(row, "strength"),
            form=_optional_str(row, "form"),
        ),
        dose=_require_str(row, "dose"),
        route=_require_str(row, "route"),
        frequency=_require_str(row, "frequency"),
        duration=_require_str(row, "duration"),
        instructions=_optional_str(row, "instructions"),
    )


def hydrate_prescription(
    row: Mapping[str, Any],
    item_rows: Sequence[Mapping[str, Any]],
    *,
    clinic_id: UUID,
) -> Prescription:
    """Rehydrate a ``Prescription`` aggregate and its ordered ``PrescriptionItem`` rows."""
    row_clinic = as_uuid(row["clinic_id"])
    if row_clinic != clinic_id:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.tenant_mismatch",
        )
    cons_raw = row.get("consultation_id")
    issued_raw = row.get("issued_at")
    cancelled_raw = row.get("cancelled_at")
    return Prescription(
        id=as_uuid(row["id"]),
        clinic_id=row_clinic,
        patient_id=as_uuid(row["patient_id"]),
        doctor_id=as_uuid(row["doctor_id"]),
        consultation_id=None if cons_raw is None else as_uuid(cons_raw),
        status=PrescriptionStatus(_require_str(row, "status")),
        issued_at=None if issued_raw is None else as_utc(issued_raw),
        cancel_reason=_optional_str(row, "cancel_reason"),
        cancelled_at=None if cancelled_raw is None else as_utc(cancelled_raw),
        version=_require_int(row, "version"),
        items=tuple(hydrate_prescription_item(item_row) for item_row in item_rows),
    )


def hydrate_service_item(row: Mapping[str, Any], *, clinic_id: UUID) -> ServiceCatalogItem:
    """Rehydrate a ``ServiceCatalogItem`` from a ``clinic_app.service`` row."""
    row_clinic = as_uuid(row["clinic_id"])
    if row_clinic != clinic_id:
        raise PersistenceError(
            code="PERSISTENCE_FAILURE",
            message_key="clinical.persistence.tenant_mismatch",
        )
    duration_raw = row.get("duration_minutes")
    duration = _require_int(row, "duration_minutes") if duration_raw is not None else None
    raw_price = row["price"]
    price_dec = raw_price if isinstance(raw_price, Decimal) else Decimal(str(raw_price))
    return ServiceCatalogItem(
        id=as_uuid(row["id"]),
        clinic_id=row_clinic,
        code=_require_str(row, "code"),
        description=_require_str(row, "description"),
        price=Money(
            amount=price_dec.quantize(Decimal("0.01")),
            currency=_require_str(row, "currency"),
        ),
        duration_minutes=duration,
        active=bool(row["active"]),
        version=_require_int(row, "version"),
    )
