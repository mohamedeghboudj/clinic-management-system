"""In-memory ``VisitTransaction`` and supporting receipt/appointment/staff test doubles."""

from __future__ import annotations

from contextlib import AbstractContextManager
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from hmac import compare_digest
from typing import Any, Protocol, Self
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.billing import (
    InvoiceNumberGenerator,
    InvoiceRepository,
    PaymentRepository,
)
from clinic_management.application.ports.clinical import (
    ClinicalRepository,
    ServiceCatalogRepository,
)
from clinic_management.application.ports.facilities import ClinicRepository, RoomRepository
from clinic_management.application.ports.people import (
    PatientRepository,
    PersonRepository,
    StaffRepository,
)
from clinic_management.application.ports.scheduling import AppointmentRepository
from clinic_management.application.ports.visit_transaction import (
    BillableVisitSource,
    ReceiptRepository,
    VisitTransaction,
)
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.scheduling.appointment import Appointment
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.entity import Entity
from clinic_management.domain.shared.errors import ConflictError, NotFoundError
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.clinical_fakes import (
    EntryWrapper,
    InMemoryBillableVisitSource,
    InMemoryClinicalRepository,
    InMemoryServiceCatalogRepository,
)
from tests.support.store import MemoryStore
from tests.support.unit_of_work import MemoryUnitOfWork


@dataclass(kw_only=True)
class _StoredReceipt(Entity):
    """Entity wrapper so ``MemoryUnitOfWork`` snapshots and rolls back command receipts."""

    id: UUID
    clinic_id: UUID
    actor_id: UUID
    command_key: UUID
    operation: str
    digest: bytes
    receipt: CommandReceipt


class InMemoryReceiptRepository(ReceiptRepository):
    """In-memory command-receipt store preserving replay and rollback atomicity."""

    def __init__(self, store: MemoryStore, clinic_id: UUID) -> None:
        """Bind receipts to a shared ``MemoryStore`` and active clinic."""
        self.store = store
        self.clinic_id = clinic_id
        self._held: tuple[UUID, UUID, str, bytes] | None = None

    @staticmethod
    def _storage_id(clinic_id: UUID, actor_id: UUID, key: UUID) -> UUID:
        """Compute deterministic UUID key inside ``MemoryStore``."""
        digest = sha256(clinic_id.bytes + actor_id.bytes + key.bytes).digest()[:16]
        return UUID(bytes=digest)

    def lookup(self, clinic_id: UUID, actor_id: UUID, key: UUID) -> CommandReceipt | None:
        """Read a previously committed receipt for the actor in this clinic."""
        row = self.store.read_collection("command_receipts").get(
            self._storage_id(clinic_id, actor_id, key)
        )
        if isinstance(row, _StoredReceipt):
            return row.receipt
        return None

    def lock_and_find(
        self, ctx: CommandContext, *, operation: str, digest: bytes
    ) -> CommandReceipt | None:
        """Check for matching replay or reject conflicting reuse under the same key."""
        if len(digest) != 32 or ctx.principal.clinic_id != self.clinic_id:
            raise ValueError("Invalid receipt scope or digest")
        sid = self._storage_id(self.clinic_id, ctx.principal.account_id, ctx.key)
        row = self.store.read_collection("command_receipts").get(sid)
        if isinstance(row, _StoredReceipt):
            if row.operation != operation or not compare_digest(row.digest, digest):
                raise ConflictError(
                    code="COMMAND_CONFLICT",
                    message_key="command.key.conflict",
                )
            return row.receipt
        self._held = (ctx.principal.account_id, ctx.key, operation, digest)
        return None

    def save(self, ctx: CommandContext, receipt: CommandReceipt, *, digest: bytes) -> None:
        """Stage a receipt matching the held command lock."""
        if (
            ctx.principal.clinic_id != self.clinic_id
            or ctx.key != receipt.key
            or self._held != (ctx.principal.account_id, receipt.key, receipt.operation, digest)
        ):
            raise ValueError("Receipt does not match held command")
        sid = self._storage_id(self.clinic_id, ctx.principal.account_id, receipt.key)
        rows = self.store.read_collection("command_receipts")
        rows[sid] = _StoredReceipt(
            id=sid,
            clinic_id=self.clinic_id,
            actor_id=ctx.principal.account_id,
            command_key=receipt.key,
            operation=receipt.operation,
            digest=digest,
            receipt=receipt,
        )
        self.store.replace_collection("command_receipts", rows)


class InMemoryAppointmentRepository(AppointmentRepository):
    """Minimal in-memory ``AppointmentRepository`` for clinical encounter tests."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind appointments to ``MemoryStore``."""
        self.store = store

    def get(self, clinic_id: UUID, appointment_id: UUID) -> Appointment | None:
        """Retrieve a clinic-scoped appointment."""
        item = self.store.read_collection("appointments").get(appointment_id)
        if isinstance(item, Appointment) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, appointment: Appointment) -> None:
        """Store a new appointment."""
        rows = self.store.read_collection("appointments")
        if appointment.id in rows:
            raise ConflictError(code="CONFLICT", message_key="appointment.already_exists")
        rows[appointment.id] = deepcopy(appointment)
        self.store.replace_collection("appointments", rows)

    def save(self, appointment: Appointment, *, expected_version: int) -> None:
        """Persist updated appointment with optimistic version check."""
        self.store.save_versioned("appointments", appointment, expected_version=expected_version)

    def find_overlaps(
        self,
        clinic_id: UUID,
        slot: TimeSlot,
        *,
        doctor_id: UUID | None,
        room_id: UUID | None,
        exclude_id: UUID | None = None,
    ) -> tuple[Appointment, ...]:
        """Return active overlapping appointments in clinic."""
        rows = self.store.read_collection("appointments").values()
        result: list[Appointment] = []
        for item in rows:
            if not isinstance(item, Appointment) or item.clinic_id != clinic_id:
                continue
            if item.id == exclude_id or not item.status.is_active():
                continue
            if item.slot.overlaps(slot) and (
                (doctor_id is not None and item.doctor_id == doctor_id)
                or (room_id is not None and item.room_id == room_id)
            ):
                result.append(item)
        return tuple(result)

    def list_for_doctor(
        self, clinic_id: UUID, doctor_id: UUID, day: date, page: PageRequest
    ) -> Page[AppointmentSummary]:
        """Return empty page stub when unused in clinical tests."""
        _ = (clinic_id, doctor_id, day, page)
        return Page(items=(), next_cursor=None)


class InMemoryStaffRepository(StaffRepository):
    """Minimal in-memory ``StaffRepository`` supporting staff and doctor profiles."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind staff and doctor profiles to ``MemoryStore``."""
        self.store = store

    def get(self, clinic_id: UUID, staff_id: UUID) -> StaffProfile | None:
        """Retrieve a clinic-scoped ``StaffProfile``."""
        item = self.store.read_collection("staff").get(staff_id)
        if isinstance(item, StaffProfile) and item.clinic_id == clinic_id:
            return item
        return None

    def get_doctor(self, clinic_id: UUID, doctor_id: UUID) -> DoctorProfile | None:
        """Retrieve a clinic-scoped ``DoctorProfile``."""
        item = self.store.read_collection("doctors").get(doctor_id)
        if isinstance(item, DoctorProfile) and item.clinic_id == clinic_id:
            return item
        return None

    def add(self, staff: StaffProfile) -> None:
        """Store a ``StaffProfile``."""
        rows = self.store.read_collection("staff")
        rows[staff.id] = deepcopy(staff)
        self.store.replace_collection("staff", rows)

    def add_doctor(self, doctor: DoctorProfile) -> None:
        """Store a ``DoctorProfile``."""
        rows = self.store.read_collection("doctors")
        rows[doctor.id] = deepcopy(doctor)
        self.store.replace_collection("doctors", rows)

    def save(self, staff: StaffProfile, *, expected_version: int) -> None:
        """Persist updated staff profile."""
        self.store.save_versioned("staff", staff, expected_version=expected_version)

    def save_doctor(self, doctor: DoctorProfile, *, expected_version: int) -> None:
        """Persist updated doctor profile."""
        self.store.save_versioned("doctors", doctor, expected_version=expected_version)


class MemoryVisitTransaction(MemoryUnitOfWork):
    """In-memory ``VisitTransaction`` wiring M4 repositories, appointments, staff and receipts."""

    def __init__(self, store: MemoryStore, clinic_id: UUID) -> None:
        """Construct a tenant-scoped memory transaction."""
        super().__init__(store)
        self.clinic_id = clinic_id
        self._clinical = InMemoryClinicalRepository(store)
        self._catalog = InMemoryServiceCatalogRepository(store)
        self._billing_source = InMemoryBillableVisitSource(self._clinical, self._catalog)
        self._appointments = InMemoryAppointmentRepository(store)
        self._staff = InMemoryStaffRepository(store)
        self._receipts = InMemoryReceiptRepository(store, clinic_id)

    def __enter__(self) -> Self:
        """Begin a transaction and reset any held receipt lock."""
        super().__enter__()
        self._receipts = InMemoryReceiptRepository(self.store, self.clinic_id)
        return self

    @property
    def clinical(self) -> ClinicalRepository:
        """Return in-memory clinical repository."""
        return self._clinical

    @property
    def catalog(self) -> ServiceCatalogRepository:
        """Return in-memory service catalog repository."""
        return self._catalog

    @property
    def billing_source(self) -> BillableVisitSource:
        """Return in-memory billable visit projection."""
        return self._billing_source

    @property
    def appointments(self) -> AppointmentRepository:
        """Return in-memory appointment repository."""
        return self._appointments

    @property
    def staff(self) -> StaffRepository:
        """Return in-memory staff repository."""
        return self._staff

    @property
    def receipts(self) -> ReceiptRepository:
        """Return in-memory receipt repository."""
        return self._receipts

    @property
    def persons(self) -> PersonRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("PersonRepository not configured in clinical test transaction")

    @property
    def patients(self) -> PatientRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("PatientRepository not configured in clinical test transaction")

    @property
    def clinics(self) -> ClinicRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("ClinicRepository not configured in clinical test transaction")

    @property
    def rooms(self) -> RoomRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("RoomRepository not configured in clinical test transaction")

    @property
    def invoices(self) -> InvoiceRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("InvoiceRepository not configured in clinical test transaction")

    @property
    def payments(self) -> PaymentRepository:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("PaymentRepository not configured in clinical test transaction")

    @property
    def numbers(self) -> InvoiceNumberGenerator:
        """Raise if unconfigured sibling repository is accessed."""
        raise NotImplementedError("InvoiceNumberGenerator not configured")


def memory_patient_assigned_staff(
    tx: VisitTransaction,
    clinic_id: UUID,
    patient_id: UUID,
) -> frozenset[UUID]:
    """Resolve assigned staff IDs for a patient from appointments and entries in MemoryStore."""
    if not isinstance(tx, MemoryVisitTransaction):
        return frozenset()
    staff_ids: set[UUID] = set()
    for appt in tx.store.read_collection("appointments").values():
        if (
            isinstance(appt, Appointment)
            and appt.clinic_id == clinic_id
            and appt.patient_id == patient_id
            and appt.status
            in {
                AppointmentStatus.SCHEDULED,
                AppointmentStatus.CHECKED_IN,
                AppointmentStatus.COMPLETED,
            }
        ):
            doc = tx.staff.get_doctor(clinic_id, appt.doctor_id)
            if doc is not None:
                staff_ids.add(doc.staff_id)
    for row in tx.store.read_collection("clinical_entries").values():
        if isinstance(row, EntryWrapper) and row.payload.clinic_id == clinic_id:
            entry = row.payload
            if entry.patient_id == patient_id:
                doc = tx.staff.get_doctor(clinic_id, entry.author_id)
                if doc is not None:
                    staff_ids.add(doc.staff_id)
    return frozenset(staff_ids)


def memory_appointment_context(
    store: MemoryStore,
    actor: Principal,
    appointment_id: UUID,
) -> dict[str, object]:
    """Resolve #74 ``GET /appointments/{id}/context`` payload from ``MemoryStore``."""
    appt = InMemoryAppointmentRepository(store).get(actor.clinic_id, appointment_id)
    doc = (
        InMemoryStaffRepository(store).get_doctor(actor.clinic_id, appt.doctor_id)
        if appt is not None and actor.staff_id is not None and actor.has_role(Role.DOCTOR)
        else None
    )
    if appt is None or doc is None or doc.staff_id != actor.staff_id:
        raise NotFoundError(code="NOT_FOUND", message_key="reference.not_found")
    cons = next(
        (
            c
            for c in store.read_collection("consultations").values()
            if isinstance(c, Consultation)
            and c.clinic_id == actor.clinic_id
            and c.appointment_id == appt.id
        ),
        None,
    )
    return {
        "appointment_id": str(appt.id),
        "patient_id": str(appt.patient_id),
        "status": appt.status.value,
        "consultation_id": str(cons.id) if cons is not None else None,
    }


class _WorkflowProto(Protocol):
    """Subset of ``ClinicalService`` needed to open an in-memory transaction."""

    def _transactions(self, *, clinic_id: UUID) -> AbstractContextManager[Any]:
        """Enter clinic-scoped in-memory transaction."""
        ...


def memory_workflow_appointment_context(
    workflow: _WorkflowProto,
    actor: Principal,
    appointment_id: UUID,
) -> dict[str, object]:
    """Resolve #74 appointment context through a clinical workflow's transaction factory."""
    with workflow._transactions(clinic_id=actor.clinic_id) as tx:
        return memory_appointment_context(tx.clinical.store, actor, appointment_id)
