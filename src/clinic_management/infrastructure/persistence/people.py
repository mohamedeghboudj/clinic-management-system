"""PostgreSQL repositories for Person, Patient, StaffProfile, and DoctorProfile."""

from __future__ import annotations

import base64
import binascii
import json
from uuid import UUID

from psycopg import errors as db_errors
from psycopg.rows import DictRow

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.ports.people import (
    PatientRepository,
    PersonRepository,
    StaffRepository,
)
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.shared.address import Address
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.infrastructure.persistence.postgres import Session


def _contact_from_row(phone: object, email: object) -> ContactInfo:
    """Build a ContactInfo value object from nullable database columns."""
    return ContactInfo(
        phone=str(phone) if phone is not None else None,
        email=str(email) if email is not None else None,
    )


def _address_from_row(row: DictRow) -> Address | None:
    """Build an optional Address value object from nullable database columns."""
    if row["address_line1"] is None:
        return None
    return Address(
        line1=str(row["address_line1"]),
        city=str(row["city"]),
        region=str(row["region"]) if row["region"] is not None else None,
        postal_code=str(row["postal_code"]) if row["postal_code"] is not None else None,
        country_code=str(row["country_code"]),
    )


def _person_from_row(row: DictRow) -> Person:
    """Map a database row to a Person domain entity."""
    return Person(
        id=row["id"],
        version=int(row["version"]),
        given_name=str(row["given_name"]),
        family_name=str(row["family_name"]),
        birth_date=row["birth_date"],
        contact=_contact_from_row(row["phone"], row["email"]),
        address=_address_from_row(row),
    )


def _patient_from_row(row: DictRow) -> Patient:
    """Map a database row to a Patient domain entity."""
    emergency = _contact_from_row(row["emergency_phone"], row["emergency_email"])
    return Patient(
        id=row["id"],
        version=int(row["version"]),
        clinic_id=row["clinic_id"],
        person_id=row["person_id"],
        patient_number=str(row["patient_number"]),
        emergency_contact=None if emergency.is_empty() else emergency,
        archived_at=row["archived_at"],
    )


def _encode_cursor(clinic_id: UUID, query: str, patient_number: str, patient_id: UUID) -> str:
    """Encode a clinic- and query-bound keyset pagination cursor."""
    payload = json.dumps(
        {"c": str(clinic_id), "q": query, "n": patient_number, "i": str(patient_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def _decode_cursor(cursor: str, *, clinic_id: UUID, query: str) -> tuple[str, UUID]:
    """Decode and validate a keyset cursor against the current clinic and search query."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("c") != str(clinic_id) or data.get("q") != query:
            raise ValueError("Cursor scope mismatch")
        number = str(data["n"])
        patient_id = UUID(str(data["i"]))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid") from exc
    return number, patient_id


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards in user search terms."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresPersonRepository(PersonRepository):
    """Transaction-scoped PostgreSQL repository for Person entities."""

    def __init__(self, conn: Session, clinic_id: UUID) -> None:
        """Bind the repository to the caller's active transaction and clinic."""
        self.conn = conn
        self.clinic_id = clinic_id

    def get(self, clinic_id: UUID, person_id: UUID) -> Person | None:
        """Retrieve a Person only when linked to a patient or staff profile in this clinic."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT p.id, p.given_name, p.family_name, p.birth_date, p.phone, p.email, "
            "p.address_line1, p.city, p.region, p.postal_code, p.country_code, p.version "
            "FROM clinic_app.person p "
            "WHERE p.id = %s AND ("
            "  EXISTS (SELECT 1 FROM clinic_app.patient pt "
            "          WHERE pt.clinic_id = %s AND pt.person_id = p.id) "
            "  OR EXISTS (SELECT 1 FROM clinic_app.staff st "
            "             WHERE st.clinic_id = %s AND st.person_id = p.id)"
            ")",
            (person_id, clinic_id, clinic_id),
        ).fetchone()
        return _person_from_row(row) if row else None

    def add(self, person: Person) -> None:
        """Persist a new Person entity on the active transaction."""
        addr = person.address
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.person "
                "(id, given_name, family_name, birth_date, phone, email, "
                "address_line1, city, region, postal_code, country_code, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    person.id,
                    person.given_name,
                    person.family_name,
                    person.birth_date,
                    person.contact.phone,
                    person.contact.email,
                    addr.line1 if addr else None,
                    addr.city if addr else None,
                    addr.region if addr else None,
                    addr.postal_code if addr else None,
                    addr.country_code if addr else None,
                    person.version,
                ),
            )
        except db_errors.UniqueViolation as exc:
            raise ConflictError(code="CONFLICT", message_key="person.duplicate") from exc

    def save(self, person: Person, *, expected_version: int) -> None:
        """Update an existing Person with optimistic concurrency verification."""
        addr = person.address
        cursor = self.conn.execute(
            "UPDATE clinic_app.person SET given_name = %s, family_name = %s, birth_date = %s, "
            "phone = %s, email = %s, address_line1 = %s, city = %s, region = %s, "
            "postal_code = %s, country_code = %s, version = version + 1 "
            "WHERE id = %s AND version = %s",
            (
                person.given_name,
                person.family_name,
                person.birth_date,
                person.contact.phone,
                person.contact.email,
                addr.line1 if addr else None,
                addr.city if addr else None,
                addr.region if addr else None,
                addr.postal_code if addr else None,
                addr.country_code if addr else None,
                person.id,
                expected_version,
            ),
        )
        if cursor.rowcount == 0:
            exists = self.conn.execute(
                "SELECT 1 FROM clinic_app.person WHERE id = %s", (person.id,)
            ).fetchone()
            if exists:
                raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
            raise NotFoundError(code="NOT_FOUND", message_key="person.not_found")


class PostgresPatientRepository(PatientRepository):
    """Transaction-scoped PostgreSQL repository for Patient entities."""

    def __init__(self, conn: Session, clinic_id: UUID) -> None:
        """Bind the repository to the caller's active transaction and clinic."""
        self.conn = conn
        self.clinic_id = clinic_id

    def get(self, clinic_id: UUID, patient_id: UUID) -> Patient | None:
        """Retrieve a Patient scoped to the given clinic."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT clinic_id, id, person_id, patient_number, emergency_phone, "
            "emergency_email, archived_at, version "
            "FROM clinic_app.patient WHERE clinic_id = %s AND id = %s",
            (clinic_id, patient_id),
        ).fetchone()
        return _patient_from_row(row) if row else None

    def add(self, patient: Patient) -> None:
        """Persist a new clinic-scoped Patient entity."""
        if patient.clinic_id != self.clinic_id:
            raise ValueError("Patient clinic mismatch")
        emergency = patient.emergency_contact
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.patient "
                "(clinic_id, id, person_id, patient_number, emergency_phone, "
                "emergency_email, archived_at, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    patient.clinic_id,
                    patient.id,
                    patient.person_id,
                    patient.patient_number,
                    emergency.phone if emergency else None,
                    emergency.email if emergency else None,
                    patient.archived_at,
                    patient.version,
                ),
            )
        except db_errors.UniqueViolation as exc:
            raise ConflictError(code="CONFLICT", message_key="patient.duplicate") from exc

    def save(self, patient: Patient, *, expected_version: int) -> None:
        """Update permitted mutable fields on an existing Patient."""
        if patient.clinic_id != self.clinic_id:
            raise ValueError("Patient clinic mismatch")
        emergency = patient.emergency_contact
        cursor = self.conn.execute(
            "UPDATE clinic_app.patient SET emergency_phone = %s, emergency_email = %s, "
            "archived_at = %s, version = version + 1 "
            "WHERE clinic_id = %s AND id = %s AND version = %s",
            (
                emergency.phone if emergency else None,
                emergency.email if emergency else None,
                patient.archived_at,
                patient.clinic_id,
                patient.id,
                expected_version,
            ),
        )
        if cursor.rowcount == 0:
            exists = self.conn.execute(
                "SELECT 1 FROM clinic_app.patient WHERE clinic_id = %s AND id = %s",
                (patient.clinic_id, patient.id),
            ).fetchone()
            if exists:
                raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
            raise NotFoundError(code="NOT_FOUND", message_key="patient.not_found")

    def search(
        self,
        clinic_id: UUID,
        query: str,
        page: PageRequest,
    ) -> Page[PatientSummary]:
        """Search active clinic patients with stable cursor-bounded pagination."""
        if clinic_id != self.clinic_id:
            return Page(items=(), next_cursor=None)
        normalized = query.strip()
        pattern = f"%{_escape_like(normalized)}%"
        cursor_number: str | None = None
        cursor_id: UUID | None = None
        if page.cursor is not None:
            cursor_number, cursor_id = _decode_cursor(
                page.cursor, clinic_id=clinic_id, query=normalized
            )
        sql = (
            "SELECT pt.id, pt.patient_number, p.given_name, p.family_name, p.phone, pt.version "
            "FROM clinic_app.patient pt "
            "JOIN clinic_app.person p ON p.id = pt.person_id "
            "WHERE pt.clinic_id = %s "
            "  AND pt.archived_at IS NULL "
            "  AND (%s = '' OR ("
            "    pt.patient_number ILIKE %s ESCAPE '\\' "
            "    OR p.given_name ILIKE %s ESCAPE '\\' "
            "    OR p.family_name ILIKE %s ESCAPE '\\' "
            "    OR (p.given_name || ' ' || p.family_name) ILIKE %s ESCAPE '\\'"
            "  )) "
            "  AND (%s::text IS NULL OR (pt.patient_number, pt.id) > (%s, %s)) "
            "ORDER BY pt.patient_number ASC, pt.id ASC "
            "LIMIT %s"
        )
        params = (
            clinic_id,
            normalized,
            pattern,
            pattern,
            pattern,
            pattern,
            cursor_number,
            cursor_number,
            cursor_id,
            page.limit + 1,
        )
        rows = self.conn.execute(sql, params).fetchall()
        has_more = len(rows) > page.limit
        page_rows = rows[: page.limit]
        items = tuple(
            PatientSummary(
                patient_id=row["id"],
                patient_number=str(row["patient_number"]),
                display_name=f"{row['given_name']} {row['family_name']}",
                phone=str(row["phone"]) if row["phone"] is not None else None,
                version=int(row["version"]),
            )
            for row in page_rows
        )
        next_cursor = (
            _encode_cursor(clinic_id, normalized, items[-1].patient_number, items[-1].patient_id)
            if has_more and items
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    def next_patient_number(self, clinic_id: UUID) -> str:
        """Allocate the next sequential clinic-scoped patient number."""
        if clinic_id != self.clinic_id:
            raise ValueError("Patient clinic mismatch")
        row = self.conn.execute(
            "SELECT COUNT(*) AS total FROM clinic_app.patient WHERE clinic_id = %s",
            (clinic_id,),
        ).fetchone()
        seq = (int(row["total"]) if row else 0) + 1
        return f"PAT-{seq:06d}"


class PostgresStaffRepository(StaffRepository):
    """Transaction-scoped PostgreSQL repository for StaffProfile and DoctorProfile."""

    def __init__(self, conn: Session, clinic_id: UUID) -> None:
        """Bind the repository to the caller's active transaction and clinic."""
        self.conn = conn
        self.clinic_id = clinic_id

    def get(self, clinic_id: UUID, staff_id: UUID) -> StaffProfile | None:
        """Retrieve a StaffProfile scoped to the given clinic."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT clinic_id, id, person_id, staff_number, hired_on, active, version "
            "FROM clinic_app.staff WHERE clinic_id = %s AND id = %s",
            (clinic_id, staff_id),
        ).fetchone()
        if not row:
            return None
        return StaffProfile(
            id=row["id"],
            version=int(row["version"]),
            clinic_id=row["clinic_id"],
            person_id=row["person_id"],
            staff_number=str(row["staff_number"]),
            hired_on=row["hired_on"],
            active=bool(row["active"]),
        )

    def get_doctor(self, clinic_id: UUID, doctor_id: UUID) -> DoctorProfile | None:
        """Retrieve a DoctorProfile scoped to the given clinic."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT clinic_id, id, staff_id, specialty, licence_number, active, version "
            "FROM clinic_app.doctor WHERE clinic_id = %s AND id = %s",
            (clinic_id, doctor_id),
        ).fetchone()
        if not row:
            return None
        return DoctorProfile(
            id=row["id"],
            version=int(row["version"]),
            clinic_id=row["clinic_id"],
            staff_id=row["staff_id"],
            specialty=str(row["specialty"]),
            licence_number=str(row["licence_number"]),
            active=bool(row["active"]),
        )

    def add(self, staff: StaffProfile) -> None:
        """Persist a new clinic-scoped StaffProfile."""
        if staff.clinic_id != self.clinic_id:
            raise ValueError("Staff clinic mismatch")
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.staff "
                "(clinic_id, id, person_id, staff_number, hired_on, active, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    staff.clinic_id,
                    staff.id,
                    staff.person_id,
                    staff.staff_number,
                    staff.hired_on,
                    staff.active,
                    staff.version,
                ),
            )
        except db_errors.UniqueViolation as exc:
            raise ConflictError(code="CONFLICT", message_key="staff.duplicate") from exc

    def add_doctor(self, doctor: DoctorProfile) -> None:
        """Persist a new clinic-scoped DoctorProfile."""
        if doctor.clinic_id != self.clinic_id:
            raise ValueError("Doctor clinic mismatch")
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.doctor "
                "(clinic_id, id, staff_id, specialty, licence_number, active, version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    doctor.clinic_id,
                    doctor.id,
                    doctor.staff_id,
                    doctor.specialty,
                    doctor.licence_number,
                    doctor.active,
                    doctor.version,
                ),
            )
        except db_errors.UniqueViolation as exc:
            raise ConflictError(code="CONFLICT", message_key="doctor.duplicate") from exc

    def save(self, staff: StaffProfile, *, expected_version: int) -> None:
        """Update an existing StaffProfile with optimistic concurrency verification."""
        if staff.clinic_id != self.clinic_id:
            raise ValueError("Staff clinic mismatch")
        cursor = self.conn.execute(
            "UPDATE clinic_app.staff SET staff_number = %s, hired_on = %s, active = %s, "
            "version = version + 1 WHERE clinic_id = %s AND id = %s AND version = %s",
            (
                staff.staff_number,
                staff.hired_on,
                staff.active,
                staff.clinic_id,
                staff.id,
                expected_version,
            ),
        )
        if cursor.rowcount == 0:
            exists = self.conn.execute(
                "SELECT 1 FROM clinic_app.staff WHERE clinic_id = %s AND id = %s",
                (staff.clinic_id, staff.id),
            ).fetchone()
            if exists:
                raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
            raise NotFoundError(code="NOT_FOUND", message_key="staff.not_found")

    def save_doctor(self, doctor: DoctorProfile, *, expected_version: int) -> None:
        """Update an existing DoctorProfile with optimistic concurrency verification."""
        if doctor.clinic_id != self.clinic_id:
            raise ValueError("Doctor clinic mismatch")
        cursor = self.conn.execute(
            "UPDATE clinic_app.doctor SET specialty = %s, licence_number = %s, active = %s, "
            "version = version + 1 WHERE clinic_id = %s AND id = %s AND version = %s",
            (
                doctor.specialty,
                doctor.licence_number,
                doctor.active,
                doctor.clinic_id,
                doctor.id,
                expected_version,
            ),
        )
        if cursor.rowcount == 0:
            exists = self.conn.execute(
                "SELECT 1 FROM clinic_app.doctor WHERE clinic_id = %s AND id = %s",
                (doctor.clinic_id, doctor.id),
            ).fetchone()
            if exists:
                raise ConcurrencyError(code="STALE_VERSION", message_key="entity.version.stale")
            raise NotFoundError(code="NOT_FOUND", message_key="doctor.not_found")
