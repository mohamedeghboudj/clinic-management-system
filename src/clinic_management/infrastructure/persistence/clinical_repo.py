"""PostgreSQL implementation of ``ClinicalRepository`` bound to M1's SQL transaction."""

from __future__ import annotations

from uuid import UUID

from clinic_management.application.clinical.codec import (
    decode_history_cursor,
    encode_history_cursor,
)
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.ports.clinical import ClinicalRepository
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.prescription import Prescription
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.infrastructure.persistence._clinical_mappers import (
    hydrate_amendment,
    hydrate_consultation,
    hydrate_entry,
    hydrate_entry_summary,
    hydrate_prescription,
)
from clinic_management.infrastructure.persistence.sql import (
    SqlSession,
    as_uuid,
    raise_mapped_db_error,
)

_CONSULTATION_SELECT = (
    "SELECT c.clinic_id, c.id, a.patient_id, c.appointment_id, a.doctor_id, "
    "c.note, c.created_at, c.updated_at, c.status, c.finalized_at, c.version "
    "FROM clinic_app.consultation c JOIN clinic_app.appointment a "
    "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE c.clinic_id = %s AND c.id = %s"
)

_GET_ENTRY_SQL = (
    "SELECT e.clinic_id, e.id, e.consultation_id, "
    "COALESCE(e.standalone_patient_id, a.patient_id) AS patient_id, "
    "e.author_id, e.kind, e.content, e.recorded_at FROM clinic_app.clinical_entry e "
    "LEFT JOIN clinic_app.consultation c ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
    "LEFT JOIN clinic_app.appointment a ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE e.clinic_id = %s AND e.id = %s"
)
_LIST_AMENDMENTS_SQL = (
    "SELECT am.clinic_id, am.id, am.entry_id, am.author_id, am.reason, "
    "am.replacement_content, am.recorded_at, "
    "COALESCE(e.standalone_patient_id, a.patient_id) AS patient_id FROM clinic_app.amendment am "
    "JOIN clinic_app.clinical_entry e ON e.clinic_id = am.clinic_id AND e.id = am.entry_id "
    "LEFT JOIN clinic_app.consultation c ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
    "LEFT JOIN clinic_app.appointment a ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE am.clinic_id = %s AND am.entry_id = %s ORDER BY am.recorded_at ASC, am.id ASC"
)
_GET_AMENDMENT_SQL = (
    "SELECT am.clinic_id, am.id, am.entry_id, am.author_id, am.reason, "
    "am.replacement_content, am.recorded_at, "
    "COALESCE(e.standalone_patient_id, a.patient_id) AS patient_id FROM clinic_app.amendment am "
    "JOIN clinic_app.clinical_entry e ON e.clinic_id = am.clinic_id AND e.id = am.entry_id "
    "LEFT JOIN clinic_app.consultation c ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
    "LEFT JOIN clinic_app.appointment a ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE am.clinic_id = %s AND am.id = %s"
)
_LIST_HISTORY_SQL = (
    "SELECT e.id, "
    "COALESCE(e.standalone_patient_id, a.patient_id) AS patient_id, "
    "e.kind, e.author_id, e.recorded_at, "
    "EXISTS (SELECT 1 FROM clinic_app.amendment am "
    "WHERE am.clinic_id = e.clinic_id AND am.entry_id = e.id) AS amended "
    "FROM clinic_app.clinical_entry e "
    "LEFT JOIN clinic_app.consultation c "
    "ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
    "LEFT JOIN clinic_app.appointment a "
    "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE e.clinic_id = %s AND COALESCE(e.standalone_patient_id, a.patient_id) = %s "
    "ORDER BY e.recorded_at DESC, e.id DESC LIMIT %s"
)
_LIST_HISTORY_CURSOR_SQL = (
    "SELECT e.id, "
    "COALESCE(e.standalone_patient_id, a.patient_id) AS patient_id, "
    "e.kind, e.author_id, e.recorded_at, "
    "EXISTS (SELECT 1 FROM clinic_app.amendment am "
    "WHERE am.clinic_id = e.clinic_id AND am.entry_id = e.id) AS amended "
    "FROM clinic_app.clinical_entry e "
    "LEFT JOIN clinic_app.consultation c "
    "ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
    "LEFT JOIN clinic_app.appointment a "
    "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
    "WHERE e.clinic_id = %s AND COALESCE(e.standalone_patient_id, a.patient_id) = %s "
    "AND (e.recorded_at, e.id) < (%s, %s) "
    "ORDER BY e.recorded_at DESC, e.id DESC LIMIT %s"
)


class PostgresClinicalRepository(ClinicalRepository):
    """Persist and load clinic-scoped clinical aggregates over M1's active transaction."""

    def __init__(self, conn: SqlSession, clinic_id: UUID) -> None:
        """Bind clinical persistence to the transaction-scoped PostgreSQL connection."""
        self.conn = conn
        self.clinic_id = clinic_id

    def _require_clinic(self, clinic_id: UUID) -> None:
        """Reject cross-clinic repository access before issuing SQL writes."""
        if clinic_id != self.clinic_id:
            raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")

    def get_consultation(self, clinic_id: UUID, consultation_id: UUID) -> Consultation | None:
        """Retrieve a consultation hydrated with patient and doctor from its appointment."""
        return self._fetch_consultation(clinic_id, consultation_id, lock=False)

    def get_consultation_for_update(
        self, clinic_id: UUID, consultation_id: UUID
    ) -> Consultation | None:
        """Retrieve and row-lock a consultation row inside the active unit of work."""
        return self._fetch_consultation(clinic_id, consultation_id, lock=True)

    def _fetch_consultation(
        self, clinic_id: UUID, consultation_id: UUID, *, lock: bool
    ) -> Consultation | None:
        """Load one consultation joined to its appointment, optionally locking the row."""
        if clinic_id != self.clinic_id:
            return None
        query = _CONSULTATION_SELECT + (" FOR UPDATE OF c" if lock else "")
        row = self.conn.execute(query, (clinic_id, consultation_id)).fetchone()
        return None if row is None else hydrate_consultation(row, clinic_id=clinic_id)

    def add_consultation(self, consultation: Consultation) -> None:
        """Insert a consultation row after verifying its linked appointment ownership."""
        self._require_clinic(consultation.clinic_id)
        appt = self.conn.execute(
            "SELECT patient_id, doctor_id FROM clinic_app.appointment "
            "WHERE clinic_id = %s AND id = %s",
            (consultation.clinic_id, consultation.appointment_id),
        ).fetchone()
        if appt is None:
            raise NotFoundError(code="NOT_FOUND", message_key="appointment.not_found")
        if (
            as_uuid(appt["patient_id"]) != consultation.patient_id
            or as_uuid(appt["doctor_id"]) != consultation.doctor_id
        ):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="clinical.consultation.appointment_mismatch",
            )
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.consultation "
                "(clinic_id, id, appointment_id, note, created_at, updated_at, status, "
                "finalized_at, version) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    consultation.clinic_id,
                    consultation.id,
                    consultation.appointment_id,
                    consultation.note,
                    consultation.created_at,
                    consultation.updated_at,
                    consultation.status.value,
                    consultation.finalized_at,
                    consultation.version,
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(
                exc,
                conflict_key="clinical.consultation.already_exists",
                not_found_key="appointment.not_found",
            )

    def save_consultation(self, consultation: Consultation, *, expected_version: int) -> None:
        """Update consultation state guarded by optimistic version check."""
        self._require_clinic(consultation.clinic_id)
        try:
            row = self.conn.execute(
                "UPDATE clinic_app.consultation "
                "SET note = %s, updated_at = %s, status = %s, finalized_at = %s, "
                "version = version + 1 "
                "WHERE clinic_id = %s AND id = %s AND version = %s "
                "RETURNING version",
                (
                    consultation.note,
                    consultation.updated_at,
                    consultation.status.value,
                    consultation.finalized_at,
                    consultation.clinic_id,
                    consultation.id,
                    expected_version,
                ),
            ).fetchone()
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(exc, conflict_key="clinical.consultation.version_stale")
        if row is not None:
            return
        exists = self.conn.execute(
            "SELECT 1 AS found FROM clinic_app.consultation WHERE clinic_id = %s AND id = %s",
            (consultation.clinic_id, consultation.id),
        ).fetchone()
        if exists is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        raise ConcurrencyError(
            code="STALE_VERSION",
            message_key="clinical.consultation.version_stale",
        )

    def append_entry(self, entry: ClinicalEntry) -> None:
        """Append an immutable clinical entry (linked to consultation or standalone patient)."""
        self._require_clinic(entry.clinic_id)
        standalone_patient: UUID | None = entry.patient_id
        if entry.consultation_id is not None:
            cons = self.get_consultation(entry.clinic_id, entry.consultation_id)
            if cons is None:
                raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
            if cons.patient_id != entry.patient_id:
                raise ValidationError(
                    code="INVALID_VALUE",
                    message_key="clinical.entry.patient_mismatch",
                )
            standalone_patient = None
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.clinical_entry "
                "(clinic_id, id, consultation_id, standalone_patient_id, author_id, kind, "
                "content, recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    entry.clinic_id,
                    entry.id,
                    entry.consultation_id,
                    standalone_patient,
                    entry.author_id,
                    entry.kind,
                    entry.content,
                    entry.recorded_at,
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(
                exc,
                conflict_key="clinical.entry.already_exists",
                not_found_key="clinical.entry.target_missing",
            )

    def append_amendment(self, amendment: ClinicalAmendment) -> None:
        """Append an immutable amendment targeting an existing entry of the same patient."""
        self._require_clinic(amendment.clinic_id)
        entry = self.get_entry(amendment.clinic_id, amendment.entry_id)
        if entry is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.entry.not_found")
        if not amendment.applies_to(entry):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="clinical.amendment.entry_mismatch",
            )
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.amendment "
                "(clinic_id, id, entry_id, author_id, reason, replacement_content, recorded_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    amendment.clinic_id,
                    amendment.id,
                    amendment.entry_id,
                    amendment.author_id,
                    amendment.reason,
                    amendment.replacement_content,
                    amendment.recorded_at,
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(
                exc,
                conflict_key="clinical.amendment.already_exists",
                not_found_key="clinical.entry.not_found",
            )

    def get_entry(self, clinic_id: UUID, entry_id: UUID) -> ClinicalEntry | None:
        """Retrieve an immutable clinical entry scoped to *clinic_id*."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(_GET_ENTRY_SQL, (clinic_id, entry_id)).fetchone()
        return None if row is None else hydrate_entry(row, clinic_id=clinic_id)

    def list_amendments(self, clinic_id: UUID, entry_id: UUID) -> tuple[ClinicalAmendment, ...]:
        """List amendments for an entry in ascending chronological order."""
        if clinic_id != self.clinic_id:
            return ()
        rows = self.conn.execute(_LIST_AMENDMENTS_SQL, (clinic_id, entry_id)).fetchall()
        return tuple(hydrate_amendment(row, clinic_id=clinic_id) for row in rows)

    def get_amendment(self, clinic_id: UUID, amendment_id: UUID) -> ClinicalAmendment | None:
        """Retrieve a single clinical amendment scoped to *clinic_id*."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(_GET_AMENDMENT_SQL, (clinic_id, amendment_id)).fetchone()
        return None if row is None else hydrate_amendment(row, clinic_id=clinic_id)

    def list_history(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        page: PageRequest,
    ) -> Page[ClinicalEntrySummary]:
        """Return reverse-chronological history summaries without querying clinical narrative."""
        cursor_bounds: tuple[object, UUID] | None = None
        if page.cursor is not None:
            cursor_bounds = decode_history_cursor(
                page.cursor, clinic_id=clinic_id, patient_id=patient_id
            )
        if clinic_id != self.clinic_id:
            return Page(items=(), next_cursor=None)
        if cursor_bounds is None:
            rows = list(
                self.conn.execute(
                    _LIST_HISTORY_SQL, (clinic_id, patient_id, page.limit + 1)
                ).fetchall()
            )
        else:
            cursor_ts, cursor_id = cursor_bounds
            rows = list(
                self.conn.execute(
                    _LIST_HISTORY_CURSOR_SQL,
                    (clinic_id, patient_id, cursor_ts, cursor_id, page.limit + 1),
                ).fetchall()
            )
        has_more = len(rows) > page.limit
        page_rows = rows[: page.limit]
        summaries = tuple(hydrate_entry_summary(row) for row in page_rows)
        next_cursor = None
        if has_more and page_rows:
            last = summaries[-1]
            next_cursor = encode_history_cursor(
                clinic_id, patient_id, recorded_at=last.recorded_at, entry_id=last.entry_id
            )
        return Page(items=summaries, next_cursor=next_cursor)

    def get_prescription(self, clinic_id: UUID, prescription_id: UUID) -> Prescription | None:
        """Retrieve a prescription and its ordered line items scoped to *clinic_id*."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT p.clinic_id, p.id, p.consultation_id, "
            "COALESCE(p.standalone_patient_id, a.patient_id) AS patient_id, "
            "COALESCE(p.standalone_doctor_id, a.doctor_id) AS doctor_id, "
            "p.status, p.issued_at, p.cancel_reason, p.cancelled_at, p.version "
            "FROM clinic_app.prescription p "
            "LEFT JOIN clinic_app.consultation c "
            "ON c.clinic_id = p.clinic_id AND c.id = p.consultation_id "
            "LEFT JOIN clinic_app.appointment a "
            "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
            "WHERE p.clinic_id = %s AND p.id = %s",
            (clinic_id, prescription_id),
        ).fetchone()
        if row is None:
            return None
        item_rows = self.conn.execute(
            "SELECT position, medication_name, strength, form, dose, route, frequency, "
            "duration, instructions "
            "FROM clinic_app.prescription_item "
            "WHERE clinic_id = %s AND prescription_id = %s ORDER BY position ASC",
            (clinic_id, prescription_id),
        ).fetchall()
        return hydrate_prescription(row, item_rows, clinic_id=clinic_id)

    def add_prescription(self, prescription: Prescription) -> None:
        """Insert a prescription header and all ordered items in the active transaction."""
        self._require_clinic(prescription.clinic_id)
        standalone_patient: UUID | None = prescription.patient_id
        standalone_doctor: UUID | None = prescription.doctor_id
        if prescription.consultation_id is not None:
            cons = self.get_consultation(prescription.clinic_id, prescription.consultation_id)
            if cons is None:
                raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
            if (
                cons.patient_id != prescription.patient_id
                or cons.doctor_id != prescription.doctor_id
            ):
                raise ValidationError(
                    code="INVALID_VALUE",
                    message_key="clinical.prescription.consultation_mismatch",
                )
            standalone_patient = None
            standalone_doctor = None
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.prescription "
                "(clinic_id, id, consultation_id, standalone_patient_id, standalone_doctor_id, "
                "status, issued_at, cancel_reason, cancelled_at, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    prescription.clinic_id,
                    prescription.id,
                    prescription.consultation_id,
                    standalone_patient,
                    standalone_doctor,
                    prescription.status.value,
                    prescription.issued_at,
                    prescription.cancel_reason,
                    prescription.cancelled_at,
                    prescription.version,
                ),
            )
            self._insert_items(prescription, start_position=0)
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(
                exc,
                conflict_key="clinical.prescription.already_exists",
                not_found_key="clinical.consultation.not_found",
            )

    def save_prescription(self, prescription: Prescription, *, expected_version: int) -> None:
        """Persist prescription lifecycle transitions guarded by optimistic versioning."""
        self._require_clinic(prescription.clinic_id)
        existing = self.get_prescription(prescription.clinic_id, prescription.id)
        if existing is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.prescription.not_found")
        if existing.version != expected_version:
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="clinical.prescription.version_stale",
            )
        existing_items = existing.items()
        target_items = prescription.items()
        if (
            len(target_items) < len(existing_items)
            or target_items[: len(existing_items)] != existing_items
        ):
            raise ConflictError(
                code="CONFLICT",
                message_key="clinical.prescription.items.immutable_order",
            )
        try:
            updated = self.conn.execute(
                "UPDATE clinic_app.prescription "
                "SET status = %s, issued_at = %s, cancel_reason = %s, cancelled_at = %s, "
                "version = version + 1 "
                "WHERE clinic_id = %s AND id = %s AND version = %s "
                "RETURNING version",
                (
                    prescription.status.value,
                    prescription.issued_at,
                    prescription.cancel_reason,
                    prescription.cancelled_at,
                    prescription.clinic_id,
                    prescription.id,
                    expected_version,
                ),
            ).fetchone()
            if updated is None:
                raise ConcurrencyError(
                    code="STALE_VERSION",
                    message_key="clinical.prescription.version_stale",
                )
            if len(target_items) > len(existing_items):
                self._insert_items(prescription, start_position=len(existing_items))
        except ConcurrencyError:
            raise
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(exc, conflict_key="clinical.prescription.version_stale")

    def _insert_items(self, prescription: Prescription, *, start_position: int) -> None:
        """Insert ordered prescription items from *start_position* onward."""
        items = prescription.items()
        for position in range(start_position, len(items)):
            item = items[position]
            self.conn.execute(
                "INSERT INTO clinic_app.prescription_item "
                "(clinic_id, prescription_id, position, medication_name, strength, form, "
                "dose, route, frequency, duration, instructions) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    prescription.clinic_id,
                    prescription.id,
                    position,
                    item.medication.name,
                    item.medication.strength,
                    item.medication.form,
                    item.dose,
                    item.route,
                    item.frequency,
                    item.duration,
                    item.instructions,
                ),
            )
