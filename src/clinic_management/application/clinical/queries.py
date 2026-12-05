"""Read-only clinical projections and live visibility rechecks for ConnectedGateway."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from clinic_management.application.clinical.auth import (
    AssignedStaffLookup,
    PolicyProvider,
    ensure_clinical_read,
    ensure_services_read,
    resolve_doctor_staff_id,
    resolve_policy,
)
from clinic_management.application.clinical.codec import validate_uuid_value
from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import MAX_PAGE_SIZE, Page, PageRequest
from clinic_management.application.contracts.visit import (
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.application.ports.visit_transaction import (
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.shared.errors import ClinicError, NotFoundError


def default_assigned_staff(
    tx: VisitTransaction,
    clinic_id: UUID,
    patient_id: UUID,
) -> frozenset[UUID]:
    """Derive assigned staff IDs from existing patient entries when no index hook is supplied."""
    history = tx.clinical.list_history(clinic_id, patient_id, PageRequest(limit=MAX_PAGE_SIZE))
    staff_ids: set[UUID] = set()
    for summary in history.items:
        doc = tx.staff.get_doctor(clinic_id, summary.author_id)
        if doc is not None:
            staff_ids.add(doc.staff_id)
    return frozenset(staff_ids)


def _payment_get(payments: object, clinic_id: UUID, payment_id: UUID) -> object | None:
    """Use the optional payment lookup extension without widening the port."""
    getter = getattr(payments, "get", None)
    return getter(clinic_id, payment_id) if callable(getter) else None


def _billing_repositories(tx: VisitTransaction) -> tuple[object, object] | None:
    """Return optional billing visibility adapters, failing closed when absent."""
    try:
        invoices = cast("object", tx.invoices)
        payments = cast("object", tx.payments)
    except AttributeError, NotImplementedError:
        return None
    if not callable(getattr(invoices, "get", None)) or not callable(getattr(payments, "get", None)):
        return None
    return invoices, payments


class ClinicalQueries:
    """Authorized read queries for clinical history, notes, corrections and services."""

    def __init__(
        self,
        transactions: TransactionFactory,
        *,
        policy: PolicyProvider,
        assigned_staff: AssignedStaffLookup,
    ) -> None:
        """Bind read projections to the shared transaction factory and policy."""
        self._transactions = transactions
        self._policy = policy
        self._assigned_staff = assigned_staff

    def history(
        self,
        principal: Principal,
        *,
        patient_id: UUID,
        page: PageRequest,
    ) -> Page[ClinicalEntrySummary]:
        """Return bounded, narrative-free clinical history summaries for authorized actors."""
        validate_uuid_value(patient_id, message_key="patient.id.invalid")
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            assigned_ids = self._assigned_staff(tx, clinic_id, patient_id)
            ensure_clinical_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
                patient_id=patient_id,
                assigned_staff_ids=assigned_ids,
            )
            return tx.clinical.list_history(clinic_id, patient_id, page)

    def services(self, principal: Principal, *, page: PageRequest) -> Page[ServiceSnapshot]:
        """List active clinic services projected as billing-safe snapshots."""
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            ensure_services_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
            )
            catalog_page = tx.catalog.list_active(clinic_id, page)
            snapshots = tuple(
                ServiceSnapshot(
                    service_id=item.id,
                    description=item.description,
                    unit_price=item.price,
                )
                for item in catalog_page.items
            )
            return Page(items=snapshots, next_cursor=catalog_page.next_cursor)

    def consultation(self, principal: Principal, *, consultation_id: UUID) -> ConsultationView:
        """Reload an authorized consultation and its current optimistic version."""
        validate_uuid_value(consultation_id, message_key="clinical.consultation.id.invalid")
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            cons = tx.clinical.get_consultation(clinic_id, consultation_id)
            if cons is None:
                raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
            staff_id = resolve_doctor_staff_id(tx, clinic_id, cons.doctor_id)
            ensure_clinical_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
                patient_id=cons.patient_id,
                assigned_staff_ids=frozenset({staff_id}),
                required_fields=frozenset({"note"}),
            )
            return ConsultationView(
                consultation_id=cons.id,
                appointment_id=cons.appointment_id,
                note=cons.note,
                status=cons.status,
                version=cons.version,
            )

    def corrections(self, principal: Principal, *, entry_id: UUID) -> EntryHistory:
        """Read the original immutable clinical entry and its ordered corrections."""
        validate_uuid_value(entry_id, message_key="clinical.entry.id.invalid")
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            entry = tx.clinical.get_entry(clinic_id, entry_id)
            if entry is None:
                raise NotFoundError(code="NOT_FOUND", message_key="clinical.entry.not_found")
            doctor_id = entry.author_id
            if entry.consultation_id is not None:
                cons = tx.clinical.get_consultation(clinic_id, entry.consultation_id)
                if cons is not None:
                    doctor_id = cons.doctor_id
            staff_id = resolve_doctor_staff_id(tx, clinic_id, doctor_id)
            ensure_clinical_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
                patient_id=entry.patient_id,
                assigned_staff_ids=frozenset({staff_id}),
                required_fields=frozenset({"content", "replacement_content", "reason"}),
            )
            amendments = tx.clinical.list_amendments(clinic_id, entry_id)
            return EntryHistory(original=entry, amendments=amendments)

    def is_visible(self, principal: Principal, operation_or_event: str, entity_id: UUID) -> bool:
        """Authorize a clinical receipt lookup or change hint against current policy/assignment."""
        consultation_ops = {
            "ClinicalWorkflow.start",
            "ClinicalWorkflow.save_note",
            "ClinicalWorkflow.finalize",
            "CONSULTATION_FINALIZED",
        }
        prescription_ops = {"ClinicalWorkflow.prescribe", "PRESCRIPTION_ISSUED"}
        try:
            if operation_or_event in {
                "BillingWorkflow.draft",
                "BillingWorkflow.issue",
                "BillingWorkflow.pay",
                "BillingWorkflow.reverse",
                "INVOICE_DRAFTED",
                "INVOICE_ISSUED",
                "PAYMENT_RECORDED",
                "PAYMENT_REVERSED",
            }:
                return self._billing_visible(principal, operation_or_event, entity_id)
            if operation_or_event in consultation_ops:
                self.consultation(principal, consultation_id=entity_id)
                return True
            if operation_or_event in prescription_ops:
                return self._prescription_visible(principal, entity_id)
            if operation_or_event == "ClinicalWorkflow.amend":
                return self._amendment_visible(principal, entity_id)
        except ClinicError:
            return False
        return False

    def _billing_visible(
        self, principal: Principal, operation_or_event: str, entity_id: UUID
    ) -> bool:
        """Check whether a billing receipt or event belongs to an authorized clinic actor."""
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            repositories = _billing_repositories(tx)
            if repositories is None:
                return False
            invoices, payments = repositories
            if operation_or_event in {"BillingWorkflow.pay", "PAYMENT_RECORDED"}:
                payment = _payment_get(payments, clinic_id, entity_id)
                invoice_id = getattr(payment, "invoice_id", None)
            elif operation_or_event in {"BillingWorkflow.reverse", "PAYMENT_REVERSED"}:
                getter = getattr(payments, "get_reversal", None)
                reversal = getter(clinic_id, entity_id) if callable(getter) else None
                payment = (
                    _payment_get(payments, clinic_id, reversal.payment_id)
                    if reversal is not None
                    else None
                )
                invoice_id = getattr(payment, "invoice_id", None)
            else:
                invoice_id = entity_id
            invoice_get = cast("object", getattr(invoices, "get", None))
            invoice = (
                invoice_get(clinic_id, invoice_id)
                if callable(invoice_get) and invoice_id is not None
                else None
            )
            if invoice is None:
                return False
            resolve_policy(self._policy, tx, clinic_id).require(
                principal,
                Permission.BILLING_READ,
                ResourceContext(
                    clinic_id=clinic_id,
                    patient_id=invoice.patient_id,
                    assigned_staff_ids=frozenset(),
                    available_fields=frozenset(),
                ),
            )
            return True

    def _prescription_visible(self, principal: Principal, prescription_id: UUID) -> bool:
        """Check whether *principal* may observe a clinical prescription event or receipt."""
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            rx = tx.clinical.get_prescription(clinic_id, prescription_id)
            if rx is None:
                return False
            staff_id = resolve_doctor_staff_id(tx, clinic_id, rx.doctor_id)
            ensure_clinical_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
                patient_id=rx.patient_id,
                assigned_staff_ids=frozenset({staff_id}),
            )
            return True

    def _amendment_visible(self, principal: Principal, amendment_id: UUID) -> bool:
        """Check whether *principal* may observe an amendment command receipt."""
        clinic_id = principal.clinic_id
        with self._transactions(clinic_id=clinic_id) as tx:
            loader = getattr(tx.clinical, "get_amendment", None)
            if not callable(loader):
                return False
            amendment = cast("ClinicalAmendment | None", loader(clinic_id, amendment_id))
            if amendment is None:
                return False
            staff_id = resolve_doctor_staff_id(tx, clinic_id, amendment.author_id)
            ensure_clinical_read(
                resolve_policy(self._policy, tx, clinic_id),
                principal,
                clinic_id=clinic_id,
                patient_id=amendment.patient_id,
                assigned_staff_ids=frozenset({staff_id}),
            )
            return True
