"""Typed, read-only visit and ledger lookups for the active desktop session."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import ValidationError


class ReferenceTransport(Protocol):
    """Use the authenticated VisitClient without storing a separate token."""

    async def request(
        self, method: str, path: str, *, query: dict[str, str] | None = None
    ) -> dict[str, object]:
        """Return a decoded API response."""
        ...


@dataclass(frozen=True, slots=True)
class VisitReference:
    """Identify a visit without any note, price or clinical history."""

    patient_id: UUID
    appointment_id: UUID
    consultation_id: UUID


@dataclass(frozen=True, slots=True)
class PaymentReference:
    """Represent one invoice payment and the amount still reversible in DZD."""

    payment_id: UUID
    amount: Decimal
    remaining: Decimal
    method: PaymentMethod
    received_at: datetime


@dataclass(frozen=True, slots=True)
class PaymentPage:
    """Expose authorized actions on one version of a DZD invoice."""

    invoice_id: UUID
    version: int
    can_issue: bool
    can_record: bool
    can_reverse: bool
    items: tuple[PaymentReference, ...]
    next_after: UUID | None


def _invalid() -> ValidationError:
    """Return a data-free error for stale, inconsistent or malformed references."""
    return ValidationError(code="INVALID_VALUE", message_key="reference.invalid")


def _uuid(value: object) -> UUID:
    """Decode a nonzero reference."""
    result = UUID(str(value))
    if not result.int:
        raise _invalid()
    return result


def _amount(text: object) -> Decimal:
    """Accept only canonical positive or zero DZD strings from numeric(18,2)."""
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,16}\.[0-9]{2}", text):
        raise _invalid()
    return Decimal(text)


def _payment(row: object) -> PaymentReference:
    """Reject non-finite, negative or inconsistent payment details."""
    if not isinstance(row, dict):
        raise _invalid()
    total = _amount(row["amount"])
    left = _amount(row["remaining"])
    timestamp = datetime.fromisoformat(row["received_at"])
    if timestamp.tzinfo is None or total <= 0 or not 0 <= left <= total:
        raise _invalid()
    return PaymentReference(
        _uuid(row["payment_id"]), total, left, PaymentMethod(row["method"]), timestamp
    )


class ReferenceClient:
    """Resolve references inside one verified session before rendering or submitting."""

    def __init__(self, transport: ReferenceTransport) -> None:
        """Bind the current host's authenticated client."""
        self.transport = transport

    async def checked_in_visit(self, patient_id: UUID, appointment_id: UUID) -> UUID | None:
        """Resolve an assigned, checked-in appointment before handing it to clinical care."""
        data = await self.transport.request("GET", f"/appointments/{appointment_id}/context")
        try:
            if (
                _uuid(data["appointment_id"]) != appointment_id
                or _uuid(data["patient_id"]) != patient_id
                or data["status"] != AppointmentStatus.CHECKED_IN.value
            ):
                raise _invalid()
            value = data["consultation_id"]
            return None if value is None else _uuid(value)
        except (KeyError, ValueError) as error:
            raise _invalid() from error

    async def require_visit(
        self, *, patient_id: UUID, appointment_id: UUID, consultation_id: UUID | None
    ) -> None:
        """Reject mismatched visits. Pass None only before starting a new consultation."""
        data = await self.transport.request("GET", f"/appointments/{appointment_id}/context")
        try:
            if (
                _uuid(data["appointment_id"]) != appointment_id
                or _uuid(data["patient_id"]) != patient_id
                or data["consultation_id"] != (str(consultation_id) if consultation_id else None)
                or (
                    consultation_id is None and data["status"] != AppointmentStatus.CHECKED_IN.value
                )
            ):
                raise _invalid()
        except (KeyError, ValueError) as error:
            raise _invalid() from error

    async def billable(self, consultation_id: UUID) -> VisitReference:
        """Resolve a known finalized consultation ID for a separate cashier session."""
        data = await self.transport.request(
            "GET", f"/consultations/{consultation_id}/billing-context"
        )
        try:
            if _uuid(data["consultation_id"]) != consultation_id:
                raise _invalid()
            return VisitReference(
                _uuid(data["patient_id"]), _uuid(data["appointment_id"]), consultation_id
            )
        except (KeyError, ValueError) as error:
            raise _invalid() from error

    async def payments(self, invoice_id: UUID, *, after: UUID | None = None) -> PaymentPage:
        """Load a versioned ledger page and reject malformed or unrelated responses."""
        data = await self.transport.request(
            "GET",
            f"/invoices/{invoice_id}/payments",
            query={"after": str(after)} if after else None,
        )
        try:
            rows, version = data["items"], data["version"]
            issue, record, reverse = data["can_issue"], data["can_record"], data["can_reverse"]
            if (
                _uuid(data["invoice_id"]) != invoice_id
                or data["currency"] != "DZD"
                or type(version) is not int
                or version < 0
                or not isinstance(rows, list)
                or len(rows) > 50
                or not all(type(flag) is bool for flag in (issue, record, reverse))
            ):
                raise _invalid()
            items = tuple(_payment(row) for row in rows)
            ids = [item.payment_id for item in items]
            cursor = data["next_after"]
            if ids != sorted(set(ids)) or (after and ids and ids[0] <= after):
                raise _invalid()
            if cursor is not None and (len(ids) != 50 or cursor != str(ids[-1])):
                raise _invalid()
            return PaymentPage(
                invoice_id,
                version,
                bool(issue),
                bool(record),
                bool(reverse),
                items,
                ids[-1] if cursor is not None else None,
            )
        except (KeyError, ValueError, TypeError) as error:
            raise _invalid() from error
