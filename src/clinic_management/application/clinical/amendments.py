"""Clinical amendment and prescription issuance command handlers."""

from __future__ import annotations

from uuid import UUID

from clinic_management.application.clinical.auth import (
    PolicyProvider,
    ensure_clinical_write,
    resolve_doctor_staff_id,
    resolve_policy,
)
from clinic_management.application.clinical.codec import (
    clinical_command_digest,
    normalize_prescription_items,
    validate_uuid_value,
)
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.visit_transaction import (
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.access.audit import AuditEntry
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.prescription import Prescription, PrescriptionItem
from clinic_management.domain.clinical.validation import validate_clinical_text
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import (
    InvalidTransitionError,
    NotFoundError,
    ValidationError,
)
from clinic_management.domain.shared.events import DomainEvent

_REASON_MAX_LENGTH = 2_000
_CONTENT_MAX_LENGTH = 100_000


def validate_context(ctx: CommandContext) -> None:
    """Verify server-constructed command context fields are valid UUIDs."""
    validate_uuid_value(ctx.key, message_key="command.key.invalid")
    validate_uuid_value(ctx.correlation_id, message_key="command.correlation.invalid")


def stage_clinical_audit(
    tx: VisitTransaction,
    ctx: CommandContext,
    *,
    ids: IdGenerator,
    action: str,
    resource_type: str,
    resource_id: UUID,
    clock: Clock,
) -> object:
    """Stage a narrative-free clinical audit record using current authoritative clock."""
    now = clock.now()
    tx.stage_audit(
        AuditEntry(
            id=ids.new_id(),
            clinic_id=ctx.principal.clinic_id,
            actor_id=ctx.principal.account_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome="SUCCESS",
            occurred_at=now,
            correlation_id=ctx.correlation_id,
        )
    )
    return now


def execute_amend(
    transactions: TransactionFactory,
    *,
    clock: Clock,
    ids: IdGenerator,
    policy: PolicyProvider,
    ctx: CommandContext,
    entry_id: UUID,
    reason: str,
    replacement_content: str,
) -> CommandReceipt:
    """Append an immutable correction preserving the original ``ClinicalEntry``."""
    validate_context(ctx)
    validate_uuid_value(entry_id, message_key="clinical.entry.id.invalid")
    clean_reason = validate_clinical_text(reason, field="reason", max_length=_REASON_MAX_LENGTH)
    clean_content = validate_clinical_text(
        replacement_content,
        field="replacement_content",
        max_length=_CONTENT_MAX_LENGTH,
    )
    clinic_id = ctx.principal.clinic_id
    op = "ClinicalWorkflow.amend"
    digest = clinical_command_digest(
        op,
        str(entry_id),
        None,
        {"reason": clean_reason, "replacement_content": clean_content},
    )
    with transactions(clinic_id=clinic_id) as tx:
        entry = tx.clinical.get_entry(clinic_id, entry_id)
        if entry is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.entry.not_found")
        doctor_id = entry.author_id
        if entry.consultation_id is not None:
            cons = tx.clinical.get_consultation(clinic_id, entry.consultation_id)
            if cons is not None:
                doctor_id = cons.doctor_id
        staff_id = resolve_doctor_staff_id(tx, clinic_id, doctor_id)
        ensure_clinical_write(
            resolve_policy(policy, tx, clinic_id),
            ctx.principal,
            permission=Permission.CLINICAL_WRITE,
            clinic_id=clinic_id,
            patient_id=entry.patient_id,
            assigned_staff_id=staff_id,
        )
        replay = tx.receipts.lock_and_find(ctx, operation=op, digest=digest)
        if replay is not None:
            return replay
        now = clock.now()
        amendment = ClinicalAmendment(
            id=ids.new_id(),
            clinic_id=clinic_id,
            patient_id=entry.patient_id,
            entry_id=entry.id,
            author_id=doctor_id,
            reason=clean_reason,
            replacement_content=clean_content,
            recorded_at=now,
        )
        tx.clinical.append_amendment(amendment)
        receipt = CommandReceipt(
            key=ctx.key,
            operation=op,
            resource_id=amendment.id,
            resource_version=0,
            committed_at=now,
        )
        tx.receipts.save(ctx, receipt, digest=digest)
        stage_clinical_audit(
            tx,
            ctx,
            ids=ids,
            action="CLINICAL_AMENDMENT_APPENDED",
            resource_type="ClinicalAmendment",
            resource_id=amendment.id,
            clock=clock,
        )
        tx.commit()
        return receipt


def execute_prescribe(
    transactions: TransactionFactory,
    *,
    clock: Clock,
    ids: IdGenerator,
    policy: PolicyProvider,
    ctx: CommandContext,
    consultation_id: UUID,
    items: tuple[PrescriptionItem, ...],
) -> CommandReceipt:
    """Issue an ordered prescription for the authorized consultation and stage outbox event."""
    validate_context(ctx)
    validate_uuid_value(consultation_id, message_key="clinical.consultation.id.invalid")
    if not isinstance(items, tuple):
        raise ValidationError(
            code="INVALID_VALUE", message_key="clinical.prescription.items.invalid"
        )
    normalized_items = normalize_prescription_items(items)
    clinic_id = ctx.principal.clinic_id
    op = "ClinicalWorkflow.prescribe"
    digest = clinical_command_digest(
        op,
        str(consultation_id),
        None,
        {"consultation_id": str(consultation_id), "items": normalized_items},
    )
    with transactions(clinic_id=clinic_id) as tx:
        consultation = tx.clinical.get_consultation(clinic_id, consultation_id)
        if consultation is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        staff_id = resolve_doctor_staff_id(tx, clinic_id, consultation.doctor_id)
        ensure_clinical_write(
            resolve_policy(policy, tx, clinic_id),
            ctx.principal,
            permission=Permission.PRESCRIBE,
            clinic_id=clinic_id,
            patient_id=consultation.patient_id,
            assigned_staff_id=staff_id,
        )
        replay = tx.receipts.lock_and_find(ctx, operation=op, digest=digest)
        if replay is not None:
            return replay
        appt = tx.appointments.get(clinic_id, consultation.appointment_id)
        if appt is not None and appt.status not in {
            AppointmentStatus.CHECKED_IN,
            AppointmentStatus.COMPLETED,
        }:
            raise InvalidTransitionError(
                code="INVALID_TRANSITION",
                message_key="clinical.prescription.appointment_ineligible",
            )
        now = clock.now()
        prescription = Prescription(
            id=ids.new_id(),
            clinic_id=clinic_id,
            patient_id=consultation.patient_id,
            doctor_id=consultation.doctor_id,
            consultation_id=consultation.id,
        )
        for item in items:
            prescription.add_item(item)
        prescription.issue(at=now)
        tx.clinical.add_prescription(prescription)
        receipt = CommandReceipt(
            key=ctx.key,
            operation=op,
            resource_id=prescription.id,
            resource_version=0,
            committed_at=now,
        )
        tx.receipts.save(ctx, receipt, digest=digest)
        tx.stage_audit(
            AuditEntry(
                id=ids.new_id(),
                clinic_id=clinic_id,
                actor_id=ctx.principal.account_id,
                action="CLINICAL_PRESCRIPTION_ISSUED",
                resource_type="Prescription",
                resource_id=prescription.id,
                outcome="SUCCESS",
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
        )
        tx.stage_event(
            DomainEvent(
                event_id=ids.new_id(),
                event_type="PRESCRIPTION_ISSUED",
                clinic_id=clinic_id,
                entity_id=prescription.id,
                entity_version=0,
                actor_id=ctx.principal.account_id,
                occurred_at=now,
                correlation_id=ctx.correlation_id,
            )
        )
        tx.commit()
        return receipt
