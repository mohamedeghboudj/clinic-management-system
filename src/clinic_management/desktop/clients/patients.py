"""Desktop API client for clinic patient registration and paginated search."""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ValidationError


def _parse_receipt(data: dict[str, object]) -> CommandReceipt:
    """Decode a CommandReceipt JSON payload from the API."""
    ver = data.get("resource_version")
    if type(ver) is not int:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    return CommandReceipt(
        key=UUID(str(data["key"])),
        operation=str(data["operation"]),
        resource_id=UUID(str(data["resource_id"])),
        resource_version=ver,
        committed_at=datetime.fromisoformat(str(data["committed_at"])),
    )


def _parse_summary(item: object) -> PatientSummary:
    """Decode a single PatientSummary JSON item."""
    if not isinstance(item, dict):
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    ver = item.get("version")
    if type(ver) is not int:
        raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
    phone = item.get("phone")
    return PatientSummary(
        patient_id=UUID(str(item["patient_id"])),
        patient_number=str(item["patient_number"]),
        display_name=str(item["display_name"]),
        phone=str(phone) if phone is not None else None,
        version=ver,
    )


class PatientApiClient:
    """Send patient registration and search requests exclusively through VisitClient."""

    def __init__(self, visit_client: VisitClient) -> None:
        """Bind the patient client to the authenticated VisitClient."""
        self.visit_client = visit_client

    async def register(
        self,
        *,
        given_name: str,
        family_name: str,
        contact: ContactInfo,
        birth_date: date | None,
        key: UUID,
    ) -> CommandReceipt:
        """Register a patient with an explicit idempotency key."""
        body: dict[str, object] = {
            "given_name": given_name,
            "family_name": family_name,
            "contact": {"phone": contact.phone, "email": contact.email},
            "birth_date": birth_date.isoformat() if birth_date is not None else None,
        }
        data = await self.visit_client.request("POST", "/patients", body=body, key=key)
        return _parse_receipt(data)

    async def search(self, query: str, *, page: PageRequest) -> Page[PatientSummary]:
        """Search clinic patients with bounded pagination."""
        params: dict[str, str] = {"query": query, "limit": str(page.limit)}
        if page.cursor is not None:
            params["cursor"] = page.cursor
        data = await self.visit_client.request("GET", "/patients", query=params)
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
        next_cursor = data.get("next_cursor")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise ValidationError(code="INVALID_VALUE", message_key="api.response.invalid")
        return Page(
            items=tuple(_parse_summary(item) for item in raw_items),
            next_cursor=next_cursor,
        )
