"""Desktop HTTP client adapter for scheduling and resource endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol, cast
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import BookingResource, CommandReceipt
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.time_slot import TimeSlot


class TransportClient(Protocol):
    """Minimal request boundary matching ``VisitClient.request``."""

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Send an authenticated API request and return decoded JSON."""
        ...


def _parse_receipt(data: dict[str, object]) -> CommandReceipt:
    """Decode a wire JSON receipt into ``CommandReceipt``."""
    return CommandReceipt(
        key=UUID(str(data["key"])),
        operation=str(data["operation"]),
        resource_id=UUID(str(data["resource_id"])),
        resource_version=int(cast("int", data["resource_version"])),
        committed_at=datetime.fromisoformat(str(data["committed_at"])),
    )


def _parse_summary(item: dict[str, object]) -> AppointmentSummary:
    """Decode a wire JSON appointment summary into ``AppointmentSummary``."""
    slot_raw = cast("dict[str, object]", item["slot"])
    return AppointmentSummary(
        appointment_id=UUID(str(item["appointment_id"])),
        patient_id=UUID(str(item["patient_id"])),
        doctor_id=UUID(str(item["doctor_id"])),
        room_id=UUID(str(item["room_id"])),
        slot=TimeSlot(
            start=datetime.fromisoformat(str(slot_raw["start"])),
            end=datetime.fromisoformat(str(slot_raw["end"])),
        ),
        status=AppointmentStatus(str(item["status"])),
        version=int(cast("int", item["version"])),
    )


def _parse_resource(item: dict[str, object]) -> BookingResource:
    """Decode a wire JSON booking resource into ``BookingResource``."""
    return BookingResource(id=UUID(str(item["id"])), label=str(item["label"]))


@dataclass(frozen=True)
class SchedulingClient:
    """Desktop client calling scheduling endpoints over the shared HTTPS transport."""

    transport: TransportClient

    async def book(
        self,
        *,
        key: UUID,
        patient_id: UUID,
        doctor_id: UUID,
        room_id: UUID,
        slot: TimeSlot,
    ) -> CommandReceipt:
        """Send ``POST /appointments`` with an idempotency key."""
        data = await self.transport.request(
            "POST",
            "/appointments",
            body={
                "patient_id": str(patient_id),
                "doctor_id": str(doctor_id),
                "room_id": str(room_id),
                "slot": {"start": slot.start.isoformat(), "end": slot.end.isoformat()},
            },
            key=key,
        )
        return _parse_receipt(data)

    async def check_in(
        self, *, key: UUID, appointment_id: UUID, expected_version: int
    ) -> CommandReceipt:
        """Send ``POST /appointments/{id}/check-in`` with ``If-Match``."""
        data = await self.transport.request(
            "POST",
            f"/appointments/{appointment_id}/check-in",
            key=key,
            version=expected_version,
        )
        return _parse_receipt(data)

    async def cancel(
        self, *, key: UUID, appointment_id: UUID, reason: str, expected_version: int
    ) -> CommandReceipt:
        """Send ``POST /appointments/{id}/cancel`` with ``If-Match``."""
        data = await self.transport.request(
            "POST",
            f"/appointments/{appointment_id}/cancel",
            body={"reason": reason},
            key=key,
            version=expected_version,
        )
        return _parse_receipt(data)

    async def reschedule(
        self, *, key: UUID, appointment_id: UUID, slot: TimeSlot, expected_version: int
    ) -> CommandReceipt:
        """Send ``POST /appointments/{id}/reschedule`` with ``If-Match``."""
        data = await self.transport.request(
            "POST",
            f"/appointments/{appointment_id}/reschedule",
            body={"slot": {"start": slot.start.isoformat(), "end": slot.end.isoformat()}},
            key=key,
            version=expected_version,
        )
        return _parse_receipt(data)

    async def complete(
        self, *, key: UUID, appointment_id: UUID, expected_version: int
    ) -> CommandReceipt:
        """Send ``POST /appointments/{id}/complete`` with ``If-Match``."""
        data = await self.transport.request(
            "POST",
            f"/appointments/{appointment_id}/complete",
            key=key,
            version=expected_version,
        )
        return _parse_receipt(data)

    async def schedule(
        self, *, doctor_id: UUID, day: date, page: PageRequest
    ) -> Page[AppointmentSummary]:
        """Fetch a bounded doctor schedule page via ``GET /appointments``."""
        query: dict[str, str] = {
            "doctor_id": str(doctor_id),
            "day": day.isoformat(),
            "limit": str(page.limit),
        }
        if page.cursor is not None:
            query["cursor"] = page.cursor
        data = await self.transport.request("GET", "/appointments", query=query)
        raw_items = cast("list[dict[str, object]]", data["items"])
        next_cursor = cast("str | None", data.get("next_cursor"))
        return Page(
            items=tuple(_parse_summary(item) for item in raw_items),
            next_cursor=next_cursor,
        )

    async def resources(
        self, *, kind: Literal["doctor", "room"], page: PageRequest
    ) -> Page[BookingResource]:
        """Fetch permitted doctor or room options via ``GET /booking-resources``."""
        query: dict[str, str] = {"kind": kind, "limit": str(page.limit)}
        if page.cursor is not None:
            query["cursor"] = page.cursor
        data = await self.transport.request("GET", "/booking-resources", query=query)
        raw_items = cast("list[dict[str, object]]", data["items"])
        next_cursor = cast("str | None", data.get("next_cursor"))
        return Page(
            items=tuple(_parse_resource(item) for item in raw_items),
            next_cursor=next_cursor,
        )


type AsyncRunner = Callable[[Callable[[], Awaitable[None]]], None]
