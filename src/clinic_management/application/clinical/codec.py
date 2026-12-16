"""Canonical serialization, validation and command-digest helpers for clinical care."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from clinic_management.domain.access.enums import Permission
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.shared.errors import ValidationError

CLINICAL_FIELDS = frozenset({"note", "content", "replacement_content", "reason"})
ALLOWED_SERVICES_READ_PERMISSIONS = (
    Permission.BILLING_READ,
    Permission.BILLING_WRITE,
    Permission.CLINICAL_READ,
    Permission.CLINICAL_WRITE,
)

HISTORY_CURSOR_QUERY = "clinical.history.recorded_at_desc_id_desc"
SERVICES_CURSOR_QUERY = "clinical.services.active.code_asc_id_asc"

_MED_KEYS = frozenset({"name", "strength", "form"})
_ITEM_KEYS = frozenset({"medication", "dose", "route", "frequency", "duration", "instructions"})


def clinical_command_digest(
    operation: str,
    target: str,
    version: int | None,
    body: Mapping[str, object],
) -> bytes:
    """Hash canonical command identity so replays match byte-for-byte.

    Args:
        operation: Qualified protocol method name (e.g. ``ClinicalWorkflow.save_note``).
        target: Canonical target identifier string (or shared collection marker).
        version: Expected aggregate version for versioned commands, or None.
        body: Normalized JSON-serializable command payload mapping.

    Returns:
        A 32-byte SHA-256 digest matching the infrastructure receipt store.
    """
    canonical = json.dumps(
        [operation, target, version, dict(body)],
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(canonical).digest()


def _optional_str(mapping: Mapping[str, object], key: str, *, error_key: str) -> str | None:
    """Extract an optional string field from a validated mapping.

    Args:
        mapping: Source JSON object mapping.
        key: Field name to read.
        error_key: Error key used when the field has a non-string type.

    Returns:
        The string value or None.

    Raises:
        ValidationError: If the field is present, non-None and not a str.
    """
    value = mapping.get(key)
    if value is not None and not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key=error_key)
    return value


def _required_str(mapping: Mapping[str, object], key: str, *, error_key: str) -> str:
    """Extract a required string field from a validated mapping.

    Args:
        mapping: Source JSON object mapping.
        key: Field name to read.
        error_key: Error key used when the field is missing or not a str.

    Returns:
        The string value (domain validation enforces non-emptiness).

    Raises:
        ValidationError: If the field is missing or not a str.
    """
    value = mapping.get(key)
    if not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key=error_key)
    return value


def normalize_prescription_item(item: PrescriptionItem) -> dict[str, object]:
    """Convert one ``PrescriptionItem`` into its canonical wire representation.

    Args:
        item: Validated domain prescription item.

    Returns:
        Ordered canonical dictionary matching the HTTP wire contract.
    """
    return {
        "medication": {
            "name": item.medication.name,
            "strength": item.medication.strength,
            "form": item.medication.form,
        },
        "dose": item.dose,
        "route": item.route,
        "frequency": item.frequency,
        "duration": item.duration,
        "instructions": item.instructions,
    }


def normalize_prescription_items(items: Sequence[PrescriptionItem]) -> list[dict[str, object]]:
    """Normalize an ordered sequence of prescription items for hashing or JSON encoding.

    Args:
        items: Sequence of domain ``PrescriptionItem`` objects.

    Returns:
        List of canonical wire dictionaries in the original item order.

    Raises:
        ValidationError: If any entry is not a ``PrescriptionItem``.
    """
    normalized: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, PrescriptionItem):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="clinical.prescription.item.invalid",
            )
        normalized.append(normalize_prescription_item(item))
    return normalized


def parse_prescription_items(raw_items: object) -> tuple[PrescriptionItem, ...]:
    """Validate untrusted JSON wire items into domain ``PrescriptionItem`` objects.

    Args:
        raw_items: Wire payload array of prescription item objects.

    Returns:
        Immutable ordered tuple of validated ``PrescriptionItem`` instances.

    Raises:
        ValidationError: If structure, required keys or nested fields are invalid
            or contain unknown keys.
    """
    if not isinstance(raw_items, list) or not raw_items:
        raise ValidationError(code="INVALID_VALUE", message_key="clinical.prescription.items.empty")
    parsed: list[PrescriptionItem] = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not set(raw.keys()).issubset(_ITEM_KEYS):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="clinical.prescription.item.invalid",
            )
        raw_med = raw.get("medication")
        if not isinstance(raw_med, dict) or not set(raw_med.keys()).issubset(_MED_KEYS):
            raise ValidationError(
                code="INVALID_VALUE",
                message_key="clinical.medication.invalid",
            )
        med = Medication(
            name=_required_str(raw_med, "name", error_key="clinical.medication.name.empty"),
            strength=_optional_str(
                raw_med, "strength", error_key="clinical.medication.strength.invalid"
            ),
            form=_optional_str(raw_med, "form", error_key="clinical.medication.form.invalid"),
        )
        parsed.append(
            PrescriptionItem(
                medication=med,
                dose=_required_str(raw, "dose", error_key="clinical.prescription_item.dose.empty"),
                route=_required_str(
                    raw, "route", error_key="clinical.prescription_item.route.empty"
                ),
                frequency=_required_str(
                    raw, "frequency", error_key="clinical.prescription_item.frequency.empty"
                ),
                duration=_required_str(
                    raw, "duration", error_key="clinical.prescription_item.duration.empty"
                ),
                instructions=_optional_str(
                    raw, "instructions", error_key="clinical.prescription_item.instructions.invalid"
                ),
            )
        )
    return tuple(parsed)


def format_utc_iso(value: datetime) -> str:
    """Format an aware timestamp as canonical ISO-8601 UTC string.

    Args:
        value: Aware datetime object.

    Returns:
        ISO-8601 timestamp string.
    """
    return value.isoformat()


def validate_nonnegative_int(value: object, *, message_key: str) -> int:
    """Validate that a version or counter is an integer and nonnegative.

    Args:
        value: Value to check.
        message_key: Error key raised on invalid input.

    Returns:
        Validated nonnegative integer.

    Raises:
        ValidationError: If the value is a bool, non-int or negative.
    """
    if type(value) is not int or value < 0:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return value


def validate_uuid_value(value: object, *, message_key: str) -> UUID:
    """Verify a value is a UUID instance, rejecting arbitrary objects.

    Args:
        value: Candidate UUID object.
        message_key: Error key raised when invalid.

    Returns:
        The validated UUID.

    Raises:
        ValidationError: If not a UUID instance.
    """
    if not isinstance(value, UUID):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return value


def encode_scoped_cursor(payload: Mapping[str, str]) -> str:
    """Encode stable query-bound cursor data as ASCII URL-safe base64 without padding.

    Args:
        payload: Canonical cursor dictionary bound to query scope and keyset values.

    Returns:
        Opaque ASCII cursor string within paging limits.
    """
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_scoped_cursor(
    cursor: str,
    *,
    required_keys: frozenset[str],
    expected_scope: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Decode and validate a keyset pagination cursor against its required keys and scope.

    Args:
        cursor: Client-supplied ASCII cursor token.
        required_keys: Exact full set of keys expected in the decoded cursor object.
        expected_scope: Expected fixed query/tenant/filter key-value bindings.

    Returns:
        Validated string cursor fields.

    Raises:
        ValidationError: If the token is malformed, corrupted or bound to another query.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid") from exc
    if (
        not isinstance(decoded, dict)
        or set(decoded.keys()) != required_keys
        or any(not isinstance(v, str) or not v for v in decoded.values())
    ):
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid")
    if expected_scope is not None:
        for key, expected in expected_scope.items():
            if decoded.get(key) != expected:
                raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid")
    return dict(decoded)


def encode_history_cursor(
    clinic_id: UUID,
    patient_id: UUID,
    *,
    recorded_at: datetime,
    entry_id: UUID,
) -> str:
    """Encode a clinical-history cursor bound to its clinic, patient and ordering.

    Args:
        clinic_id: Tenant clinic scope for the history listing.
        patient_id: Target patient scope for the history listing.
        recorded_at: Timestamp tie value from the last returned history entry.
        entry_id: UUID tie-breaker from the last returned history entry.

    Returns:
        Query-bound opaque cursor token.
    """
    return encode_scoped_cursor(
        {
            "q": HISTORY_CURSOR_QUERY,
            "clinic_id": str(clinic_id),
            "patient_id": str(patient_id),
            "recorded_at": recorded_at.astimezone(UTC).isoformat(),
            "id": str(entry_id),
        }
    )


def decode_history_cursor(
    cursor: str,
    *,
    clinic_id: UUID,
    patient_id: UUID,
) -> tuple[datetime, UUID]:
    """Decode and verify a history cursor matches *clinic_id*, *patient_id* and listing.

    Args:
        cursor: Client-supplied pagination token.
        clinic_id: Expected clinic scope of the current query.
        patient_id: Expected patient scope of the current query.

    Returns:
        Tuple of ``(recorded_at_utc, entry_id)`` keyset bounds.

    Raises:
        ValidationError: If malformed or issued for another patient, clinic or listing.
    """
    scope = {
        "q": HISTORY_CURSOR_QUERY,
        "clinic_id": str(clinic_id),
        "patient_id": str(patient_id),
    }
    decoded = decode_scoped_cursor(
        cursor,
        required_keys=frozenset({"q", "clinic_id", "patient_id", "recorded_at", "id"}),
        expected_scope=scope,
    )
    try:
        recorded_at = datetime.fromisoformat(decoded["recorded_at"])
        entry_id = UUID(decoded["id"])
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid") from exc
    if recorded_at.tzinfo is None:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid")
    return recorded_at.astimezone(UTC), entry_id


def encode_services_cursor(clinic_id: UUID, *, code: str, service_id: UUID) -> str:
    """Encode an active-services cursor bound to its clinic and catalog ordering.

    Args:
        clinic_id: Tenant clinic scope for the service catalog listing.
        code: Service code from the last returned catalog item.
        service_id: UUID tie-breaker from the last returned catalog item.

    Returns:
        Query-bound opaque cursor token.
    """
    return encode_scoped_cursor(
        {
            "q": SERVICES_CURSOR_QUERY,
            "clinic_id": str(clinic_id),
            "code": code,
            "id": str(service_id),
        }
    )


def decode_services_cursor(cursor: str, *, clinic_id: UUID) -> tuple[str, UUID]:
    """Decode and verify an active-services cursor matches *clinic_id* and listing.

    Args:
        cursor: Client-supplied pagination token.
        clinic_id: Expected clinic scope of the current catalog query.

    Returns:
        Tuple of ``(code, service_id)`` keyset bounds.

    Raises:
        ValidationError: If malformed or issued for another clinic or listing.
    """
    scope = {"q": SERVICES_CURSOR_QUERY, "clinic_id": str(clinic_id)}
    decoded = decode_scoped_cursor(
        cursor,
        required_keys=frozenset({"q", "clinic_id", "code", "id"}),
        expected_scope=scope,
    )
    try:
        service_id = UUID(decoded["id"])
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.cursor.invalid") from exc
    return decoded["code"], service_id
