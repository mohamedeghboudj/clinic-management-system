"""Unit tests for PatientService workflow, idempotency, rollback, and field masking."""

from __future__ import annotations

from datetime import date
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.people import PatientService
from clinic_management.application.ports.audit import AuditRecord
from clinic_management.application.ports.visit_transaction import VisitTransaction
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ConflictError, PermissionDeniedError
from clinic_management.domain.shared.events import DomainEvent
from tests.support.clock import FrozenClock
from tests.support.ids import SequenceIdGenerator
from tests.support.m2_fixtures import (
    CLINIC_A_ID,
    FIXED_NOW,
    make_billing_principal,
    make_doctor_principal,
    make_secretary_principal,
    synthetic_policy,
)


class _FakeReceipts:
    """In-memory receipt repository supporting lock_and_find and conflict checks."""

    def __init__(self) -> None:
        """Initialize empty receipt storage."""
        self.rows: dict[tuple[UUID, UUID, UUID], tuple[str, bytes, CommandReceipt]] = {}

    def lock_and_find(
        self, ctx: CommandContext, *, operation: str, digest: bytes
    ) -> CommandReceipt | None:
        """Return matching receipt or raise ConflictError on mismatched replay."""
        key = (ctx.principal.clinic_id, ctx.principal.account_id, ctx.key)
        entry = self.rows.get(key)
        if entry is None:
            return None
        prev_op, prev_digest, receipt = entry
        if prev_op != operation or prev_digest != digest:
            raise ConflictError(code="COMMAND_CONFLICT", message_key="command.key.conflict")
        return receipt

    def save(self, ctx: CommandContext, receipt: CommandReceipt, *, digest: bytes) -> None:
        """Stage a receipt for commit."""
        key = (ctx.principal.clinic_id, ctx.principal.account_id, ctx.key)
        self.rows[key] = (receipt.operation, digest, receipt)


class _FakePeopleRepo:
    """In-memory Person/Patient/Staff fake for workflow tests."""

    def __init__(self) -> None:
        """Initialize empty entity maps."""
        self.persons_map: dict[UUID, Person] = {}
        self.patients_map: dict[UUID, Patient] = {}
        self.fail_on_patient_add = False

    def get(self, clinic_id: UUID, entity_id: UUID) -> Person | Patient | None:
        """Not needed by workflow unit tests."""
        return None

    def add(self, entity: Person | Patient) -> None:
        """Store Person or Patient, optionally injecting a failure."""
        if isinstance(entity, Person):
            self.persons_map[entity.id] = entity
            return
        if self.fail_on_patient_add:
            raise ConflictError(code="CONFLICT", message_key="patient.duplicate")
        self.patients_map[entity.id] = entity

    def search(self, clinic_id: UUID, query: str, page: PageRequest) -> Page[PatientSummary]:
        """Return matching PatientSummary items."""
        items = tuple(
            PatientSummary(
                patient_id=p.id,
                patient_number=p.patient_number,
                display_name=self.persons_map[p.person_id].full_name(),
                phone=self.persons_map[p.person_id].contact.phone,
                version=p.version,
            )
            for p in self.patients_map.values()
            if p.clinic_id == clinic_id
        )
        return Page(items=items[: page.limit], next_cursor=None)


class _FakeTx:
    """Single-use fake VisitTransaction with commit/rollback tracking."""

    def __init__(self, store: _FakeStore) -> None:
        """Bind to the shared fake store."""
        self.store = store
        self.persons = _FakePeopleRepo()
        self.patients = self.persons
        self.receipts = _FakeReceipts()
        self.persons.persons_map = dict(store.persons)
        self.persons.patients_map = dict(store.patients)
        self.persons.fail_on_patient_add = store.fail_on_patient_add
        self.receipts.rows = dict(store.receipts)
        self.audits: list[AuditRecord] = []
        self.events: list[DomainEvent] = []
        self.committed = False

    def __enter__(self) -> _FakeTx:
        """Enter transaction."""
        return self

    def __exit__(self, *args: object) -> None:
        """Discard uncommitted work."""
        if not self.committed:
            self.rollback()

    def stage_audit(self, entry: AuditRecord) -> None:
        """Stage audit record."""
        self.audits.append(entry)

    def stage_event(self, event: DomainEvent) -> None:
        """Stage outbox event."""
        self.events.append(event)

    def commit(self) -> None:
        """Persist staged state into the fake store."""
        self.store.persons = dict(self.persons.persons_map)
        self.store.patients = dict(self.persons.patients_map)
        self.store.receipts = dict(self.receipts.rows)
        self.store.audits.extend(self.audits)
        self.store.events.extend(self.events)
        self.committed = True

    def rollback(self) -> None:
        """Discard staged state."""
        self.audits.clear()
        self.events.clear()


class _FakeStore:
    """Shared state across fake transactions."""

    def __init__(self) -> None:
        """Initialize empty store."""
        self.persons: dict[UUID, Person] = {}
        self.patients: dict[UUID, Patient] = {}
        self.receipts: dict[tuple[UUID, UUID, UUID], tuple[str, bytes, CommandReceipt]] = {}
        self.audits: list[AuditRecord] = []
        self.events: list[DomainEvent] = []
        self.fail_on_patient_add = False

    def __call__(self, *, clinic_id: UUID) -> VisitTransaction:
        """Open a fresh fake transaction."""
        return _FakeTx(self)  # type: ignore[return-value]


def _service(store: _FakeStore) -> PatientService:
    """Create a PatientService wired to synthetic fakes."""
    return PatientService(
        transactions=store,
        ids=SequenceIdGenerator([uuid4() for _ in range(30)]),
        clock=FrozenClock(current=FIXED_NOW),
        policy_for=lambda _tx, _clinic: synthetic_policy(),
    )


def test_register_idempotent_replay_and_rollback() -> None:
    """Register atomically, return identical receipt on replay, and roll back on failure."""
    store = _FakeStore()
    service = _service(store)
    secretary = make_secretary_principal()
    ctx = CommandContext(principal=secretary, key=uuid4(), correlation_id=uuid4())

    receipt1 = service.register(
        ctx,
        given_name="Yasmine",
        family_name="Haddad",
        contact=ContactInfo(phone="+213555010101"),
        birth_date=date(1992, 7, 15),
    )
    assert receipt1.operation == "PatientWorkflow.register"
    assert len(store.persons) == 1
    assert len(store.patients) == 1
    assert len(store.audits) == 1
    assert len(store.events) == 1

    receipt2 = service.register(
        ctx,
        given_name="Yasmine",
        family_name="Haddad",
        contact=ContactInfo(phone="+213555010101"),
        birth_date=date(1992, 7, 15),
    )
    assert receipt2 == receipt1
    assert len(store.patients) == 1

    with pytest.raises(ConflictError):
        service.register(
            ctx,
            given_name="Different",
            family_name="Person",
            contact=ContactInfo(phone="+213555010101"),
            birth_date=None,
        )

    store.fail_on_patient_add = True
    ctx2 = CommandContext(principal=secretary, key=uuid4(), correlation_id=uuid4())
    with pytest.raises(ConflictError):
        service.register(
            ctx2,
            given_name="Rolled",
            family_name="Back",
            contact=ContactInfo(phone="+213555020202"),
            birth_date=None,
        )
    assert len(store.persons) == 1
    assert len(store.patients) == 1


def test_search_authorizes_and_masks_unauthorized_fields() -> None:
    """Mask phone for billing staff while exposing phone to secretary and doctor."""
    store = _FakeStore()
    service = _service(store)
    secretary = make_secretary_principal()
    assert service.me(secretary) == secretary

    service.register(
        CommandContext(principal=secretary, key=uuid4(), correlation_id=uuid4()),
        given_name="Yasmine",
        family_name="Haddad",
        contact=ContactInfo(phone="+213555010101"),
        birth_date=None,
    )

    sec_page = service.search(secretary, query="", page=PageRequest(limit=10))
    assert sec_page.items[0].phone == "+213555010101"

    doc_page = service.search(make_doctor_principal(), query="", page=PageRequest(limit=10))
    assert doc_page.items[0].phone == "+213555010101"

    billing_page = service.search(make_billing_principal(), query="", page=PageRequest(limit=10))
    assert billing_page.items[0].phone is None

    with pytest.raises(PermissionDeniedError):
        service.register(
            CommandContext(principal=make_doctor_principal(), key=uuid4(), correlation_id=uuid4()),
            given_name="Denied",
            family_name="Write",
            contact=ContactInfo(),
            birth_date=None,
        )

    assert CLINIC_A_ID == secretary.clinic_id
