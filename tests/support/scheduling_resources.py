"""Shared scheduling projections for deterministic workflow tests."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import (
    BookingResource,
)
from clinic_management.application.scheduling.service import SchedulingResourcesReader
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.person import Person
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.scheduling.availability import ScheduleException
from clinic_management.domain.shared.entity import Entity
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.support.store import MemoryStore


@dataclass(eq=False, kw_only=True)
class _StoredException(Entity):
    """Entity wrapper so schedule exceptions participate in ``MemoryStore``."""

    id: UUID
    clinic_id: UUID
    exception: ScheduleException


class MemorySchedulingResources(SchedulingResourcesReader):
    """In-memory reader for doctor ``BookingResource`` projections and exceptions."""

    def __init__(self, store: MemoryStore) -> None:
        """Bind reader to the shared store."""
        self._store = store

    def list_doctors(
        self, clinic_id: UUID, page: PageRequest, *, staff_id: UUID | None = None
    ) -> Page[BookingResource]:
        """Return active doctors in the clinic as ``BookingResource`` items."""
        staff_map = self._store.read_collection("staff")
        people_map = self._store.read_collection("people")
        resources: list[BookingResource] = []
        for doc in self._store.read_collection("doctors").values():
            if not isinstance(doc, DoctorProfile) or doc.clinic_id != clinic_id or not doc.active:
                continue
            if staff_id is not None and doc.staff_id != staff_id:
                continue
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
