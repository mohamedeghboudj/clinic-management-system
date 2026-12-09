"""Transactional billing command and query workflows."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from clinic_management.application.billing._helpers import (
    IdentifierGenerator,
    advance_invoice_version,
    check_version,
    digest,
    find_payment,
    ledger,
    line_from_snapshot,
    money_payload,
    require_uuid_tuple,
    stage_effects,
)
from clinic_management.application.billing._helpers import locked_payment as acquire_locked_payment
from clinic_management.application.billing.platform import find_receipt
from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.visit import BillingWorkflow
from clinic_management.application.ports.visit_transaction import TransactionFactory
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.balance import (
    BalanceSummary,
    calculate_balance,
    validate_payment,
)
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.billing.invoice import Invoice
from clinic_management.domain.billing.payment import Payment
from clinic_management.domain.billing.reversal import PaymentReversal, validate_reversal
from clinic_management.domain.shared.errors import NotFoundError
from clinic_management.domain.shared.money import Money


class BillingWorkflowService(BillingWorkflow):
    """Implement billing commands over the shared transaction boundary."""

    def __init__(
        self,
        transactions: TransactionFactory,
        policy: AccessPolicy,
        clock: Clock,
        identifiers: IdentifierGenerator,
    ) -> None:
        """Bind the workflow to shared transaction, policy, clock and IDs.

        Args:
            transactions: Factory returning a clinic-scoped active transaction.
            policy: Explicit deny-by-default authorization policy.
            clock: Authoritative UTC clock.
            identifiers: UUID source for entities, effects and receipts.
        """
        self._transactions = transactions
        self._policy = policy
        self._clock = clock
        self._identifiers = identifiers

    def draft(
        self,
        ctx: CommandContext,
        *,
        patient_id: UUID,
        consultation_id: UUID,
        service_ids: tuple[UUID, ...],
    ) -> CommandReceipt:
        """Create a draft invoice from ordered finalized-visit snapshots."""
        require_uuid_tuple(service_ids, "invoice.services.invalid")
        request_digest = digest(
            "BillingWorkflow.draft",
            patient_id,
            None,
            {
                "patient_id": str(patient_id),
                "consultation_id": str(consultation_id),
                "service_ids": [str(item) for item in service_ids],
            },
        )
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            self._authorize(ctx.principal, Permission.BILLING_WRITE, patient_id=patient_id)
            replay = find_receipt(
                tx.receipts, ctx, operation="BillingWorkflow.draft", digest=request_digest
            )
            if replay is not None:
                return replay
            invoice = Invoice(
                id=self._identifiers.new_id(),
                clinic_id=ctx.principal.clinic_id,
                patient_id=patient_id,
                currency="DZD",
            )
            for service_id in service_ids:
                snapshot = tx.billing_source.snapshot(
                    ctx.principal.clinic_id,
                    patient_id,
                    consultation_id,
                    service_id,
                )
                invoice.add_line(line_from_snapshot(snapshot, consultation_id, self._identifiers))
            tx.invoices.add(invoice)
            receipt = self._receipt(ctx, "BillingWorkflow.draft", invoice.id, invoice.version)
            stage_effects(
                tx, self._identifiers, ctx, receipt, "INVOICE_DRAFTED", invoice.id, invoice.version
            )
            tx.receipts.save(ctx, receipt, digest=request_digest)
            tx.commit()
            return receipt

    def issue(
        self, ctx: CommandContext, *, invoice_id: UUID, expected_version: int, due_on: date
    ) -> CommandReceipt:
        """Allocate an invoice number and issue a draft under optimistic locking."""
        request_digest = digest(
            "BillingWorkflow.issue",
            invoice_id,
            expected_version,
            {"due_on": due_on.isoformat()},
        )
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            invoice = tx.invoices.get(ctx.principal.clinic_id, invoice_id)
            self._authorize_for_invoice(ctx.principal, Permission.BILLING_WRITE, invoice)
            replay = find_receipt(
                tx.receipts, ctx, operation="BillingWorkflow.issue", digest=request_digest
            )
            if replay is not None:
                return replay
            locked = tx.invoices.get_for_update(ctx.principal.clinic_id, invoice_id)
            if locked is None:
                raise NotFoundError(code="NOT_FOUND", message_key="invoice.not_found")
            check_version(locked, expected_version)
            at = self._clock.now()
            locked.issue(
                tx.numbers.next_number(locked.clinic_id, at.year),
                at=at,
                due_on=due_on,
            )
            tx.invoices.save(locked, expected_version=expected_version)
            receipt = self._receipt(ctx, "BillingWorkflow.issue", locked.id, expected_version + 1)
            stage_effects(
                tx,
                self._identifiers,
                ctx,
                receipt,
                "INVOICE_ISSUED",
                locked.id,
                receipt.resource_version,
            )
            tx.receipts.save(ctx, receipt, digest=request_digest)
            tx.commit()
            return receipt

    def pay(
        self,
        ctx: CommandContext,
        *,
        invoice_id: UUID,
        amount: Money,
        method: PaymentMethod,
        expected_version: int,
    ) -> CommandReceipt:
        """Record one payment after locking and validating the invoice balance."""
        request_digest = digest(
            "BillingWorkflow.pay",
            invoice_id,
            expected_version,
            {"amount": money_payload(amount), "method": method.value},
        )
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            invoice = tx.invoices.get(ctx.principal.clinic_id, invoice_id)
            self._authorize_for_invoice(ctx.principal, Permission.PAYMENT_RECORD, invoice)
            replay = find_receipt(
                tx.receipts, ctx, operation="BillingWorkflow.pay", digest=request_digest
            )
            if replay is not None:
                return replay
            locked = tx.invoices.get_for_update(ctx.principal.clinic_id, invoice_id)
            if locked is None:
                raise NotFoundError(code="NOT_FOUND", message_key="invoice.not_found")
            check_version(locked, expected_version)
            payments, reversals = ledger(tx.payments, locked)
            validate_payment(locked, amount, payments, reversals)
            payment = Payment(
                id=self._identifiers.new_id(),
                clinic_id=locked.clinic_id,
                invoice_id=locked.id,
                amount=amount,
                method=method,
                received_at=self._clock.now(),
                received_by=ctx.principal.account_id,
                idempotency_key=ctx.key,
            )
            tx.payments.add(payment)
            advance_invoice_version(tx.invoices, locked, expected_version)
            receipt = self._receipt(ctx, "BillingWorkflow.pay", payment.id, expected_version + 1)
            stage_effects(
                tx,
                self._identifiers,
                ctx,
                receipt,
                "PAYMENT_RECORDED",
                payment.id,
                receipt.resource_version,
            )
            tx.receipts.save(ctx, receipt, digest=request_digest)
            tx.commit()
            return receipt

    def reverse(
        self,
        ctx: CommandContext,
        *,
        payment_id: UUID,
        amount: Money,
        reason: str,
        expected_version: int,
    ) -> CommandReceipt:
        """Reverse an allowed payment amount under the parent invoice lock."""
        request_digest = digest(
            "BillingWorkflow.reverse",
            payment_id,
            expected_version,
            {"amount": money_payload(amount), "reason": reason.strip()},
        )
        with self._transactions(clinic_id=ctx.principal.clinic_id) as tx:
            payment = find_payment(tx.payments, ctx.principal.clinic_id, payment_id)
            invoice = (
                tx.invoices.get(ctx.principal.clinic_id, payment.invoice_id)
                if payment is not None
                else None
            )
            self._authorize_for_invoice(ctx.principal, Permission.PAYMENT_REVERSE, invoice)
            if payment is None:
                raise NotFoundError(code="NOT_FOUND", message_key="payment.not_found")
            replay = find_receipt(
                tx.receipts, ctx, operation="BillingWorkflow.reverse", digest=request_digest
            )
            if replay is not None:
                return replay
            locked_invoice = tx.invoices.get_for_update(ctx.principal.clinic_id, payment.invoice_id)
            if locked_invoice is None:
                raise NotFoundError(code="NOT_FOUND", message_key="invoice.not_found")
            check_version(locked_invoice, expected_version)
            locked_payment = acquire_locked_payment(
                tx.payments, ctx.principal.clinic_id, payment_id, locked_invoice.id
            )
            existing = tx.payments.list_reversals(ctx.principal.clinic_id, payment_id)
            validate_reversal(locked_payment, amount, existing)
            reversal = PaymentReversal(
                id=self._identifiers.new_id(),
                clinic_id=locked_invoice.clinic_id,
                payment_id=locked_payment.id,
                amount=amount,
                reason=reason,
                reversed_at=self._clock.now(),
                reversed_by=ctx.principal.account_id,
                idempotency_key=ctx.key,
            )
            tx.payments.add_reversal(reversal)
            advance_invoice_version(tx.invoices, locked_invoice, expected_version)
            receipt = self._receipt(
                ctx, "BillingWorkflow.reverse", reversal.id, expected_version + 1
            )
            stage_effects(
                tx,
                self._identifiers,
                ctx,
                receipt,
                "PAYMENT_REVERSED",
                reversal.id,
                receipt.resource_version,
            )
            tx.receipts.save(ctx, receipt, digest=request_digest)
            tx.commit()
            return receipt

    def balance(self, principal: Principal, *, invoice_id: UUID) -> BalanceSummary:
        """Return the current authorized balance for an invoice."""
        with self._transactions(clinic_id=principal.clinic_id) as tx:
            invoice = tx.invoices.get(principal.clinic_id, invoice_id)
            self._authorize_for_invoice(principal, Permission.BILLING_READ, invoice)
            if invoice is None:
                raise NotFoundError(code="NOT_FOUND", message_key="invoice.not_found")
            payments, reversals = ledger(tx.payments, invoice)
            return calculate_balance(invoice, payments, reversals)

    def summary(self, principal: Principal, *, invoice_id: UUID) -> InvoiceSummary:
        """Return the current authorized invoice summary."""
        with self._transactions(clinic_id=principal.clinic_id) as tx:
            invoice = tx.invoices.get(principal.clinic_id, invoice_id)
            self._authorize_for_invoice(principal, Permission.BILLING_READ, invoice)
            if invoice is None:
                raise NotFoundError(code="NOT_FOUND", message_key="invoice.not_found")
            payments, reversals = ledger(tx.payments, invoice)
            balance = calculate_balance(invoice, payments, reversals)
            return InvoiceSummary(
                invoice_id=invoice.id,
                patient_id=invoice.patient_id,
                number=invoice.number,
                status=invoice.status,
                total=balance.total,
                outstanding=balance.outstanding,
                due_on=invoice.due_on,
                version=invoice.version,
            )

    def _authorize(self, principal: Principal, permission: Permission, *, patient_id: UUID) -> None:
        """Authorize a patient-scoped command using trusted patient facts."""
        self._policy.require(
            principal,
            permission,
            ResourceContext(
                clinic_id=principal.clinic_id,
                patient_id=patient_id,
                assigned_staff_ids=frozenset(),
                available_fields=frozenset(),
            ),
        )

    def _authorize_for_invoice(
        self, principal: Principal, permission: Permission, invoice: Invoice | None
    ) -> None:
        """Authorize an invoice operation without leaking invisible resources."""
        patient_id = invoice.patient_id if invoice is not None else UUID(int=0)
        self._authorize(principal, permission, patient_id=patient_id)

    def _receipt(
        self, ctx: CommandContext, operation: str, resource_id: UUID, version: int
    ) -> CommandReceipt:
        """Build a receipt with an authoritative timestamp."""
        return CommandReceipt(
            key=ctx.key,
            operation=operation,
            resource_id=resource_id,
            resource_version=version,
            committed_at=self._clock.now(),
        )
