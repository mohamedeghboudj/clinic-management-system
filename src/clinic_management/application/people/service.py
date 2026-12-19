"""Application service implementing PatientWorkflow with atomic registration and replay."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from hashlib import sha256
from uuid import UUID

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.visit import PatientWorkflow
from clinic_management.application.ports.visit_transaction import (
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import PermissionDeniedError
from clinic_management.domain.shared.events import DomainEvent

_PATIENT_SEARCH_FIELDS = frozenset({"patient_number", "display_name", "phone"})
_REGISTER_OPERATION = "PatientWorkflow.register"


def _command_digest(
    operation: str, target: str, version: int | None, body: dict[str, object]
) -> bytes:
    """Compute a deterministic SHA-256 digest matching the persistence receipt contract."""
    canonical = json.dumps(
        [operation, target, version, body],
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(canonical).digest()


class PatientService(PatientWorkflow):
    """Coordinate clinic-scoped patient registration, search, and identity inspection."""

    def __init__(
        self,
        *,
        transactions: TransactionFactory,
        ids: IdGenerator,
        clock: Clock,
        policy_for: Callable[[VisitTransaction, UUID], AccessPolicy],
        allocate_patient_number: Callable[[VisitTransaction, UUID], str] | None = None,
    ) -> None:
        """Initialize the workflow with transaction, ID, clock, and policy dependencies."""
        self.transactions = transactions
        self.ids = ids
        self.clock = clock
        self.policy_for = policy_for
        self.allocate_patient_number = allocate_patient_number or self._default_number

    def _default_number(self, _tx: VisitTransaction, _clinic_id: UUID) -> str:
        """Generate a unique clinic-scoped patient number when no sequential allocator is bound."""
        return f"PAT-{self.ids.new_id().hex[:8].upper()}"

    def me(self, principal: Principal) -> Principal:
        """Return the current server-verified clinic identity."""
        return principal

    def register(
        self,
        ctx: CommandContext,
        *,
        given_name: str,
        family_name: str,
        contact: ContactInfo,
        birth_date: date | None,
    ) -> CommandReceipt:
        """Register a Person and Patient atomically with idempotent replay support."""
        person_id = self.ids.new_id()
        patient_id = self.ids.new_id()
        person = Person(
            id=person_id,
            given_name=given_name,
            family_name=family_name,
            contact=contact,
            birth_date=birth_date,
        )
        body: dict[str, object] = {
            "given_name": person.given_name,
            "family_name": person.family_name,
            "contact": {"phone": person.contact.phone, "email": person.contact.email},
            "birth_date": person.birth_date.isoformat() if person.birth_date else None,
        }
        digest = _command_digest(_REGISTER_OPERATION, str(ctx.principal.clinic_id), None, body)

        with self.transactions(clinic_id=ctx.principal.clinic_id) as tx:
            policy = self.policy_for(tx, ctx.principal.clinic_id)
            policy.require(
                ctx.principal,
                Permission.PATIENT_WRITE,
                ResourceContext(
                    clinic_id=ctx.principal.clinic_id,
                    patient_id=None,
                    assigned_staff_ids=frozenset(),
                    available_fields=frozenset(),
                ),
            )
            existing = tx.receipts.lock_and_find(ctx, operation=_REGISTER_OPERATION, digest=digest)
            if existing is not None:
                return existing

            patient_number = self.allocate_patient_number(tx, ctx.principal.clinic_id)
            patient = Patient(
                id=patient_id,
                clinic_id=ctx.principal.clinic_id,
                person_id=person.id,
                patient_number=patient_number,
            )
            tx.persons.add(person)
            tx.patients.add(patient)

            now = self.clock.now()
            receipt = CommandReceipt(
                key=ctx.key,
                operation=_REGISTER_OPERATION,
                resource_id=patient.id,
                resource_version=patient.version,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            tx.stage_audit(
                AuditEntry(
                    id=self.ids.new_id(),
                    clinic_id=ctx.principal.clinic_id,
                    actor_id=ctx.principal.account_id,
                    action="PATIENT_REGISTERED",
                    resource_type="patient",
                    resource_id=patient.id,
                    outcome="SUCCESS",
                    occurred_at=now,
                    correlation_id=ctx.correlation_id,
                )
            )
            tx.stage_event(
                DomainEvent(
                    event_id=self.ids.new_id(),
                    event_type="PATIENT_REGISTERED",
                    clinic_id=ctx.principal.clinic_id,
                    entity_id=patient.id,
                    entity_version=patient.version,
                    actor_id=ctx.principal.account_id,
                    occurred_at=now,
                    correlation_id=ctx.correlation_id,
                )
            )
            tx.commit()
            return receipt

    def search(
        self,
        principal: Principal,
        *,
        query: str,
        page: PageRequest,
    ) -> Page[PatientSummary]:
        """Search clinic patients with authorization and field masking."""
        with self.transactions(clinic_id=principal.clinic_id) as tx:
            policy = self.policy_for(tx, principal.clinic_id)
            resource = ResourceContext(
                clinic_id=principal.clinic_id,
                patient_id=None,
                assigned_staff_ids=frozenset(),
                available_fields=_PATIENT_SEARCH_FIELDS,
            )
            policy.require(principal, Permission.PATIENT_READ, resource)
            allowed = policy.allowed_fields(principal, Permission.PATIENT_READ, resource)
            if "patient_number" not in allowed or "display_name" not in allowed:
                raise PermissionDeniedError(
                    code="PERMISSION_DENIED",
                    message_key="access.fields.denied",
                )
            raw_page = tx.patients.search(principal.clinic_id, query, page)
            if "phone" in allowed:
                return raw_page
            masked = tuple(
                PatientSummary(
                    patient_id=item.patient_id,
                    patient_number=item.patient_number,
                    display_name=item.display_name,
                    phone=None,
                    version=item.version,
                )
                for item in raw_page.items
            )
            return Page(items=masked, next_cursor=raw_page.next_cursor)
