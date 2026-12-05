"""Application scheduling service implementing BookingWorkflow."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal, Protocol, Self
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import (
    BookingResource,
    CommandContext,
    CommandReceipt,
)
from clinic_management.application.ports.audit import AuditRecord
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.events import EventPublisher
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.people import PatientRepository, StaffRepository
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.unit_of_work import UnitOfWork
from clinic_management.application.ports.visit import BookingWorkflow
from clinic_management.application.ports.visit_transaction import ReceiptRepository
from clinic_management.application.scheduling.auth import (
    authorize_scheduling,
    default_scheduling_policy,
)
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.domain.shared.time_slot import TimeSlot


class SchedulingResourcesReader(Protocol):
    """Read-only scheduling lookups for doctor resources and calendar exceptions."""

    def list_doctors(self, clinic_id: UUID, page: PageRequest) -> Page[BookingResource]:
        """Return a paginated list of active doctors in the clinic.

        Args:
            clinic_id: Owning clinic identifier.
            page: Bounded pagination parameters.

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


def _digest_payload(operation: str, payload: dict[str, object]) -> bytes:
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


def _audit_entry(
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


class BookingService(BookingWorkflow):
    """Application workflow implementing all ``BookingWorkflow`` operations."""

    def __init__(
        self,
        transactions: TransactionFactory,
        clock: Clock,
        ids: IdGenerator,
        *,
        policy: AccessPolicy | None = None,
        publisher: EventPublisher | None = None,
        resources_reader: Callable[[SchedulingTransaction], SchedulingResourcesReader | None]
        | None = None,
    ) -> None:
        """Initialize the booking workflow with injected infrastructure ports.

        Args:
            transactions: Factory opening a ``SchedulingTransaction`` for a clinic.
            clock: Authoritative UTC clock.
            ids: Identifier generator for new appointments, audits and events.
            policy: Optional access policy (defaults to ``default_scheduling_policy()``).
            publisher: Optional post-commit event publisher.
            resources_reader: Optional extractor providing doctor/exception queries.
        """
        self._transactions = transactions
        self._clock = clock
        self._ids = ids
        self._policy = policy if policy is not None else default_scheduling_policy()
        self._publisher = publisher
        self._resources_reader = resources_reader

    def book(
        self,
        ctx: CommandContext,
        *,
        patient_id: UUID,
        doctor_id: UUID,
        room_id: UUID,
        slot: TimeSlot,
    ) -> CommandReceipt:
        """Book an available clinic doctor and room in one transaction."""
        authorize_scheduling(self._policy, ctx.principal, Permission.APPOINTMENT_WRITE)
        operation = "BookingWorkflow.book"
        digest = _digest_payload(
            operation,
            {
                "clinic_id": str(ctx.principal.clinic_id),
                "patient_id": str(patient_id),
                "doctor_id": str(doctor_id),
                "room_id": str(room_id),
                "start": slot.start.isoformat(),
                "end": slot.end.isoformat(),
            },
        )
        pending_event: DomainEvent | None = None
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            existing = tx.receipts.lock_and_find(ctx, operation=operation, digest=digest)
            if existing is not None:
                return existing
            clinic_id = ctx.principal.clinic_id
            self._validate_bookable_resources(
                tx,
                clinic_id=clinic_id,
                patient_id=patient_id,
                doctor_id=doctor_id,
                room_id=room_id,
                slot=slot,
            )
            now = self._clock.now()
            appointment = Appointment(
                id=self._ids.new_id(),
                clinic_id=clinic_id,
                patient_id=patient_id,
                doctor_id=doctor_id,
                room_id=room_id,
                slot=slot,
                updated_at=now,
            )
            tx.appointments.add(appointment)
            receipt = CommandReceipt(
                key=ctx.key,
                operation=operation,
                resource_id=appointment.id,
                resource_version=appointment.version,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            tx.stage_audit(
                _audit_entry(
                    ctx,
                    ids=self._ids,
                    action="APPOINTMENT_BOOKED",
                    resource_id=appointment.id,
                    occurred_at=now,
                )
            )
            pending_event = DomainEvent(
                event_id=self._ids.new_id(),
                event_type="APPOINTMENT_BOOKED",
                clinic_id=clinic_id,
                entity_id=appointment.id,
                entity_version=appointment.version,
                actor_id=ctx.principal.account_id,
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
            tx.stage_event(pending_event)
            tx.commit()
        self._publish_best_effort(pending_event)
        return receipt

    def check_in(
        self, ctx: CommandContext, *, appointment_id: UUID, expected_version: int
    ) -> CommandReceipt:
        """Check in a scheduled patient using the observed version."""
        authorize_scheduling(self._policy, ctx.principal, Permission.APPOINTMENT_WRITE)
        operation = "BookingWorkflow.check_in"
        digest = _digest_payload(
            operation,
            {
                "clinic_id": str(ctx.principal.clinic_id),
                "appointment_id": str(appointment_id),
                "expected_version": expected_version,
            },
        )
        return self._run_transition(
            ctx,
            operation=operation,
            digest=digest,
            appointment_id=appointment_id,
            expected_version=expected_version,
            audit_action="PATIENT_CHECKED_IN",
            event_type="PATIENT_CHECKED_IN",
            mutate=lambda appt, now: appt.check_in(at=now),
        )

    def cancel(
        self, ctx: CommandContext, *, appointment_id: UUID, reason: str, expected_version: int
    ) -> CommandReceipt:
        """Cancel a booking and release the reserved interval."""
        authorize_scheduling(self._policy, ctx.principal, Permission.APPOINTMENT_WRITE)
        operation = "BookingWorkflow.cancel"
        digest = _digest_payload(
            operation,
            {
                "clinic_id": str(ctx.principal.clinic_id),
                "appointment_id": str(appointment_id),
                "reason": reason,
                "expected_version": expected_version,
            },
        )
        return self._run_transition(
            ctx,
            operation=operation,
            digest=digest,
            appointment_id=appointment_id,
            expected_version=expected_version,
            audit_action="APPOINTMENT_CANCELLED",
            event_type="APPOINTMENT_CANCELLED",
            mutate=lambda appt, now: appt.cancel(reason, at=now),
        )

    def reschedule(
        self, ctx: CommandContext, *, appointment_id: UUID, slot: TimeSlot, expected_version: int
    ) -> CommandReceipt:
        """Reserve the replacement interval and release the old interval atomically."""
        authorize_scheduling(self._policy, ctx.principal, Permission.APPOINTMENT_WRITE)
        operation = "BookingWorkflow.reschedule"
        digest = _digest_payload(
            operation,
            {
                "clinic_id": str(ctx.principal.clinic_id),
                "appointment_id": str(appointment_id),
                "start": slot.start.isoformat(),
                "end": slot.end.isoformat(),
                "expected_version": expected_version,
            },
        )
        pending_event: DomainEvent | None = None
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            existing = tx.receipts.lock_and_find(ctx, operation=operation, digest=digest)
            if existing is not None:
                return existing
            clinic_id = ctx.principal.clinic_id
            appointment = self._load_for_versioned_update(
                tx,
                clinic_id=clinic_id,
                appointment_id=appointment_id,
                expected_version=expected_version,
            )
            self._validate_bookable_resources(
                tx,
                clinic_id=clinic_id,
                patient_id=appointment.patient_id,
                doctor_id=appointment.doctor_id,
                room_id=appointment.room_id,
                slot=slot,
                exclude_id=appointment.id,
            )
            now = self._clock.now()
            appointment.reschedule(slot, at=now)
            tx.appointments.save(appointment, expected_version=expected_version)
            new_version = expected_version + 1
            receipt = CommandReceipt(
                key=ctx.key,
                operation=operation,
                resource_id=appointment.id,
                resource_version=new_version,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            tx.stage_audit(
                _audit_entry(
                    ctx,
                    ids=self._ids,
                    action="APPOINTMENT_RESCHEDULED",
                    resource_id=appointment.id,
                    occurred_at=now,
                )
            )
            pending_event = DomainEvent(
                event_id=self._ids.new_id(),
                event_type="APPOINTMENT_RESCHEDULED",
                clinic_id=clinic_id,
                entity_id=appointment.id,
                entity_version=new_version,
                actor_id=ctx.principal.account_id,
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
            tx.stage_event(pending_event)
            tx.commit()
        self._publish_best_effort(pending_event)
        return receipt

    def complete(
        self, ctx: CommandContext, *, appointment_id: UUID, expected_version: int
    ) -> CommandReceipt:
        """Complete a checked-in visit under the authorized transition."""
        authorize_scheduling(self._policy, ctx.principal, Permission.APPOINTMENT_WRITE)
        operation = "BookingWorkflow.complete"
        digest = _digest_payload(
            operation,
            {
                "clinic_id": str(ctx.principal.clinic_id),
                "appointment_id": str(appointment_id),
                "expected_version": expected_version,
            },
        )
        return self._run_transition(
            ctx,
            operation=operation,
            digest=digest,
            appointment_id=appointment_id,
            expected_version=expected_version,
            audit_action="APPOINTMENT_COMPLETED",
            event_type=None,
            mutate=lambda appt, now: appt.complete(at=now),
        )

    def schedule(
        self, principal: Principal, *, doctor_id: UUID, day: date, page: PageRequest
    ) -> Page[AppointmentSummary]:
        """Read the permitted schedule for a clinic-local date."""
        authorize_scheduling(self._policy, principal, Permission.APPOINTMENT_READ)
        with self._transactions(clinic_id=principal.clinic_id) as tx:
            return tx.appointments.list_for_doctor(principal.clinic_id, doctor_id, day, page)

    def resources(
        self, principal: Principal, *, kind: Literal["doctor", "room"], page: PageRequest
    ) -> Page[BookingResource]:
        """List permitted scheduling choices with stable identifiers."""
        authorize_scheduling(self._policy, principal, Permission.APPOINTMENT_READ)
        if kind not in {"doctor", "room"}:
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="scheduling.resource_kind.invalid",
                safe_details={"field": "kind"},
            )
        with self._transactions(clinic_id=principal.clinic_id) as tx:
            if kind == "room":
                room_page = tx.rooms.list_active(principal.clinic_id, page)
                return Page(
                    items=tuple(
                        BookingResource(id=room.id, label=f"{room.number} ({room.kind.value})")
                        for room in room_page.items
                    ),
                    next_cursor=room_page.next_cursor,
                )
            reader = self._reader_for(tx)
            if reader is None:
                return Page(items=(), next_cursor=None)
            return reader.list_doctors(principal.clinic_id, page)

    def _run_transition(
        self,
        ctx: CommandContext,
        *,
        operation: str,
        digest: bytes,
        appointment_id: UUID,
        expected_version: int,
        audit_action: str,
        event_type: str | None,
        mutate: Callable[[Appointment, datetime], None],
    ) -> CommandReceipt:
        """Execute a versioned appointment transition inside one transaction."""
        pending_event: DomainEvent | None = None
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            existing = tx.receipts.lock_and_find(ctx, operation=operation, digest=digest)
            if existing is not None:
                return existing
            clinic_id = ctx.principal.clinic_id
            appointment = self._load_for_versioned_update(
                tx,
                clinic_id=clinic_id,
                appointment_id=appointment_id,
                expected_version=expected_version,
            )
            now = self._clock.now()
            mutate(appointment, now)
            tx.appointments.save(appointment, expected_version=expected_version)
            new_version = expected_version + 1
            receipt = CommandReceipt(
                key=ctx.key,
                operation=operation,
                resource_id=appointment.id,
                resource_version=new_version,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            tx.stage_audit(
                _audit_entry(
                    ctx,
                    ids=self._ids,
                    action=audit_action,
                    resource_id=appointment.id,
                    occurred_at=now,
                )
            )
            if event_type is not None:
                pending_event = DomainEvent(
                    event_id=self._ids.new_id(),
                    event_type=event_type,
                    clinic_id=clinic_id,
                    entity_id=appointment.id,
                    entity_version=new_version,
                    actor_id=ctx.principal.account_id,
                    occurred_at=now,
                    correlation_id=ctx.correlation_id,
                )
                tx.stage_event(pending_event)
            tx.commit()
        if pending_event is not None:
            self._publish_best_effort(pending_event)
        return receipt

    def _load_for_versioned_update(
        self,
        tx: SchedulingTransaction,
        *,
        clinic_id: UUID,
        appointment_id: UUID,
        expected_version: int,
    ) -> Appointment:
        """Load an appointment in clinic scope and verify its expected version."""
        if type(expected_version) is not int or expected_version < 0:
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="version.invalid",
                safe_details={"field": "expected_version"},
            )
        appointment = tx.appointments.get(clinic_id, appointment_id)
        if appointment is None:
            raise NotFoundError(
                code="NOT_FOUND",
                message_key="appointment.not_found",
            )
        if appointment.version != expected_version:
            raise ConcurrencyError(
                code="STALE_VERSION",
                message_key="appointment.stale_version",
            )
        return appointment

    def _validate_bookable_resources(
        self,
        tx: SchedulingTransaction,
        *,
        clinic_id: UUID,
        patient_id: UUID,
        doctor_id: UUID,
        room_id: UUID,
        slot: TimeSlot,
        exclude_id: UUID | None = None,
    ) -> None:
        """Validate clinic hours, active resources, exceptions and slot overlaps."""
        clinic = self._require_active_clinic(tx, clinic_id)
        if not clinic.opening_hours.covers(slot):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="scheduling.outside_opening_hours",
            )
        room = self._require_bookable_room(tx, clinic_id, room_id)
        _ = room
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
        reader = self._reader_for(tx)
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

    @staticmethod
    def _require_active_clinic(tx: SchedulingTransaction, clinic_id: UUID) -> Clinic:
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

    @staticmethod
    def _require_bookable_room(tx: SchedulingTransaction, clinic_id: UUID, room_id: UUID) -> Room:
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

    def _reader_for(self, tx: SchedulingTransaction) -> SchedulingResourcesReader | None:
        """Obtain the optional resource/exception reader bound to ``tx``."""
        if self._resources_reader is not None:
            return self._resources_reader(tx)
        return None

    def _publish_best_effort(self, event: DomainEvent) -> None:
        """Publish a committed event without rolling back the committed command."""
        if self._publisher is not None:
            self._publisher.publish((event,))
