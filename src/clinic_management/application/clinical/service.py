"""Clinical workflow implementing ``ClinicalWorkflow`` over ``VisitTransaction``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import cast
from uuid import UUID

from clinic_management.application.clinical.amendments import (
    execute_amend,
    execute_prescribe,
    validate_context,
)
from clinic_management.application.clinical.auth import (
    AssignedStaffLookup,
    PolicyProvider,
    clinical_default_grants,
    ensure_clinical_write,
    resolve_doctor_staff_id,
    resolve_policy,
)
from clinic_management.application.clinical.codec import (
    clinical_command_digest,
    validate_nonnegative_int,
    validate_uuid_value,
)
from clinic_management.application.clinical.queries import ClinicalQueries, default_assigned_staff
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import (
    CommandContext,
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.visit import ClinicalWorkflow
from clinic_management.application.ports.visit_transaction import (
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.clinical.validation import validate_clinical_text
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    InvalidTransitionError,
    NotFoundError,
)
from clinic_management.domain.shared.events import DomainEvent

_NOTE_MAX_LENGTH = 50_000


def _load_consultation_for_write(
    tx: VisitTransaction, clinic_id: UUID, consultation_id: UUID
) -> Consultation | None:
    """Use row-locking loader when the transaction repository supports it."""
    loader = cast(
        "Callable[[UUID, UUID], Consultation | None] | None",
        getattr(tx.clinical, "get_consultation_for_update", None),
    )
    if callable(loader):
        return loader(clinic_id, consultation_id)
    return tx.clinical.get_consultation(clinic_id, consultation_id)


class ClinicalService(ClinicalWorkflow):
    """Transaction-scoped use cases for consultations, amendments and prescriptions."""

    def __init__(
        self,
        transactions: TransactionFactory,
        *,
        clock: Clock,
        ids: IdGenerator,
        policy: PolicyProvider | None = None,
        assigned_staff: AssignedStaffLookup | None = None,
    ) -> None:
        """Inject platform transaction factory, clock, ID source and authorization policy.

        Args:
            transactions: Factory creating a fresh clinic-scoped ``VisitTransaction``.
            clock: Authoritative server UTC clock.
            ids: Identifier generator for newly created entities and audit/outbox rows.
            policy: Static ``AccessPolicy`` or per-transaction policy resolver.
            assigned_staff: Server lookup returning staff IDs assigned to a patient.
        """
        self._transactions = transactions
        self._clock = clock
        self._ids = ids
        self._policy: PolicyProvider = (
            policy if policy is not None else AccessPolicy(grants=clinical_default_grants())
        )
        self._assigned_staff: AssignedStaffLookup = (
            assigned_staff if assigned_staff is not None else default_assigned_staff
        )
        self._queries = ClinicalQueries(
            transactions,
            policy=self._policy,
            assigned_staff=self._assigned_staff,
        )

    def start(self, ctx: CommandContext, *, appointment_id: UUID, note: str) -> CommandReceipt:
        """Create a draft consultation for a checked-in appointment of the assigned doctor."""
        validate_context(ctx)
        validate_uuid_value(appointment_id, message_key="appointment.id.invalid")
        clean_note = validate_clinical_text(note, field="note", max_length=_NOTE_MAX_LENGTH)
        clinic_id = ctx.principal.clinic_id
        op = "ClinicalWorkflow.start"
        digest = clinical_command_digest(
            op,
            str(appointment_id),
            None,
            {"appointment_id": str(appointment_id), "note": clean_note},
        )
        with self._transactions(clinic_id=clinic_id) as tx:
            appointment = tx.appointments.get(clinic_id, appointment_id)
            if appointment is None:
                raise NotFoundError(code="NOT_FOUND", message_key="appointment.not_found")
            staff_id = resolve_doctor_staff_id(tx, clinic_id, appointment.doctor_id)
            ensure_clinical_write(
                resolve_policy(self._policy, tx, clinic_id),
                ctx.principal,
                permission=Permission.CLINICAL_WRITE,
                clinic_id=clinic_id,
                patient_id=appointment.patient_id,
                assigned_staff_id=staff_id,
            )
            replay = tx.receipts.lock_and_find(ctx, operation=op, digest=digest)
            if replay is not None:
                return replay
            if appointment.status is not AppointmentStatus.CHECKED_IN:
                raise InvalidTransitionError(
                    code="INVALID_TRANSITION",
                    message_key="clinical.consultation.appointment_not_checked_in",
                )
            now = self._clock.now()
            consultation = Consultation(
                id=self._ids.new_id(),
                clinic_id=clinic_id,
                patient_id=appointment.patient_id,
                appointment_id=appointment.id,
                doctor_id=appointment.doctor_id,
                note=clean_note,
                created_at=now,
                updated_at=now,
            )
            tx.clinical.add_consultation(consultation)
            receipt = CommandReceipt(
                key=ctx.key,
                operation=op,
                resource_id=consultation.id,
                resource_version=0,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            self._stage_audit(
                tx,
                ctx,
                action="CLINICAL_CONSULTATION_STARTED",
                resource_type="Consultation",
                resource_id=consultation.id,
                at=now,
            )
            tx.commit()
            return receipt

    def _prepare_consultation(
        self,
        tx: VisitTransaction,
        ctx: CommandContext,
        *,
        consultation_id: UUID,
        operation: str,
        digest: bytes,
    ) -> Consultation | CommandReceipt:
        """Load consultation, verify doctor assignment BEFORE replay lookup."""
        clinic_id = ctx.principal.clinic_id
        consultation = _load_consultation_for_write(tx, clinic_id, consultation_id)
        if consultation is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        staff_id = resolve_doctor_staff_id(tx, clinic_id, consultation.doctor_id)
        ensure_clinical_write(
            resolve_policy(self._policy, tx, clinic_id),
            ctx.principal,
            permission=Permission.CLINICAL_WRITE,
            clinic_id=clinic_id,
            patient_id=consultation.patient_id,
            assigned_staff_id=staff_id,
        )
        replay = tx.receipts.lock_and_find(ctx, operation=operation, digest=digest)
        return replay if replay is not None else consultation

    def save_note(
        self,
        ctx: CommandContext,
        *,
        consultation_id: UUID,
        note: str,
        expected_version: int,
    ) -> CommandReceipt:
        """Save draft note edits guarded by assigned-doctor check and optimistic version."""
        validate_context(ctx)
        validate_uuid_value(consultation_id, message_key="clinical.consultation.id.invalid")
        validate_nonnegative_int(expected_version, message_key="version.invalid")
        clean_note = validate_clinical_text(note, field="note", max_length=_NOTE_MAX_LENGTH)
        op = "ClinicalWorkflow.save_note"
        digest = clinical_command_digest(
            op, str(consultation_id), expected_version, {"note": clean_note}
        )
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            prepared = self._prepare_consultation(
                tx, ctx, consultation_id=consultation_id, operation=op, digest=digest
            )
            if isinstance(prepared, CommandReceipt):
                return prepared
            if prepared.version != expected_version:
                raise ConcurrencyError(
                    code="STALE_VERSION",
                    message_key="clinical.consultation.version_stale",
                )
            now = self._clock.now()
            prepared.update_note(clean_note, at=now)
            tx.clinical.save_consultation(prepared, expected_version=expected_version)
            receipt = CommandReceipt(
                key=ctx.key,
                operation=op,
                resource_id=prepared.id,
                resource_version=expected_version + 1,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            self._stage_audit(
                tx,
                ctx,
                action="CLINICAL_NOTE_SAVED",
                resource_type="Consultation",
                resource_id=prepared.id,
                at=now,
            )
            tx.commit()
            return receipt

    def finalize(
        self, ctx: CommandContext, *, consultation_id: UUID, expected_version: int
    ) -> CommandReceipt:
        """Finalize the consultation, append an immutable history entry and emit outbox event."""
        validate_context(ctx)
        validate_uuid_value(consultation_id, message_key="clinical.consultation.id.invalid")
        validate_nonnegative_int(expected_version, message_key="version.invalid")
        clinic_id = ctx.principal.clinic_id
        op = "ClinicalWorkflow.finalize"
        digest = clinical_command_digest(op, str(consultation_id), expected_version, {})
        with self._transactions(clinic_id=clinic_id) as tx:
            prepared = self._prepare_consultation(
                tx, ctx, consultation_id=consultation_id, operation=op, digest=digest
            )
            if isinstance(prepared, CommandReceipt):
                return prepared
            if prepared.version != expected_version:
                raise ConcurrencyError(
                    code="STALE_VERSION",
                    message_key="clinical.consultation.version_stale",
                )
            now = self._clock.now()
            prepared.finalize(at=now)
            tx.clinical.save_consultation(prepared, expected_version=expected_version)
            entry = ClinicalEntry(
                id=self._ids.new_id(),
                clinic_id=clinic_id,
                patient_id=prepared.patient_id,
                consultation_id=prepared.id,
                author_id=prepared.doctor_id,
                kind="consultation_note",
                content=prepared.note,
                recorded_at=now,
            )
            tx.clinical.append_entry(entry)
            new_version = expected_version + 1
            receipt = CommandReceipt(
                key=ctx.key,
                operation=op,
                resource_id=prepared.id,
                resource_version=new_version,
                committed_at=now,
            )
            tx.receipts.save(ctx, receipt, digest=digest)
            self._stage_audit(
                tx,
                ctx,
                action="CLINICAL_CONSULTATION_FINALIZED",
                resource_type="Consultation",
                resource_id=prepared.id,
                at=now,
            )
            tx.stage_event(
                DomainEvent(
                    event_id=self._ids.new_id(),
                    event_type="CONSULTATION_FINALIZED",
                    clinic_id=clinic_id,
                    entity_id=prepared.id,
                    entity_version=new_version,
                    actor_id=ctx.principal.account_id,
                    occurred_at=now,
                    correlation_id=ctx.correlation_id,
                )
            )
            tx.commit()
            return receipt

    def amend(
        self,
        ctx: CommandContext,
        *,
        entry_id: UUID,
        reason: str,
        replacement_content: str,
    ) -> CommandReceipt:
        """Append an immutable correction preserving the original ``ClinicalEntry``."""
        return execute_amend(
            self._transactions,
            clock=self._clock,
            ids=self._ids,
            policy=self._policy,
            ctx=ctx,
            entry_id=entry_id,
            reason=reason,
            replacement_content=replacement_content,
        )

    def prescribe(
        self,
        ctx: CommandContext,
        *,
        consultation_id: UUID,
        items: tuple[PrescriptionItem, ...],
    ) -> CommandReceipt:
        """Issue an ordered prescription for the authorized consultation and stage event."""
        return execute_prescribe(
            self._transactions,
            clock=self._clock,
            ids=self._ids,
            policy=self._policy,
            ctx=ctx,
            consultation_id=consultation_id,
            items=items,
        )

    def history(
        self,
        principal: Principal,
        *,
        patient_id: UUID,
        page: PageRequest,
    ) -> Page[ClinicalEntrySummary]:
        """Return bounded, narrative-free clinical history summaries for authorized actors."""
        return self._queries.history(principal, patient_id=patient_id, page=page)

    def services(self, principal: Principal, *, page: PageRequest) -> Page[ServiceSnapshot]:
        """List active clinic services projected as billing-safe snapshots."""
        return self._queries.services(principal, page=page)

    def consultation(self, principal: Principal, *, consultation_id: UUID) -> ConsultationView:
        """Reload an authorized consultation and its current optimistic version."""
        return self._queries.consultation(principal, consultation_id=consultation_id)

    def corrections(self, principal: Principal, *, entry_id: UUID) -> EntryHistory:
        """Read the original immutable clinical entry and its ordered corrections."""
        return self._queries.corrections(principal, entry_id=entry_id)

    def is_visible(self, principal: Principal, operation_or_event: str, entity_id: UUID) -> bool:
        """Authorize a receipt lookup or socket hint against live grants and assignment."""
        return self._queries.is_visible(principal, operation_or_event, entity_id)

    def _stage_audit(
        self,
        tx: VisitTransaction,
        ctx: CommandContext,
        *,
        action: str,
        resource_type: str,
        resource_id: UUID,
        at: datetime,
    ) -> None:
        """Stage a non-narrative audit entry inside the active transaction."""
        tx.stage_audit(
            AuditEntry(
                id=self._ids.new_id(),
                clinic_id=ctx.principal.clinic_id,
                actor_id=ctx.principal.account_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome="SUCCESS",
                occurred_at=at,
                correlation_id=ctx.correlation_id,
            )
        )
