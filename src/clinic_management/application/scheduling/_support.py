"""Transaction protocols, digest, audit and validation helpers for scheduling."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Protocol, Self
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import BookingResource, CommandContext
from clinic_management.application.ports.audit import AuditRecord
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.people import PatientRepository, StaffRepository
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.unit_of_work import UnitOfWork
from clinic_management.application.ports.visit_transaction import ReceiptRepository
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.shared.errors import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.time_slot import TimeSlot


class SchedulingResourcesReader(Protocol):
    """Read-only scheduling lookups for doctor resources and calendar exceptions."""

    def list_doctors(
        self, clinic_id: UUID, page: PageRequest, *, staff_id: UUID | None = None
    ) -> Page[BookingResource]:
        """Return a paginated list of active doctors in the clinic.

        Args:
            clinic_id: Owning clinic identifier.
            page: Bounded pagination parameters.
            staff_id: Limit the projection to this assigned clinician if supplied.

        Returns:
            A page of active doctor ``BookingResource`` projections.
        """
        ...

    def find_exceptions(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID,
        room_id: UUID,
    ) -> tuple[ScheduleException, ...]:
        """Return doctor or room exceptions overlapping ``slot``.

        Args:
            clinic_id: Owning clinic identifier.
            slot: Target appointment time interval.
            doctor_id: Target doctor identifier.
            room_id: Target room identifier.

        Returns:
            Overlapping schedule exceptions for the doctor or room.
        """
        ...


class SchedulingTransaction(UnitOfWork, Protocol):
    """Transaction boundary exposing repositories needed by ``BookingService``."""

    def __enter__(self) -> Self:
        """Enter the transaction scope and return this unit of work."""
        ...

    @property
    def receipts(self) -> ReceiptRepository:
        """Return the transaction-scoped idempotency receipt repository."""
        ...

    @property
    def clinics(self) -> ClinicRepository:
        """Return the transaction-scoped clinic repository."""
        ...

    @property
    def rooms(self) -> RoomRepository:
        """Return the transaction-scoped room repository."""
        ...

    @property
    def appointments(self) -> AppointmentRepository:
        """Return the transaction-scoped appointment repository."""
        ...

    @property
    def patients(self) -> PatientRepository:
        """Return the transaction-scoped patient repository."""
        ...

    @property
    def staff(self) -> StaffRepository:
        """Return the transaction-scoped staff repository."""
        ...


type TransactionFactory = Callable[..., SchedulingTransaction]


def digest_payload(operation: str, payload: dict[str, object]) -> bytes:
    """Compute a deterministic SHA-256 digest of a canonical command payload.

    Args:
        operation: Qualified operation identifier.
        payload: Canonical JSON-serializable command parameters.

    Returns:
        32-byte SHA-256 digest.
    """
    encoded = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def audit_entry(
    ctx: CommandContext,
    *,
    ids: IdGenerator,
    action: str,
    resource_id: UUID,
    occurred_at: datetime,
) -> AuditRecord:
    """Build an immutable audit record for a committed scheduling command.

    Args:
        ctx: Verified command context.
        ids: Deterministic identifier generator.
        action: Machine-readable audit action name.
        resource_id: Affected appointment identifier.
        occurred_at: Authoritative UTC timestamp.

    Returns:
        An ``AuditEntry`` matching the shared ``AuditRecord`` protocol.
    """
    return AuditEntry(
        id=ids.new_id(),
        clinic_id=ctx.principal.clinic_id,
        actor_id=ctx.principal.account_id,
        action=action,
        resource_type="Appointment",
        resource_id=resource_id,
        outcome="SUCCESS",
        occurred_at=occurred_at,
        correlation_id=ctx.correlation_id,
    )


def require_active_clinic(tx: SchedulingTransaction, clinic_id: UUID) -> Clinic:
    """Load the clinic and ensure it is active."""
    clinic = tx.clinics.get(clinic_id)
    if clinic is None:
        raise NotFoundError(code="NOT_FOUND", message_key="clinic.not_found")
    if not clinic.active:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="clinic.inactive",
            safe_details={"field": "clinic_id"},
        )
    return clinic


def require_bookable_room(tx: SchedulingTransaction, clinic_id: UUID, room_id: UUID) -> Room:
    """Load the room and ensure it is bookable."""
    room = tx.rooms.get(clinic_id, room_id)
    if room is None:
        raise NotFoundError(code="NOT_FOUND", message_key="room.not_found")
    if not room.is_bookable():
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="room.not_bookable",
            safe_details={"field": "room_id"},
        )
    return room


def validate_bookable_resources(
    tx: SchedulingTransaction,
    *,
    clinic_id: UUID,
    patient_id: UUID,
    doctor_id: UUID,
    room_id: UUID,
    slot: TimeSlot,
    reader: SchedulingResourcesReader | None,
    exclude_id: UUID | None = None,
) -> None:
    """Validate clinic hours, active resources, exceptions and slot overlaps."""
    clinic = require_active_clinic(tx, clinic_id)
    if not clinic.opening_hours.covers(slot):
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="scheduling.outside_opening_hours",
        )
    require_bookable_room(tx, clinic_id, room_id)
    doctor = tx.staff.get_doctor(clinic_id, doctor_id)
    if doctor is None:
        raise NotFoundError(code="NOT_FOUND", message_key="doctor.not_found")
    if not doctor.active:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="doctor.inactive",
            safe_details={"field": "doctor_id"},
        )
    patient = tx.patients.get(clinic_id, patient_id)
    if patient is None:
        raise NotFoundError(code="NOT_FOUND", message_key="patient.not_found")
    if not patient.is_active():
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="patient.archived",
            safe_details={"field": "patient_id"},
        )
    if reader is not None and reader.find_exceptions(
        clinic_id, slot, doctor_id=doctor_id, room_id=room_id
    ):
        raise ConflictError(
            code="APPOINTMENT_OVERLAP",
            message_key="scheduling.resource_exception",
        )
    overlaps = tx.appointments.find_overlaps(
        clinic_id,
        slot,
        doctor_id=doctor_id,
        room_id=room_id,
        exclude_id=exclude_id,
    )
    if overlaps:
        raise ConflictError(
            code="APPOINTMENT_OVERLAP",
            message_key="scheduling.appointment_overlap",
        )
