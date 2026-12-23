"""Independent billing-source contract tests for M4's clinical projection."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.shared.errors import InvalidTransitionError, NotFoundError
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence.clinical_catalog import (
    PostgresBillableVisitSource,
)
from clinic_management.infrastructure.persistence.sql import SqlCursor
from tests.independent.m4.clinical_fixtures import (
    ACTIVE_SERVICE_ID,
    DRAFT_CONSULTATION_ID,
    FINAL_CONSULTATION_ID,
    INACTIVE_SERVICE_ID,
    OTHER_PATIENT_ID,
    active_consultation_service,
    billable_visit_fixture,
    draft_consultation,
    finalized_consultation,
    inactive_service,
)
from tests.independent.m4.clinical_fixtures import (
    CLINIC_ID as BILLING_CLINIC_ID,
)
from tests.independent.m4.clinical_fixtures import (
    PATIENT_ID as BILLING_PATIENT_ID,
)

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000401")
OTHER_CLINIC_ID = UUID("00000000-0000-0000-0000-000000000499")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000402")
SERVICE_ID = UUID("00000000-0000-0000-0000-000000000409")
CONSULTATION_ID = UUID("00000000-0000-0000-0000-000000000410")


def test_published_billing_projection_is_exact_and_narrative_free() -> None:
    """Verify the published 1,000 DZD source fixture and billing eligibility guards."""
    _, catalog, source = billable_visit_fixture()
    snapshot = source.snapshot(
        BILLING_CLINIC_ID,
        BILLING_PATIENT_ID,
        FINAL_CONSULTATION_ID,
        ACTIVE_SERVICE_ID,
    )
    assert snapshot.service_id == ACTIVE_SERVICE_ID
    assert snapshot.description == "Synthetic General Consultation"
    assert snapshot.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
    service = catalog.get(BILLING_CLINIC_ID, ACTIVE_SERVICE_ID)
    assert service is not None
    service.change_price(Money(amount=Decimal("1250.00"), currency="DZD"))
    catalog.save(service, expected_version=0)
    assert snapshot.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
    assert source.snapshot(
        BILLING_CLINIC_ID,
        BILLING_PATIENT_ID,
        FINAL_CONSULTATION_ID,
        ACTIVE_SERVICE_ID,
    ).unit_price == Money(amount=Decimal("1250.00"), currency="DZD")
    assert {field.name for field in snapshot.__dataclass_fields__.values()} == {
        "service_id",
        "description",
        "unit_price",
    }
    with pytest.raises(InvalidTransitionError):
        source.snapshot(
            BILLING_CLINIC_ID,
            BILLING_PATIENT_ID,
            DRAFT_CONSULTATION_ID,
            ACTIVE_SERVICE_ID,
        )
    with pytest.raises(NotFoundError):
        source.snapshot(
            BILLING_CLINIC_ID,
            OTHER_PATIENT_ID,
            FINAL_CONSULTATION_ID,
            ACTIVE_SERVICE_ID,
        )
    with pytest.raises(NotFoundError):
        source.snapshot(uuid4(), BILLING_PATIENT_ID, FINAL_CONSULTATION_ID, ACTIVE_SERVICE_ID)
    with pytest.raises(NotFoundError):
        source.snapshot(
            BILLING_CLINIC_ID,
            BILLING_PATIENT_ID,
            FINAL_CONSULTATION_ID,
            INACTIVE_SERVICE_ID,
        )
    assert "confidential" not in repr(snapshot).lower()
    assert "prescription" not in repr(snapshot).lower()


def test_postgres_billing_source_uses_clinic_scoped_decimal_projection() -> None:
    """Verify the PostgreSQL source boundary with a deterministic SQL fake."""

    class _Cursor:
        """Return one queued row for a synthetic SQL statement."""

        def __init__(self, row: dict[str, Any] | None) -> None:
            """Store a single row."""
            self.row = row

        @property
        def rowcount(self) -> int:
            """Return the number of scripted rows."""
            return int(self.row is not None)

        def fetchone(self) -> Mapping[str, Any] | None:
            """Return the queued row."""
            return self.row

        def fetchall(self) -> Sequence[Mapping[str, Any]]:
            """Return no additional rows."""
            return []

    class _Session:
        """Provide scripted visit and service rows without a database connection."""

        def __init__(self, responses: Sequence[_Cursor]) -> None:
            """Initialize the deterministic response sequence and query log."""
            self.responses = list(responses)
            self.queries: list[tuple[str, tuple[Any, ...]]] = []

        def execute(self, query: str, params: Sequence[Any] = ()) -> SqlCursor:
            """Return the next scripted row and capture its SQL bindings."""
            self.queries.append((query, tuple(params)))
            return self.responses.pop(0)

    session = _Session(
        (
            _Cursor({"patient_id": PATIENT_ID, "status": "FINAL"}),
            _Cursor(
                {
                    "id": SERVICE_ID,
                    "description": "Exact synthetic service",
                    "price": Decimal("1000.00"),
                    "currency": "DZD",
                    "active": True,
                }
            ),
        )
    )
    source = PostgresBillableVisitSource(session, CLINIC_ID)
    snapshot = source.snapshot(CLINIC_ID, PATIENT_ID, CONSULTATION_ID, SERVICE_ID)
    assert snapshot.service_id == SERVICE_ID
    assert snapshot.description == "Exact synthetic service"
    assert snapshot.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
    assert session.responses == []
    assert len(session.queries) == 2

    visit_sql, visit_params = session.queries[0]
    normalized_visit_sql = " ".join(visit_sql.split()).upper()
    assert "WHERE C.CLINIC_ID = %S AND C.ID = %S" in normalized_visit_sql
    assert visit_params == (CLINIC_ID, CONSULTATION_ID)

    service_sql, service_params = session.queries[1]
    normalized_service_sql = " ".join(service_sql.split()).upper()
    assert "FROM CLINIC_APP.SERVICE WHERE CLINIC_ID = %S AND ID = %S" in (normalized_service_sql)
    assert service_params == (CLINIC_ID, SERVICE_ID)

    mismatch_session = _Session((_Cursor({"patient_id": PATIENT_ID, "status": "FINAL"}),))
    mismatch_source = PostgresBillableVisitSource(mismatch_session, CLINIC_ID)
    with pytest.raises(NotFoundError):
        mismatch_source.snapshot(CLINIC_ID, OTHER_PATIENT_ID, CONSULTATION_ID, SERVICE_ID)
    assert mismatch_session.queries[0][1] == (CLINIC_ID, CONSULTATION_ID)
    assert mismatch_session.responses == []

    foreign_session = _Session(())
    foreign_source = PostgresBillableVisitSource(foreign_session, CLINIC_ID)
    with pytest.raises(NotFoundError):
        foreign_source.snapshot(OTHER_CLINIC_ID, PATIENT_ID, CONSULTATION_ID, SERVICE_ID)
    assert foreign_session.queries == []


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (lambda: finalized_consultation(), ConsultationStatus.FINAL),
        (lambda: draft_consultation(), ConsultationStatus.DRAFT),
        (lambda: inactive_service(), False),
        (lambda: active_consultation_service(), True),
    ],
)
def test_published_fixture_states_are_deterministic(
    factory: Callable[[], object], expected: object
) -> None:
    """Verify the published fixture objects have deterministic documented state."""
    value = factory()
    if isinstance(value, Consultation):
        assert value.status is expected
    else:
        assert hasattr(value, "active")
        assert value.active is expected
