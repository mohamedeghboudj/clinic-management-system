"""Unit tests verifying PostgreSQL SQLSTATE mapping, cursor codec and row mappers."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from clinic_management.domain.shared.errors import (
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from clinic_management.infrastructure.persistence._clinical_mappers import (
    hydrate_consultation,
    hydrate_entry,
    hydrate_prescription,
)
from clinic_management.infrastructure.persistence.sql import (
    as_utc,
    as_uuid,
    decode_cursor,
    encode_cursor,
    raise_mapped_db_error,
)

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000301")
OTHER_CLINIC = UUID("00000000-0000-0000-0000-000000000399")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000302")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000303")
APPT_ID = UUID("00000000-0000-0000-0000-000000000305")
CONS_ID = UUID("00000000-0000-0000-0000-000000000306")
ENTRY_ID = UUID("00000000-0000-0000-0000-000000000307")
T0 = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


class _DbError(Exception):
    """Synthetic driver exception carrying a PostgreSQL SQLSTATE code."""

    def __init__(self, state: str) -> None:
        """Initialize synthetic DB error."""
        super().__init__(state)
        self.sqlstate = state


def test_sql_helpers_cursors_and_mappers() -> None:
    """Verify SQLSTATE translation, timestamp/UUID validation and cursor round-trip."""
    with pytest.raises(ConflictError):
        raise_mapped_db_error(_DbError("23505"))
    for sqlstate, exc_cls in (
        ("23503", NotFoundError),
        ("23514", ValidationError),
        ("08006", DependencyUnavailableError),
    ):
        with pytest.raises(exc_cls):
            raise_mapped_db_error(_DbError(sqlstate))
    with pytest.raises(PersistenceError):
        raise_mapped_db_error(RuntimeError("raw secret phrase"))

    token = encode_cursor({"recorded_at": T0.isoformat(), "id": str(ENTRY_ID)})
    assert decode_cursor(token, required_keys=frozenset({"recorded_at", "id"}))["id"] == str(
        ENTRY_ID
    )
    with pytest.raises(ValidationError):
        decode_cursor("%%%", required_keys=frozenset({"id"}))
    with pytest.raises(PersistenceError):
        as_uuid("not-a-uuid")
    with pytest.raises(PersistenceError):
        as_utc(datetime(2026, 12, 1))
    assert as_utc(T0.isoformat()) == T0

    cons_row = {
        "clinic_id": CLINIC_ID,
        "id": CONS_ID,
        "patient_id": PATIENT_ID,
        "appointment_id": APPT_ID,
        "doctor_id": DOCTOR_ID,
        "note": "Synthetic clinical SQL note",
        "created_at": T0,
        "updated_at": T0,
        "status": "DRAFT",
        "finalized_at": None,
        "version": 0,
    }
    with pytest.raises(PersistenceError):
        hydrate_consultation(cons_row, clinic_id=OTHER_CLINIC)
    with pytest.raises(PersistenceError):
        hydrate_entry(
            {
                "clinic_id": CLINIC_ID,
                "id": ENTRY_ID,
                "consultation_id": None,
                "patient_id": PATIENT_ID,
                "author_id": DOCTOR_ID,
                "kind": 123,
                "content": "Text",
                "recorded_at": T0,
            },
            clinic_id=CLINIC_ID,
        )
    with pytest.raises(PersistenceError):
        hydrate_prescription({"clinic_id": OTHER_CLINIC}, (), clinic_id=CLINIC_ID)
