"""Typed clinical desktop API client wrapping the shared ``VisitClient`` transport."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Protocol, cast
from uuid import UUID, uuid4

from clinic_management.application.clinical.codec import normalize_prescription_items
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import (
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.money import Money


class JsonTransport(Protocol):
    """Minimal transport subset satisfied by PR #54's ``VisitClient``."""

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
        """Issue an authorized HTTPS API request and return decoded JSON object."""
        ...


def _decode_receipt(data: dict[str, object]) -> CommandReceipt:
    """Decode wire command acknowledgment into ``CommandReceipt``."""
    return CommandReceipt(
        key=UUID(str(data["key"])),
        operation=str(data["operation"]),
        resource_id=UUID(str(data["resource_id"])),
        resource_version=int(cast("int", data["resource_version"])),
        committed_at=datetime.fromisoformat(str(data["committed_at"])),
    )


def _decode_entry(data: dict[str, object]) -> ClinicalEntry:
    """Decode wire clinical entry payload into immutable ``ClinicalEntry``."""
    cons = data.get("consultation_id")
    return ClinicalEntry(
        id=UUID(str(data["id"])),
        clinic_id=UUID(str(data["clinic_id"])),
        patient_id=UUID(str(data["patient_id"])),
        consultation_id=UUID(str(cons)) if cons is not None else None,
        author_id=UUID(str(data["author_id"])),
        kind=str(data["kind"]),
        content=str(data["content"]),
        recorded_at=datetime.fromisoformat(str(data["recorded_at"])),
    )


def _decode_amendment(data: dict[str, object]) -> ClinicalAmendment:
    """Decode wire amendment payload into immutable ``ClinicalAmendment``."""
    return ClinicalAmendment(
        id=UUID(str(data["id"])),
        clinic_id=UUID(str(data["clinic_id"])),
        patient_id=UUID(str(data["patient_id"])),
        entry_id=UUID(str(data["entry_id"])),
        author_id=UUID(str(data["author_id"])),
        reason=str(data["reason"]),
        replacement_content=str(data["replacement_content"]),
        recorded_at=datetime.fromisoformat(str(data["recorded_at"])),
    )


class ClinicalApiClient:
    """Desktop HTTPS client adapter for consultation, prescription and history endpoints."""

    def __init__(
        self,
        transport: JsonTransport,
        *,
        new_key: Callable[[], UUID] = uuid4,
    ) -> None:
        """Bind clinical client operations to an authenticated transport session."""
        self._transport = transport
        self._new_key = new_key

    @property
    def transport(self) -> JsonTransport:
        """Expose underlying clinic-scoped HTTP transport."""
        return self._transport

    async def start_consultation(
        self, appointment_id: UUID, note: str, *, key: UUID | None = None
    ) -> CommandReceipt:
        """Send ``POST /consultations`` for a checked-in appointment."""
        raw = await self._transport.request(
            "POST",
            "/consultations",
            body={"appointment_id": str(appointment_id), "note": note},
            key=key or self._new_key(),
        )
        return _decode_receipt(raw)

    async def save_note(
        self,
        consultation_id: UUID,
        note: str,
        expected_version: int,
        *,
        key: UUID | None = None,
    ) -> CommandReceipt:
        """Send ``PATCH /consultations/{id}/note`` with ``If-Match`` optimistic version."""
        raw = await self._transport.request(
            "PATCH",
            f"/consultations/{consultation_id}/note",
            body={"note": note},
            key=key or self._new_key(),
            version=expected_version,
        )
        return _decode_receipt(raw)

    async def finalize_consultation(
        self,
        consultation_id: UUID,
        expected_version: int,
        *,
        key: UUID | None = None,
    ) -> CommandReceipt:
        """Send ``POST /consultations/{id}/finalize`` with ``If-Match`` optimistic version."""
        raw = await self._transport.request(
            "POST",
            f"/consultations/{consultation_id}/finalize",
            body={},
            key=key or self._new_key(),
            version=expected_version,
        )
        return _decode_receipt(raw)

    async def amend_entry(
        self,
        entry_id: UUID,
        reason: str,
        replacement_content: str,
        *,
        key: UUID | None = None,
    ) -> CommandReceipt:
        """Send ``POST /clinical-entries/{id}/amendments`` for an immutable correction."""
        raw = await self._transport.request(
            "POST",
            f"/clinical-entries/{entry_id}/amendments",
            body={"reason": reason, "replacement_content": replacement_content},
            key=key or self._new_key(),
        )
        return _decode_receipt(raw)

    async def issue_prescription(
        self,
        consultation_id: UUID,
        items: tuple[PrescriptionItem, ...],
        *,
        key: UUID | None = None,
    ) -> CommandReceipt:
        """Send ``POST /prescriptions`` with ordered medication line items."""
        raw = await self._transport.request(
            "POST",
            "/prescriptions",
            body={
                "consultation_id": str(consultation_id),
                "items": normalize_prescription_items(items),
            },
            key=key or self._new_key(),
        )
        return _decode_receipt(raw)

    async def get_history(
        self,
        patient_id: UUID,
        *,
        limit: int = 25,
        cursor: str | None = None,
    ) -> Page[ClinicalEntrySummary]:
        """Fetch ``GET /patients/{id}/history`` narrative-free paginated index."""
        query: dict[str, str] = {"limit": str(limit)}
        if cursor is not None:
            query["cursor"] = cursor
        raw = await self._transport.request("GET", f"/patients/{patient_id}/history", query=query)
        raw_items = cast("list[dict[str, object]]", raw["items"])
        items = tuple(
            ClinicalEntrySummary(
                entry_id=UUID(str(row["entry_id"])),
                patient_id=UUID(str(row["patient_id"])),
                kind=str(row["kind"]),
                author_id=UUID(str(row["author_id"])),
                recorded_at=datetime.fromisoformat(str(row["recorded_at"])),
                amended=bool(row["amended"]),
            )
            for row in raw_items
        )
        raw_cursor = raw.get("next_cursor")
        return Page(items=items, next_cursor=str(raw_cursor) if raw_cursor is not None else None)

    async def list_services(
        self, *, limit: int = 25, cursor: str | None = None
    ) -> Page[ServiceSnapshot]:
        """Fetch ``GET /services`` billing-safe active catalogue items."""
        query: dict[str, str] = {"limit": str(limit)}
        if cursor is not None:
            query["cursor"] = cursor
        raw = await self._transport.request("GET", "/services", query=query)
        raw_items = cast("list[dict[str, object]]", raw["items"])
        items = tuple(
            ServiceSnapshot(
                service_id=UUID(str(row["service_id"])),
                description=str(row["description"]),
                unit_price=Money(
                    amount=Decimal(str(cast("dict[str, object]", row["unit_price"])["amount"])),
                    currency=str(cast("dict[str, object]", row["unit_price"])["currency"]),
                ),
            )
            for row in raw_items
        )
        raw_cursor = raw.get("next_cursor")
        return Page(items=items, next_cursor=str(raw_cursor) if raw_cursor is not None else None)

    async def get_consultation(self, consultation_id: UUID) -> ConsultationView:
        """Fetch ``GET /consultations/{id}`` view and current optimistic version."""
        raw = await self._transport.request("GET", f"/consultations/{consultation_id}")
        return ConsultationView(
            consultation_id=UUID(str(raw["consultation_id"])),
            appointment_id=UUID(str(raw["appointment_id"])),
            note=str(raw["note"]),
            status=ConsultationStatus(str(raw["status"])),
            version=int(cast("int", raw["version"])),
        )

    async def get_corrections(self, entry_id: UUID) -> EntryHistory:
        """Fetch ``GET /clinical-entries/{id}`` original entry and ordered amendments."""
        raw = await self._transport.request("GET", f"/clinical-entries/{entry_id}")
        original = _decode_entry(cast("dict[str, object]", raw["original"]))
        raw_amendments = cast("list[dict[str, object]]", raw["amendments"])
        amendments = tuple(_decode_amendment(item) for item in raw_amendments)
        return EntryHistory(original=original, amendments=amendments)
