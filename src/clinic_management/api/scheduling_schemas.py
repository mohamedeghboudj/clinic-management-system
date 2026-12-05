"""Strict JSON wire decoders and DTO encoders for the scheduling HTTP API."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import Literal, TypeVar
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.scheduling import AppointmentSummary
from clinic_management.application.contracts.visit import (
    BookingResource,
    CommandContext,
    CommandReceipt,
)
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.domain.shared.time_slot import TimeSlot

T = TypeVar("T")


def parse_uuid(raw: object, *, field: str) -> UUID:
    """Parse a canonical UUID string, raising ``ValidationError`` on failure.

    Args:
        raw: Input value to parse.
        field: Field name for safe error reporting.

    Returns:
        Parsed ``UUID`` instance.

    Raises:
        ValidationError: If ``raw`` is not a valid UUID string.
    """
    if not isinstance(raw, str):
        raise ValidationError(
            code="INVALID_VALUE",
            message_key=f"scheduling.{field}.invalid",
            safe_details={"field": field},
        )
    try:
        return UUID(raw)
    except ValueError as exc:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key=f"scheduling.{field}.invalid",
            safe_details={"field": field},
        ) from exc


def parse_command_headers(
    headers: Mapping[str, str], *, principal: Principal, correlation_id: UUID
) -> CommandContext:
    """Build a ``CommandContext`` from verified identity and ``Idempotency-Key`` header.

    Args:
        headers: Request HTTP headers.
        principal: Server-verified clinic principal.
        correlation_id: Server-generated request correlation UUID.

    Returns:
        Validated ``CommandContext``.

    Raises:
        ValidationError: If ``Idempotency-Key`` is missing or not a valid UUID.
    """
    raw_key = headers.get("Idempotency-Key")
    if raw_key is None:
        raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid")
    try:
        key = UUID(raw_key)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid") from exc
    return CommandContext(principal=principal, key=key, correlation_id=correlation_id)


def parse_if_match(headers: Mapping[str, str]) -> int:
    """Parse a strong quoted nonnegative integer ``If-Match`` header.

    Args:
        headers: Request HTTP headers.

    Returns:
        Nonnegative integer aggregate version.

    Raises:
        ValidationError: If ``If-Match`` is missing or malformed.
    """
    value = headers.get("If-Match", "")
    digits = value[1:-1]
    if (
        not value.startswith('"')
        or not value.endswith('"')
        or not digits.isascii()
        or not digits.isdecimal()
        or len(digits) > 10
    ):
        raise ValidationError(code="INVALID_VALUE", message_key="version.invalid")
    return int(digits)


def _require_exact_keys(
    body: object, *, required: frozenset[str], message_key: str
) -> Mapping[str, object]:
    """Validate that a JSON object has exact expected keys and no unknown fields."""
    if not isinstance(body, Mapping):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    keys = frozenset(body.keys())
    if keys != required:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return body


def decode_time_slot(raw: object) -> TimeSlot:
    """Decode ``{"start": "...", "end": "..."}`` into a validated ``TimeSlot``.

    Args:
        raw: JSON value representing a time slot.

    Returns:
        Validated aware half-open ``TimeSlot``.

    Raises:
        ValidationError: If keys are missing/extra or timestamps are invalid.
    """
    obj = _require_exact_keys(
        raw, required=frozenset({"start", "end"}), message_key="scheduling.slot.invalid"
    )
    start_raw, end_raw = obj["start"], obj["end"]
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        raise ValidationError(code="INVALID_VALUE", message_key="scheduling.slot.invalid")
    try:
        start = datetime.fromisoformat(start_raw)
        end = datetime.fromisoformat(end_raw)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="scheduling.slot.invalid") from exc
    return TimeSlot(start=start, end=end)


def decode_book_payload(body: object) -> tuple[UUID, UUID, UUID, TimeSlot]:
    """Decode ``POST /appointments`` JSON payload.

    Args:
        body: Parsed JSON object.

    Returns:
        Tuple of ``(patient_id, doctor_id, room_id, slot)``.
    """
    obj = _require_exact_keys(
        body,
        required=frozenset({"patient_id", "doctor_id", "room_id", "slot"}),
        message_key="scheduling.book.invalid_payload",
    )
    return (
        parse_uuid(obj["patient_id"], field="patient_id"),
        parse_uuid(obj["doctor_id"], field="doctor_id"),
        parse_uuid(obj["room_id"], field="room_id"),
        decode_time_slot(obj["slot"]),
    )


def decode_cancel_payload(body: object) -> str:
    """Decode ``POST /appointments/{id}/cancel`` JSON payload.

    Args:
        body: Parsed JSON object.

    Returns:
        Non-empty cancellation reason string.
    """
    obj = _require_exact_keys(
        body, required=frozenset({"reason"}), message_key="scheduling.cancel.invalid_payload"
    )
    reason = obj["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="appointment.cancellation_reason.invalid",
            safe_details={"field": "reason"},
        )
    return reason


def decode_reschedule_payload(body: object) -> TimeSlot:
    """Decode ``POST /appointments/{id}/reschedule`` JSON payload.

    Args:
        body: Parsed JSON object.

    Returns:
        Validated replacement ``TimeSlot``.
    """
    obj = _require_exact_keys(
        body, required=frozenset({"slot"}), message_key="scheduling.reschedule.invalid_payload"
    )
    return decode_time_slot(obj["slot"])


def parse_page_query(query: Mapping[str, str]) -> PageRequest:
    """Parse ``limit`` and ``cursor`` query parameters into ``PageRequest``."""
    raw_limit = query.get("limit")
    limit = 25
    if raw_limit is not None:
        if not raw_limit.isascii() or not raw_limit.isdecimal():
            raise ValidationError(code="INVALID_VALUE", message_key="paging.limit.invalid")
        limit = int(raw_limit)
    cursor = query.get("cursor")
    return PageRequest(limit=limit, cursor=cursor)


def parse_schedule_query(query: Mapping[str, str]) -> tuple[UUID, date, PageRequest]:
    """Parse ``GET /appointments`` query parameters."""
    doctor_id = parse_uuid(query.get("doctor_id"), field="doctor_id")
    raw_day = query.get("day")
    if not isinstance(raw_day, str):
        raise ValidationError(code="INVALID_VALUE", message_key="scheduling.day.invalid")
    try:
        day = date.fromisoformat(raw_day)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="scheduling.day.invalid") from exc
    return doctor_id, day, parse_page_query(query)


def parse_resources_query(
    query: Mapping[str, str],
) -> tuple[Literal["doctor", "room"], PageRequest]:
    """Parse ``GET /booking-resources`` query parameters."""
    kind = query.get("kind")
    if kind not in {"doctor", "room"}:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="scheduling.resource_kind.invalid",
            safe_details={"field": "kind"},
        )
    typed_kind: Literal["doctor", "room"] = "doctor" if kind == "doctor" else "room"
    return typed_kind, parse_page_query(query)


def encode_receipt(receipt: CommandReceipt) -> dict[str, object]:
    """Serialize ``CommandReceipt`` to its wire JSON dictionary."""
    return {
        "key": str(receipt.key),
        "operation": receipt.operation,
        "resource_id": str(receipt.resource_id),
        "resource_version": receipt.resource_version,
        "committed_at": receipt.committed_at.isoformat(),
    }


def encode_appointment_summary(summary: AppointmentSummary) -> dict[str, object]:
    """Serialize ``AppointmentSummary`` to its wire JSON dictionary."""
    return {
        "appointment_id": str(summary.appointment_id),
        "patient_id": str(summary.patient_id),
        "doctor_id": str(summary.doctor_id),
        "room_id": str(summary.room_id),
        "slot": {
            "start": summary.slot.start.isoformat(),
            "end": summary.slot.end.isoformat(),
        },
        "status": summary.status.value,
        "version": summary.version,
    }


def encode_booking_resource(resource: BookingResource) -> dict[str, object]:
    """Serialize ``BookingResource`` to its wire JSON dictionary."""
    return {"id": str(resource.id), "label": resource.label}


def encode_page(page: Page[T], encoder: Callable[[T], dict[str, object]]) -> dict[str, object]:
    """Serialize a bounded ``Page[T]`` to ``{"items": [...], "next_cursor": ...}``."""
    return {
        "items": [encoder(item) for item in page.items],
        "next_cursor": page.next_cursor,
    }
