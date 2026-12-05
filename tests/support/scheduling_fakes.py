"""In-memory scheduling repositories and transaction fakes for Sprint 2 tests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from types import TracebackType
from typing import Self
from uuid import NAMESPACE_OID, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import (
    BookingResource,
    CommandContext,
    CommandReceipt,
)
from clinic_management.application.ports.audit import AuditRecord
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.application.ports.people import (
    PatientRepository,
    PersonRepository,
    StaffRepository,
)
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.visit_transaction import ReceiptRepository
from clinic_management.application.scheduling.service import SchedulingResourcesReader
from clinic_management.domain.facilities.clinic import Clinic
from clinic_management.domain.facilities.room import Room
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.shared.entity import Entity
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.events import DomainEvent
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.store import MemoryStore
from tests.support.unit_of_work import MemoryUnitOfWork


class MemoryClinicRepository(ClinicRepository):
    """In-memory ``ClinicRepository`` backed by ``MemoryStore``."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    def get(self, clinic_id: UUID) -> Clinic | None:
        """Return a copied ``Clinic`` by ID or ``None``."""
        item = self._store.read_collection("clinics").get(clinic_id)
        return item if isinstance(item, Clinic) else None

    def add(self, clinic: Clinic) -> None:
        """Store a new ``Clinic`` or raise ``ConflictError``."""
        items = self._store.read_collection("clinics")
        if clinic.id in items:
            raise ConflictError(code="CONFLICT", message_key="clinic.exists")
        items[clinic.id] = clinic
        self._store.replace_collection("clinics", items)

    def save(self, clinic: Clinic, *, expected_version: int) -> None:
        """Update an existing ``Clinic`` with optimistic concurrency check."""
        items = self._store.read_collection("clinics")
        current = items.get(clinic.id)
        if not isinstance(current, Clinic):
            raise NotFoundError(code="NOT_FOUND", message_key="clinic.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(code="STALE_VERSION", message_key="clinic.stale_version")
        updated = deepcopy(clinic)
        updated.version = expected_version + 1
        items[clinic.id] = updated
        self._store.replace_collection("clinics", items)


class MemoryRoomRepository(RoomRepository):
    """In-memory ``RoomRepository`` backed by ``MemoryStore``."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    def get(self, clinic_id: UUID, room_id: UUID) -> Room | None:
        """Return a clinic-scoped ``Room`` or ``None``."""
        item = self._store.read_collection("rooms").get(room_id)
        if isinstance(item, Room) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, room: Room) -> None:
        """Store a new ``Room`` or raise ``ConflictError``."""
        items = self._store.read_collection("rooms")
        if room.id in items:
            raise ConflictError(code="CONFLICT", message_key="room.exists")
        items[room.id] = room
        self._store.replace_collection("rooms", items)

    def list_active(self, clinic_id: UUID, page: PageRequest) -> Page[Room]:
        """Return a deterministically ordered page of active rooms."""
        rooms = sorted(
            (
                r
                for r in self._store.read_collection("rooms").values()
                if isinstance(r, Room) and r.clinic_id == clinic_id and r.is_bookable()
            ),
            key=lambda r: (r.number, str(r.id)),
        )
        offset = int(page.cursor) if page.cursor is not None else 0
        slice_items = tuple(rooms[offset : offset + page.limit])
        next_cursor = str(offset + page.limit) if offset + page.limit < len(rooms) else None
        return Page(items=slice_items, next_cursor=next_cursor)

    def save(self, room: Room, *, expected_version: int) -> None:
        """Update an existing ``Room`` with optimistic concurrency check."""
        items = self._store.read_collection("rooms")
        current = items.get(room.id)
        if not isinstance(current, Room) or current.clinic_id != room.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="room.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(code="STALE_VERSION", message_key="room.stale_version")
        updated = deepcopy(room)
        updated.version = expected_version + 1
        items[room.id] = updated
        self._store.replace_collection("rooms", items)


class MemoryAppointmentRepository(AppointmentRepository):
    """In-memory ``AppointmentRepository`` enforcing active overlap constraints."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    def get(self, clinic_id: UUID, appointment_id: UUID) -> Appointment | None:
        """Return a clinic-scoped ``Appointment`` or ``None``."""
        item = self._store.read_collection("appointments").get(appointment_id)
        if isinstance(item, Appointment) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, appointment: Appointment) -> None:
        """Store a new ``Appointment`` after checking active overlap constraints."""
        items = self._store.read_collection("appointments")
        if appointment.id in items:
            raise ConflictError(code="CONFLICT", message_key="appointment.exists")
        if appointment.status.is_active() and self.find_overlaps(
            appointment.clinic_id,
            appointment.slot,
            doctor_id=appointment.doctor_id,
            room_id=appointment.room_id,
        ):
            raise ConflictError(
                code="APPOINTMENT_OVERLAP", message_key="scheduling.appointment_overlap"
            )
        items[appointment.id] = appointment
        self._store.replace_collection("appointments", items)

    def save(self, appointment: Appointment, *, expected_version: int) -> None:
        """Update an ``Appointment`` with optimistic version and overlap checks."""
        items = self._store.read_collection("appointments")
        current = items.get(appointment.id)
        if not isinstance(current, Appointment) or current.clinic_id != appointment.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="appointment.not_found")
        if current.version != expected_version:
            raise ConcurrencyError(code="STALE_VERSION", message_key="appointment.stale_version")
        if appointment.status.is_active() and self.find_overlaps(
            appointment.clinic_id,
            appointment.slot,
            doctor_id=appointment.doctor_id,
            room_id=appointment.room_id,
            exclude_id=appointment.id,
        ):
            raise ConflictError(
                code="APPOINTMENT_OVERLAP", message_key="scheduling.appointment_overlap"
            )
        updated = deepcopy(appointment)
        updated.version = expected_version + 1
        items[appointment.id] = updated
        self._store.replace_collection("appointments", items)

    def find_overlaps(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID | None,
        room_id: UUID | None,
        exclude_id: UUID | None = None,
    ) -> tuple[Appointment, ...]:
        """Return active appointments overlapping ``slot`` for doctor or room."""
        if doctor_id is None and room_id is None:
            raise ValidationError(
                code="INVALID_VALUE", message_key="scheduling.overlap_filter_required"
            )
        matches: list[Appointment] = []
        for item in self._store.read_collection("appointments").values():
            if not isinstance(item, Appointment):
                continue
            if item.clinic_id != clinic_id or not item.status.is_active():
                continue
            if exclude_id is not None and item.id == exclude_id:
                continue
            if not item.slot.overlaps(slot):
                continue
            if (doctor_id is not None and item.doctor_id == doctor_id) or (
                room_id is not None and item.room_id == room_id
            ):
                matches.append(item)
        matches.sort(key=lambda a: (a.slot.start, str(a.id)))
        return tuple(matches)

    def list_for_doctor(
        self,
        clinic_id: UUID,
        doctor_id: UUID,
        day: date,
        page: PageRequest,
    ) -> Page[AppointmentSummary]:
        """Return a paginated doctor schedule in clinic-local day bounds."""
        clinic = self._store.read_collection("clinics").get(clinic_id)
        if not isinstance(clinic, Clinic):
            raise NotFoundError(code="NOT_FOUND", message_key="clinic.not_found")
        tz = ZoneInfo(clinic.timezone)
        day_start = datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)
        day_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
        matching = sorted(
            (
                a
                for a in self._store.read_collection("appointments").values()
                if isinstance(a, Appointment)
                and a.clinic_id == clinic_id
                and a.doctor_id == doctor_id
                and day_start <= a.slot.start < day_end
            ),
            key=lambda a: (a.slot.start, str(a.id)),
        )
        offset = int(page.cursor) if page.cursor is not None else 0
        slice_items = tuple(
            AppointmentSummary(
                appointment_id=a.id,
                patient_id=a.patient_id,
                doctor_id=a.doctor_id,
                room_id=a.room_id,
                slot=a.slot,
                status=a.status,
                version=a.version,
            )
            for a in matching[offset : offset + page.limit]
        )
        next_cursor = str(offset + page.limit) if offset + page.limit < len(matching) else None
        return Page(items=slice_items, next_cursor=next_cursor)


@dataclass(eq=False, kw_only=True)
class _StoredReceipt(Entity):
    """Entity wrapper so receipts participate in ``MemoryStore`` rollback."""

    id: UUID
    operation: str
    digest: bytes
    receipt: CommandReceipt


@dataclass(eq=False, kw_only=True)
class _StoredException(Entity):
    """Entity wrapper so schedule exceptions participate in ``MemoryStore``."""

    id: UUID
    clinic_id: UUID
    exception: ScheduleException


class MemoryReceiptRepository(ReceiptRepository):
    """In-memory ``ReceiptRepository`` enforcing idempotency replay and conflict checks."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    @staticmethod
    def _receipt_id(ctx: CommandContext) -> UUID:
        """Derive a deterministic UUID for ``(clinic_id, actor_id, command_key)``."""
        return uuid5(
            NAMESPACE_OID, f"{ctx.principal.clinic_id}:{ctx.principal.account_id}:{ctx.key}"
        )

    def lock_and_find(
        self, ctx: CommandContext, *, operation: str, digest: bytes
    ) -> CommandReceipt | None:
        """Return matching receipt on replay, or raise ``ConflictError`` on mismatch."""
        rid = self._receipt_id(ctx)
        record = self._store.read_collection("receipts").get(rid)
        if not isinstance(record, _StoredReceipt):
            return None
        if record.operation != operation or record.digest != digest:
            raise ConflictError(
                code="IDEMPOTENCY_KEY_REUSED",
                message_key="command.idempotency_key_reused",
            )
        return record.receipt

    def save(self, ctx: CommandContext, receipt: CommandReceipt, *, digest: bytes) -> None:
        """Stage a command receipt in the store."""
        rid = self._receipt_id(ctx)
        items = self._store.read_collection("receipts")
        items[rid] = _StoredReceipt(
            id=rid, operation=receipt.operation, digest=digest, receipt=receipt
        )
        self._store.replace_collection("receipts", items)


class MemoryPatientRepository(PatientRepository):
    """Minimal in-memory ``PatientRepository`` for scheduling tests."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    def get(self, clinic_id: UUID, patient_id: UUID) -> Patient | None:
        """Return a clinic-scoped ``Patient`` or ``None``."""
        item = self._store.read_collection("patients").get(patient_id)
        if isinstance(item, Patient) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, patient: Patient) -> None:
        """Store a new ``Patient``."""
        items = self._store.read_collection("patients")
        items[patient.id] = patient
        self._store.replace_collection("patients", items)

    def save(self, patient: Patient, *, expected_version: int) -> None:
        """Update a ``Patient``."""
        items = self._store.read_collection("patients")
        items[patient.id] = patient
        self._store.replace_collection("patients", items)

    def search(self, clinic_id: UUID, query: str, page: PageRequest) -> Page[object]:  # type: ignore[override]
        """Return an empty page (unused by scheduling)."""
        return Page(items=(), next_cursor=None)


class MemoryStaffRepository(StaffRepository):
    """Minimal in-memory ``StaffRepository`` for scheduling tests."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind repository to the shared store."""
        self._store = store

    def get(self, clinic_id: UUID, staff_id: UUID) -> StaffProfile | None:
        """Return a clinic-scoped ``StaffProfile`` or ``None``."""
        item = self._store.read_collection("staff").get(staff_id)
        if isinstance(item, StaffProfile) and item.clinic_id == clinic_id:
            return item
        return None

    def get_doctor(self, clinic_id: UUID, doctor_id: UUID) -> DoctorProfile | None:
        """Return a clinic-scoped ``DoctorProfile`` or ``None``."""
        item = self._store.read_collection("doctors").get(doctor_id)
        if isinstance(item, DoctorProfile) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, staff: StaffProfile) -> None:
        """Store a ``StaffProfile``."""
        items = self._store.read_collection("staff")
        items[staff.id] = staff
        self._store.replace_collection("staff", items)

    def add_doctor(self, doctor: DoctorProfile) -> None:
        """Store a ``DoctorProfile``."""
        items = self._store.read_collection("doctors")
        items[doctor.id] = doctor
        self._store.replace_collection("doctors", items)

    def save(self, staff: StaffProfile, *, expected_version: int) -> None:
        """Update a ``StaffProfile``."""
        items = self._store.read_collection("staff")
        items[staff.id] = staff
        self._store.replace_collection("staff", items)

    def save_doctor(self, doctor: DoctorProfile, *, expected_version: int) -> None:
        """Update a ``DoctorProfile``."""
        items = self._store.read_collection("doctors")
        items[doctor.id] = doctor
        self._store.replace_collection("doctors", items)


class MemorySchedulingResources(SchedulingResourcesReader):
    """In-memory reader for doctor ``BookingResource`` projections and exceptions."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind reader to the shared store."""
        self._store = store

    def list_doctors(self, clinic_id: UUID, page: PageRequest) -> Page[BookingResource]:
        """Return active doctors in the clinic as ``BookingResource`` items."""
        doctors = [
            d
            for d in self._store.read_collection("doctors").values()
            if isinstance(d, DoctorProfile) and d.clinic_id == clinic_id and d.active
        ]
        staff_map = self._store.read_collection("staff")
        people_map = self._store.read_collection("people")
        resources: list[BookingResource] = []
        for doc in doctors:
            staff = staff_map.get(doc.staff_id)
            person = people_map.get(staff.person_id) if isinstance(staff, StaffProfile) else None
            name = person.full_name() if isinstance(person, Person) else doc.licence_number
            resources.append(BookingResource(id=doc.id, label=f"Dr. {name} ({doc.specialty})"))
        resources.sort(key=lambda r: (r.label, str(r.id)))
        offset = int(page.cursor) if page.cursor is not None else 0
        slice_items = tuple(resources[offset : offset + page.limit])
        next_cursor = str(offset + page.limit) if offset + page.limit < len(resources) else None
        return Page(items=slice_items, next_cursor=next_cursor)

    @staticmethod
    def add_exception(store: MemoryStore, clinic_id: UUID, exception: ScheduleException) -> None:
        """Store a schedule exception in ``store`` for testing."""
        items = store.read_collection("exceptions")
        eid = uuid4()
        items[eid] = _StoredException(id=eid, clinic_id=clinic_id, exception=exception)
        store.replace_collection("exceptions", items)

    def find_exceptions(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID,
        room_id: UUID,
    ) -> tuple[ScheduleException, ...]:
        """Return any stored doctor/room exceptions overlapping ``slot``."""
        items = self._store.read_collection("exceptions").values()
        result: list[ScheduleException] = []
        for entry in items:
            if (
                isinstance(entry, _StoredException)
                and entry.clinic_id == clinic_id
                and entry.exception.resource_id in {doctor_id, room_id}
                and entry.exception.slot.overlaps(slot)
            ):
                result.append(entry.exception)
        return tuple(result)


class MemorySchedulingTransaction:
    """In-memory ``SchedulingTransaction`` backed by ``MemoryUnitOfWork``."""

    def __init__(self, store: MemoryStore, *, clinic_id: UUID) -> None:
        """Initialize transaction over ``store`` for ``clinic_id``."""
        self._clinic_id = clinic_id
        self._uow = MemoryUnitOfWork(store)
        self.receipts: ReceiptRepository = MemoryReceiptRepository(store)
        self.clinics: ClinicRepository = MemoryClinicRepository(store)
        self.rooms: RoomRepository = MemoryRoomRepository(store)
        self.appointments: AppointmentRepository = MemoryAppointmentRepository(store)
        self.patients: PatientRepository = MemoryPatientRepository(store)
        self.staff: StaffRepository = MemoryStaffRepository(store)
        self.resources = MemorySchedulingResources(store)
        self.persons: PersonRepository | None = None

    def __enter__(self) -> Self:
        """Begin the in-memory transaction."""
        self._uow.__enter__()
        return self

    def commit(self) -> None:
        """Commit all staged writes, audits and outbox events."""
        self._uow.commit()

    def rollback(self) -> None:
        """Discard uncommitted writes."""
        self._uow.rollback()

    def stage_event(self, event: DomainEvent) -> None:
        """Stage a domain event for outbox publication."""
        self._uow.stage_event(event)

    def stage_audit(self, entry: AuditRecord) -> None:
        """Stage an audit entry."""
        self._uow.stage_audit(entry)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back on error or un-committed exit."""
        self._uow.__exit__(exc_type, exc, traceback)
