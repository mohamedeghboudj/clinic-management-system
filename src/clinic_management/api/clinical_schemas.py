"""HTTP wire request validation and response serialization for clinical endpoints."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from uuid import UUID

from clinic_management.application.clinical.codec import (
    format_utc_iso,
    normalize_prescription_item,
    parse_prescription_items,
)
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import MAX_PAGE_SIZE, Page, PageRequest
from clinic_management.application.contracts.visit import (
    CommandContext,
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.domain.shared.money import Money

_START_KEYS = frozenset({"appointment_id", "note"})
_NOTE_KEYS = frozenset({"note"})
_AMEND_KEYS = frozenset({"reason", "replacement_content"})
_PRESCRIBE_KEYS = frozenset({"consultation_id", "items"})


def parse_uuid(raw: object, *, message_key: str) -> UUID:
    """Parse canonical UUID text from headers, paths or JSON fields."""
    if not isinstance(raw, str):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    try:
        parsed = UUID(raw)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key) from exc
    if str(parsed) != raw:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return parsed


def require_strict_object(body: object, *, expected_keys: frozenset[str]) -> Mapping[str, object]:
    """Validate that JSON body is an object with exact allowed keys and no extras."""
    if not isinstance(body, Mapping):
        raise ValidationError(code="INVALID_VALUE", message_key="request.body.invalid")
    unknown = set(body.keys()) - expected_keys
    if unknown:
        raise ValidationError(code="INVALID_VALUE", message_key="request.fields.unknown")
    missing = expected_keys - set(body.keys())
    if missing:
        raise ValidationError(code="INVALID_VALUE", message_key="request.fields.missing")
    return body


def parse_command_context_headers(
    principal: Principal,
    headers: Mapping[str, str],
    correlation_id: UUID,
) -> CommandContext:
    """Construct verified ``CommandContext`` from headers without trusting client actor fields."""
    raw_key = headers.get("Idempotency-Key")
    if raw_key is None:
        raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid")
    return CommandContext(
        principal=principal,
        key=parse_uuid(raw_key, message_key="command.key.invalid"),
        correlation_id=correlation_id,
    )


def parse_expected_version_header(headers: Mapping[str, str]) -> int:
    """Parse required strong quoted integer ``If-Match`` header matching platform format."""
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


def parse_page_query(query: Mapping[str, str]) -> PageRequest:
    """Parse bounded cursor query parameters ``limit`` and ``cursor`` safely."""
    allowed_query_keys = {"limit", "cursor"}
    if not set(query.keys()).issubset(allowed_query_keys):
        raise ValidationError(code="INVALID_VALUE", message_key="request.fields.unknown")
    limit = 25
    if "limit" in query:
        raw_limit = query["limit"]
        if not raw_limit.isascii() or not raw_limit.isdecimal():
            raise ValidationError(code="INVALID_VALUE", message_key="paging.limit.invalid")
        limit = int(raw_limit)
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValidationError(code="INVALID_VALUE", message_key="paging.limit.invalid")
    return PageRequest(limit=limit, cursor=query.get("cursor"))


def decode_start_payload(body: object) -> tuple[UUID, str]:
    """Decode ``POST /consultations`` JSON payload strictly."""
    obj = require_strict_object(body, expected_keys=_START_KEYS)
    appointment_id = parse_uuid(obj["appointment_id"], message_key="appointment.id.invalid")
    note = obj["note"]
    if not isinstance(note, str):
        raise ValidationError(code="INVALID_VALUE", message_key="clinical.note.invalid")
    return appointment_id, note


def decode_note_payload(body: object) -> str:
    """Decode ``PATCH /consultations/{consultation_id}/note`` JSON payload strictly."""
    obj = require_strict_object(body, expected_keys=_NOTE_KEYS)
    note = obj["note"]
    if not isinstance(note, str):
        raise ValidationError(code="INVALID_VALUE", message_key="clinical.note.invalid")
    return note


def decode_amend_payload(body: object) -> tuple[str, str]:
    """Decode ``POST /clinical-entries/{entry_id}/amendments`` JSON payload strictly."""
    obj = require_strict_object(body, expected_keys=_AMEND_KEYS)
    reason = obj["reason"]
    replacement = obj["replacement_content"]
    if not isinstance(reason, str):
        raise ValidationError(code="INVALID_VALUE", message_key="clinical.amendment.reason.invalid")
    if not isinstance(replacement, str):
        raise ValidationError(
            code="INVALID_VALUE", message_key="clinical.replacement_content.invalid"
        )
    return reason, replacement


def decode_prescribe_payload(body: object) -> tuple[UUID, tuple[PrescriptionItem, ...]]:
    """Decode ``POST /prescriptions`` JSON payload into validated ordered items."""
    obj = require_strict_object(body, expected_keys=_PRESCRIBE_KEYS)
    consultation_id = parse_uuid(
        obj["consultation_id"], message_key="clinical.consultation.id.invalid"
    )
    items = parse_prescription_items(obj["items"])
    return consultation_id, items


def encode_receipt(receipt: CommandReceipt) -> dict[str, object]:
    """Serialize a ``CommandReceipt`` per the connected-visit wire contract."""
    return {
        "key": str(receipt.key),
        "operation": receipt.operation,
        "resource_id": str(receipt.resource_id),
        "resource_version": receipt.resource_version,
        "committed_at": format_utc_iso(receipt.committed_at),
    }


def encode_money(money: Money) -> dict[str, str]:
    """Serialize ``Money`` as exact decimal string plus ISO currency code."""
    return {
        "amount": f"{money.amount.quantize(Decimal('0.01'))}",
        "currency": money.currency,
    }


def encode_entry_summary(summary: ClinicalEntrySummary) -> dict[str, object]:
    """Serialize ``ClinicalEntrySummary`` without clinical narrative fields."""
    return {
        "entry_id": str(summary.entry_id),
        "patient_id": str(summary.patient_id),
        "kind": summary.kind,
        "author_id": str(summary.author_id),
        "recorded_at": format_utc_iso(summary.recorded_at),
        "amended": summary.amended,
    }


def encode_service_snapshot(snapshot: ServiceSnapshot) -> dict[str, object]:
    """Serialize billing-safe ``ServiceSnapshot`` without clinical details."""
    return {
        "service_id": str(snapshot.service_id),
        "description": snapshot.description,
        "unit_price": encode_money(snapshot.unit_price),
    }


def encode_consultation_view(view: ConsultationView) -> dict[str, object]:
    """Serialize ``ConsultationView`` matching the exact frozen DTO fields."""
    return {
        "consultation_id": str(view.consultation_id),
        "appointment_id": str(view.appointment_id),
        "note": view.note,
        "status": view.status.value,
        "version": view.version,
    }


def encode_entry(entry: ClinicalEntry) -> dict[str, object]:
    """Serialize immutable ``ClinicalEntry`` DTO."""
    return {
        "id": str(entry.id),
        "clinic_id": str(entry.clinic_id),
        "patient_id": str(entry.patient_id),
        "consultation_id": str(entry.consultation_id) if entry.consultation_id else None,
        "author_id": str(entry.author_id),
        "kind": entry.kind,
        "content": entry.content,
        "recorded_at": format_utc_iso(entry.recorded_at),
    }


def encode_amendment(amendment: ClinicalAmendment) -> dict[str, object]:
    """Serialize immutable ``ClinicalAmendment`` DTO."""
    return {
        "id": str(amendment.id),
        "clinic_id": str(amendment.clinic_id),
        "patient_id": str(amendment.patient_id),
        "entry_id": str(amendment.entry_id),
        "author_id": str(amendment.author_id),
        "reason": amendment.reason,
        "replacement_content": amendment.replacement_content,
        "recorded_at": format_utc_iso(amendment.recorded_at),
    }


def encode_entry_history(history: EntryHistory) -> dict[str, object]:
    """Serialize ``EntryHistory`` preserving original entry and ordered corrections."""
    return {
        "original": encode_entry(history.original),
        "amendments": [encode_amendment(item) for item in history.amendments],
    }


def encode_page(
    items: list[dict[str, object]],
    page: Page[object],
) -> dict[str, object]:
    """Wrap encoded DTO items and opaque continuation cursor into wire ``Page`` object."""
    return {"items": items, "next_cursor": page.next_cursor}


def encode_prescription_items(items: tuple[PrescriptionItem, ...]) -> list[dict[str, object]]:
    """Serialize ordered prescription items using the shared wire codec."""
    return [normalize_prescription_item(item) for item in items]
