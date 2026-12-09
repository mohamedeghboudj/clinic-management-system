"""D2 edge coverage for DB-API errors and row conversion helpers."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from clinic_management.domain.billing.enums import InvoiceStatus
from clinic_management.domain.shared.errors import ConflictError, PersistenceError
from clinic_management.infrastructure.persistence.billing._db import (
    execute,
    execute_returning,
    fetch_all,
    fetch_one,
    row_value,
)
from clinic_management.infrastructure.persistence.billing._mapping import (
    _datetime,
    _decimal,
    _enum,
    _nonnegative_int,
    _optional_date,
    _optional_datetime,
    _optional_text,
    _optional_uuid,
    _text,
    _uuid,
)
from tests.unit.infrastructure.test_billing_persistence_mapping import (
    DuplicateDriverError,
    FakeConnection,
    FakeCursor,
    FakeDriverError,
)


def test_db_helpers_execute_reads_and_writes() -> None:
    """DB helpers return configured rows and close transaction cursors."""
    connection = FakeConnection(
        [
            FakeCursor([("one",)]),
            FakeCursor([("all",)]),
            FakeCursor([], rowcount=3),
            FakeCursor([("returned",)]),
        ]
    )

    assert fetch_one(connection, "SELECT 1") == ("one",)
    assert fetch_all(connection, "SELECT 2") == [("all",)]
    assert execute(connection, "UPDATE x") == 3
    assert execute_returning(connection, "UPDATE x RETURNING id") == ("returned",)


def test_db_helpers_translate_duplicate_and_driver_errors() -> None:
    """Driver failures become safe conflict or persistence errors."""
    duplicate = FakeConnection([FakeCursor(error=DuplicateDriverError())])
    unavailable = FakeConnection([FakeCursor(error=FakeDriverError())])

    with pytest.raises(ConflictError):
        execute(duplicate, "INSERT")
    with pytest.raises(PersistenceError):
        execute(unavailable, "SELECT")


def test_row_value_supports_mapping_and_positional_rows() -> None:
    """Row access accepts the two supported DB-API result shapes."""
    assert row_value({"id": 3}, key="id", index=0) == 3
    assert row_value((4,), key="id", index=0) == 4
    with pytest.raises(PersistenceError):
        row_value({}, key="id", index=0)
    with pytest.raises(PersistenceError):
        row_value(4, key="id", index=0)


def test_mapping_scalar_helpers_cover_valid_and_invalid_values() -> None:
    """Scalar converters preserve exact values and reject malformed storage."""
    identifier = UUID(int=1)
    assert _uuid(identifier) == identifier
    assert _uuid(str(identifier)) == identifier
    assert _optional_uuid(None) is None
    assert _text("value") == "value"
    assert _optional_text(None) is None
    assert _decimal(3) == Decimal("3")
    assert _decimal("3.25") == Decimal("3.25")
    instant = datetime(2026, 11, 1)
    assert _datetime(instant) == instant
    assert _optional_datetime(None) is None
    assert _optional_date(date(2026, 11, 1)) == date(2026, 11, 1)
    assert _optional_date(None) is None
    assert _nonnegative_int(0) == 0
    assert _enum("ISSUED", InvoiceStatus) is InvoiceStatus.ISSUED
    invalid_values = (
        (lambda: _uuid("invalid")),
        (lambda: _text(1)),
        (lambda: _decimal(1.5)),
        (lambda: _datetime(date(2026, 11, 1))),
        (lambda: _optional_date(instant)),
        (lambda: _nonnegative_int(-1)),
        (lambda: _enum("invalid", InvoiceStatus)),
    )
    for convert in invalid_values:
        with pytest.raises(PersistenceError):
            convert()
