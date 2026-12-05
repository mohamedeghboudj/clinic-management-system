"""Unit tests verifying PostgreSQL clinical, catalog, mapper and SQL adapters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus, PrescriptionStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import Prescription, PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    InvalidTransitionError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence.clinical_catalog import (
    bind_clinical_adapters,
    build_postgres_clinical_workflow,
    postgres_patient_assigned_staff,
)
from clinic_management.infrastructure.persistence.clinical_repo import PostgresClinicalRepository
from clinic_management.infrastructure.persistence.sql import SqlCursor

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000301")
OTHER_CLINIC = UUID("00000000-0000-0000-0000-000000000399")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000302")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000303")
STAFF_ID = UUID("00000000-0000-0000-0000-000000000304")
APPT_ID = UUID("00000000-0000-0000-0000-000000000305")
CONS_ID = UUID("00000000-0000-0000-0000-000000000306")
ENTRY_ID = UUID("00000000-0000-0000-0000-000000000307")
AMEND_ID = UUID("00000000-0000-0000-0000-000000000308")
RX_ID = UUID("00000000-0000-0000-0000-000000000309")
SVC_ID = UUID("00000000-0000-0000-0000-000000000310")
T0 = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


class _DbError(Exception):
    """Synthetic driver exception carrying a PostgreSQL SQLSTATE code."""

    def __init__(self, state: str) -> None:
        """Initialize synthetic DB error."""
        super().__init__(state)
        self.sqlstate = state


class _FakeCursor(SqlCursor):
    """Cursor returning queued rows for parameterized SQL tests."""

    def __init__(
        self,
        *,
        one: Mapping[str, Any] | None = None,
        many: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """Store query result fixtures."""
        self._one = one
        self._many = list(many)
        self._rowcount = len(self._many) if self._many else (1 if one is not None else 0)

    @property
    def rowcount(self) -> int:
        """Return simulated row count."""
        return self._rowcount

    def fetchone(self) -> Mapping[str, Any] | None:
        """Return queued single row."""
        return self._one

    def fetchall(self) -> Sequence[Mapping[str, Any]]:
        """Return queued result rows."""
        return self._many


class _ScriptedSession:
    """Fake ``SqlSession`` executing scripted responses or raising SQLSTATE errors."""

    def __init__(self, responses: list[_FakeCursor | Exception]) -> None:
        """Queue ordered SQL execution responses."""
        self.responses = list(responses)
        self.queries: list[tuple[str, Sequence[Any]]] = []

    def execute(self, query: str, params: Sequence[Any] = ()) -> SqlCursor:
        """Record SQL query and return or raise next scripted result."""
        self.queries.append((query, params))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _consultation_row(status: str = "DRAFT", version: int = 0) -> dict[str, Any]:
    """Create a realistic joined consultation/appointment row dictionary."""
    return {
        "clinic_id": CLINIC_ID,
        "id": CONS_ID,
        "patient_id": PATIENT_ID,
        "appointment_id": APPT_ID,
        "doctor_id": DOCTOR_ID,
        "note": "Synthetic clinical SQL note",
        "created_at": T0,
        "updated_at": T0,
        "status": status,
        "finalized_at": T0 if status == "FINAL" else None,
        "version": version,
    }


def _service_row(*, active: bool = True, version: int = 0) -> dict[str, Any]:
    """Create a realistic service row dictionary."""
    return {
        "clinic_id": CLINIC_ID,
        "id": SVC_ID,
        "code": "CONS-SQL",
        "description": "SQL Consultation Service",
        "price": Decimal("1000.00"),
        "currency": "DZD",
        "duration_minutes": 30,
        "active": active,
        "version": version,
    }


def test_postgres_clinical_repository_consultation_entry_and_amendment_queries() -> None:
    """Verify parameterized SQL statements, row locking, staleness and XOR entries."""
    session = _ScriptedSession(
        [
            _FakeCursor(one=_consultation_row()),
            _FakeCursor(one={"patient_id": PATIENT_ID, "doctor_id": DOCTOR_ID}),
            _FakeCursor(),
            _FakeCursor(one=None),
            _FakeCursor(one={"found": 1}),
            _FakeCursor(one={"version": 1}),
        ]
    )
    repo = PostgresClinicalRepository(session, CLINIC_ID)
    locked = repo.get_consultation_for_update(CLINIC_ID, CONS_ID)
    assert locked is not None and locked.patient_id == PATIENT_ID
    assert "FOR UPDATE OF c" in session.queries[0][0]
    assert repo.get_consultation(OTHER_CLINIC, CONS_ID) is None

    draft = Consultation(
        id=CONS_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        appointment_id=APPT_ID,
        doctor_id=DOCTOR_ID,
        note="Draft",
        created_at=T0,
        updated_at=T0,
    )
    repo.add_consultation(draft)
    with pytest.raises(ConcurrencyError):
        repo.save_consultation(draft, expected_version=0)
    repo.save_consultation(draft, expected_version=0)

    entry = ClinicalEntry(
        id=ENTRY_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=None,
        author_id=DOCTOR_ID,
        kind="vitals",
        content="Standalone entry",
        recorded_at=T0,
    )
    amendment = ClinicalAmendment(
        id=AMEND_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        entry_id=ENTRY_ID,
        author_id=DOCTOR_ID,
        reason="Typo fix",
        replacement_content="Corrected standalone",
        recorded_at=T0 + timedelta(minutes=5),
    )
    entry_row = {
        "clinic_id": CLINIC_ID,
        "id": ENTRY_ID,
        "consultation_id": None,
        "patient_id": PATIENT_ID,
        "author_id": DOCTOR_ID,
        "kind": "vitals",
        "content": "Standalone entry",
        "recorded_at": T0,
    }
    amend_row = {
        "clinic_id": CLINIC_ID,
        "id": AMEND_ID,
        "entry_id": ENTRY_ID,
        "author_id": DOCTOR_ID,
        "reason": "Typo fix",
        "replacement_content": "Corrected standalone",
        "recorded_at": T0 + timedelta(minutes=5),
        "patient_id": PATIENT_ID,
    }
    hist_row1 = {
        "id": ENTRY_ID,
        "patient_id": PATIENT_ID,
        "kind": "vitals",
        "author_id": DOCTOR_ID,
        "recorded_at": T0,
        "amended": True,
    }
    hist_row2 = dict(hist_row1, id=UUID(int=901))
    session2 = _ScriptedSession(
        [
            _FakeCursor(),
            _FakeCursor(one=entry_row),
            _FakeCursor(),
            _FakeCursor(many=[amend_row]),
            _FakeCursor(one=amend_row),
            _FakeCursor(many=[hist_row1, hist_row2]),
        ]
    )
    repo2 = PostgresClinicalRepository(session2, CLINIC_ID)
    repo2.append_entry(entry)
    repo2.append_amendment(amendment)
    assert repo2.list_amendments(CLINIC_ID, ENTRY_ID) == (amendment,)
    assert repo2.get_amendment(CLINIC_ID, AMEND_ID) == amendment
    page = repo2.list_history(CLINIC_ID, PATIENT_ID, PageRequest(limit=1))
    assert len(page.items) == 1 and page.items[0].amended and page.next_cursor is not None
    assert "content" not in session2.queries[-1][0].split("FROM")[0]


def test_postgres_prescription_catalog_and_billable_visit_source() -> None:
    """Verify ordered prescription items, catalog CRUD, billing snapshot and staff lookup."""
    med1 = Medication(name="Item One")
    med2 = Medication(name="Item Two")
    item1 = PrescriptionItem(medication=med1, dose="1", route="oral", frequency="od", duration="3d")
    item2 = PrescriptionItem(medication=med2, dose="2", route="oral", frequency="bd", duration="5d")
    rx = Prescription(
        id=RX_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        doctor_id=DOCTOR_ID,
        consultation_id=None,
    )
    rx.add_item(item1)
    rx.add_item(item2)
    rx.issue(at=T0)
    rx_row = {
        "clinic_id": CLINIC_ID,
        "id": RX_ID,
        "consultation_id": None,
        "patient_id": PATIENT_ID,
        "doctor_id": DOCTOR_ID,
        "status": "ISSUED",
        "issued_at": T0,
        "cancel_reason": None,
        "cancelled_at": None,
        "version": 0,
    }
    item_rows = [
        {
            "position": pos,
            "medication_name": name,
            "strength": None,
            "form": None,
            "dose": dose,
            "route": "oral",
            "frequency": freq,
            "duration": dur,
            "instructions": None,
        }
        for pos, name, dose, freq, dur in (
            (0, "Item One", "1", "od", "3d"),
            (1, "Item Two", "2", "bd", "5d"),
        )
    ]
    session = _ScriptedSession(
        [
            _FakeCursor(),
            _FakeCursor(),
            _FakeCursor(),
            _FakeCursor(one=rx_row),
            _FakeCursor(many=item_rows),
            _FakeCursor(one=rx_row),
            _FakeCursor(many=item_rows),
            _FakeCursor(one={"version": 1}),
            _FakeCursor(one=_service_row(active=True)),
            _FakeCursor(many=[_service_row(active=True), _service_row(active=True)]),
            _FakeCursor(one={"patient_id": PATIENT_ID, "status": "FINAL"}),
            _FakeCursor(one=_service_row(active=True)),
            _FakeCursor(one={"patient_id": PATIENT_ID, "status": "DRAFT"}),
            _FakeCursor(many=[{"staff_id": STAFF_ID}]),
        ]
    )
    clin, cat, src = bind_clinical_adapters(session, CLINIC_ID)
    clin.add_prescription(rx)
    loaded = clin.get_prescription(CLINIC_ID, RX_ID)
    assert loaded is not None and loaded.status is PrescriptionStatus.ISSUED
    assert tuple(i.medication.name for i in loaded.items()) == ("Item One", "Item Two")
    rx.cancel("Mistake", at=T0)
    clin.save_prescription(rx, expected_version=0)

    assert cat.get(CLINIC_ID, SVC_ID) is not None
    svc_page = cat.list_active(CLINIC_ID, PageRequest(limit=1))
    assert len(svc_page.items) == 1 and svc_page.next_cursor is not None
    snap = src.snapshot(CLINIC_ID, PATIENT_ID, CONS_ID, SVC_ID)
    assert snap.unit_price == Money(amount=Decimal("1000.00"), currency="DZD")
    with pytest.raises(InvalidTransitionError):
        src.snapshot(CLINIC_ID, PATIENT_ID, CONS_ID, SVC_ID)

    from clinic_management.application.ports.visit_transaction import VisitTransaction
    from clinic_management.infrastructure.persistence.sql import SqlSession

    class _TxWithConn:
        """Minimal carrier exposing SQL connection for staff resolution."""

        def __init__(self, conn: SqlSession) -> None:
            """Store scripted SQL session."""
            self.connection = conn

    assert postgres_patient_assigned_staff(
        cast("VisitTransaction", _TxWithConn(session)), CLINIC_ID, PATIENT_ID
    ) == frozenset({STAFF_ID})
    assert (
        postgres_patient_assigned_staff(cast("VisitTransaction", object()), CLINIC_ID, PATIENT_ID)
        == frozenset()
    )
    with pytest.raises(PermissionDeniedError):
        clin.save_consultation(
            Consultation(
                id=CONS_ID,
                clinic_id=OTHER_CLINIC,
                patient_id=PATIENT_ID,
                appointment_id=APPT_ID,
                doctor_id=DOCTOR_ID,
                note="Cross clinic",
                created_at=T0,
                updated_at=T0,
                status=ConsultationStatus.DRAFT,
            ),
            expected_version=0,
        )


def test_postgres_first_visit_history_wiring_and_isolation() -> None:
    """Exercise build_postgres_clinical_workflow + PostgresTransactions for first-visit history."""
    from unittest.mock import Mock
    from uuid import uuid4

    from clinic_management.domain.access.enums import Role
    from clinic_management.domain.access.policy import AccessPolicy
    from clinic_management.domain.access.principal import Principal
    from clinic_management.infrastructure.persistence.postgres import Database, Session
    from clinic_management.infrastructure.persistence.sql import SqlSession
    from clinic_management.infrastructure.persistence.transaction import (
        PostgresTransactions,
        Repositories,
    )
    from tests.support.clock import FrozenClock
    from tests.support.ids import SequenceIdGenerator

    class _TxScriptSession(_ScriptedSession):
        """Scripted session supporting ``Database.session`` setup and ``close``."""

        def execute(self, query: str, params: Sequence[Any] = ()) -> SqlCursor:
            """Handle transaction setup queries before returning scripted cursor."""
            if query.startswith(("SET LOCAL ", "SELECT set_config(")):
                self.queries.append((query, params))
                return _FakeCursor()
            return super().execute(query, params)

        def close(self) -> None:
            """No-op connection close hook for Database.session."""

    queue = [
        _TxScriptSession([_FakeCursor(many=[{"staff_id": STAFF_ID}]), _FakeCursor(many=[])]),
        _TxScriptSession([_FakeCursor(many=[{"staff_id": STAFF_ID}])]),
        _TxScriptSession([_FakeCursor(many=[])]),
        _TxScriptSession([_FakeCursor(many=[{"staff_id": STAFF_ID}])]),
    ]
    recorded = list(queue)

    def _bind(conn: Session, cid: UUID) -> Repositories:
        """Bind real PostgreSQL clinical adapters onto M1's active transaction connection."""
        clin, cat, src = bind_clinical_adapters(cast("SqlSession", conn), cid)
        m = Mock()
        return Repositories(
            persons=m,
            patients=m,
            staff=m,
            clinics=m,
            rooms=m,
            appointments=m,
            clinical=clin,
            catalog=cat,
            invoices=m,
            payments=m,
            numbers=m,
            billing_source=src,
        )

    def _doc(clinic_id: UUID, staff_id: UUID) -> Principal:
        """Create synthetic doctor principal."""
        return Principal(
            account_id=uuid4(),
            clinic_id=clinic_id,
            membership_id=uuid4(),
            staff_id=staff_id,
            patient_id=None,
            roles=frozenset({Role.DOCTOR}),
            auth_version=1,
        )

    txs = PostgresTransactions(Database(lambda: cast("Session", queue.pop(0))), _bind)
    wf = build_postgres_clinical_workflow(
        txs, clock=FrozenClock(current=T0), ids=SequenceIdGenerator([uuid4()])
    )
    doc_a = _doc(CLINIC_ID, STAFF_ID)
    page = wf.history(doc_a, patient_id=PATIENT_ID, page=PageRequest())
    assert page.items == () and page.next_cursor is None
    assert recorded[0].queries[-2][1] == (CLINIC_ID, PATIENT_ID, PATIENT_ID)
    assert recorded[0].queries[-1][1] == (CLINIC_ID, PATIENT_ID, 26)
    for denied in (_doc(CLINIC_ID, uuid4()), _doc(OTHER_CLINIC, STAFF_ID)):
        with pytest.raises(PermissionDeniedError):
            wf.history(denied, patient_id=PATIENT_ID, page=PageRequest())
    assert not any("ORDER BY" in q[0] for sess in recorded[1:3] for q in sess.queries)
    no_grant = build_postgres_clinical_workflow(
        txs,
        clock=FrozenClock(current=T0),
        ids=SequenceIdGenerator([uuid4()]),
        policy=AccessPolicy(grants=()),
    )
    with pytest.raises(PermissionDeniedError):
        no_grant.history(doc_a, patient_id=PATIENT_ID, page=PageRequest())
