"""Sprint 3 cashier adapter for M1's shared desktop host."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient
from clinic_management.desktop.panels._cashier_command import (
    CashierCommand,
    CashierWork,
    Failure,
    amount_text,
    relevant_hint,
    valid_draft_references,
)
from clinic_management.desktop.panels._cashier_form import (
    ISSUED_VERSION,
    UNKNOWN,
    CashierControls,
    CashierForm,
    invoice_actions,
    ledger_review_message,
    payment_held,
)
from clinic_management.desktop.panels._cashier_references import (
    CashierInvoice,
    bind_references,
    read_invoice,
    read_visit,
)
from clinic_management.desktop.presenters.billing import BillingPresenter, InvoicePresentation
from clinic_management.desktop.views.billing import BillingView, BillingViewModel, BillingViewState
from clinic_management.domain.billing.enums import PaymentMethod

if TYPE_CHECKING:
    # #65 owns this module. The published interface has no runtime role in this adapter.
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        Host,
        Panel,
        Selection,
    )


_EMPTY = "Select a visit with services to bill, load a finalized consultation, or open an invoice."
_DENIED = "Billing details are unavailable for this selection."
_RELOAD = "Could not load current billing details. Refresh to try again."


def mount(parent: tk.Misc, host: Host) -> Panel:
    """Create the cashier adapter inside the shell's panel container."""
    return CashierPanel(parent, host)


class CashierPanel:
    """Keep UI state and in-flight command identity on the Tk thread."""

    def __init__(self, parent: tk.Misc, host: Host) -> None:
        """Bind a panel to one authenticated host epoch."""
        self._host = host
        session = host.session
        self._scope = (session.epoch, session.principal)
        self._client = BillingClient(session.client)
        self._references = bind_references(session.client)
        self._locale: str = session.client.settings.locale
        self._view = BillingView(self._client, BillingPresenter())
        self._selection: Selection | None = None
        self._model = BillingViewModel(BillingViewState.LOADING)
        self._message = _EMPTY
        self._pending: CashierCommand | None = None
        self._command_selection: Selection | None = None
        self._ledger: CashierInvoice | None = None
        self._reviewed_payment_version: int | None = None
        self._work = CashierWork(
            host.jobs,
            self._current,
            lambda reconnect: self.refresh(None) if reconnect else self._load(),
        )
        self._confirming = False
        self._denied = False
        self._closed = False
        self._form = CashierForm(parent, self)
        self.show(host.current())

    def show(self, value: Selection) -> None:
        """Discard the old projection and load the newly selected invoice."""
        if not self._active() or self._selection == value:
            return
        self._work.stop()
        self._selection = value
        self._denied = False
        self._ledger = None
        self._reviewed_payment_version = None
        self._form.clear_inputs()
        self._form.inputs["invoice"].set(str(value.invoice_id or ""))
        self._form.inputs["consultation_ref"].set(str(value.consultation_id or ""))
        self._form.inputs["service_refs"].set(", ".join(map(str, value.service_ids)))
        self._message = _EMPTY
        self._model = BillingViewModel(BillingViewState.READY, invoice_id=value.invoice_id)
        if value.invoice_id is None:
            self.render(self._model)
        else:
            self._load()

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refetch on relevant authorized hints and reconcile on reconnect."""
        if not self._current() or self._selection is None:
            return
        invoice_id = self._selection.invoice_id
        if hint is not None and not relevant_hint(hint, invoice_id):
            return
        if self._work.busy:
            self._work.refresh_queued = bool(self._work.refresh_queued) or hint is None
        elif hint is None and self._matching_command():
            self.recover()
        elif invoice_id is not None:
            self._load()

    def draft(
        self,
        value: Selection | None = None,
        *,
        entered: tuple[UUID | None, tuple[UUID, ...]] | None = None,
    ) -> None:
        """Submit the selected visit references without client-supplied prices."""
        value = self._selection if value is None else value
        if value is None or value != self._selection or value.invoice_id is not None:
            return
        if not self._ready_to_write() or self._references is None:
            return
        patient, consultation = value.patient_id, value.consultation_id
        services = value.service_ids
        if entered is not None and entered != (consultation, services):
            self.notice("Load the finalized consultation and service references before drafting.")
            return
        if (
            not isinstance(patient, UUID)
            or not isinstance(consultation, UUID)
            or not valid_draft_references((patient, consultation), services)
        ):
            self.notice("Select a patient, consultation and distinct service references.")
            return
        self._send(CashierCommand.draft(self._client, patient, consultation, services))

    def issue(self, due_on: date) -> None:
        """Issue a draft using the version observed in the authorized projection."""
        invoice = self._writable_invoice("issue")
        if invoice is None:
            return
        if not self._confirm(
            "Confirm issue",
            f"Issue this {invoice.total} invoice due {due_on.isoformat()}?",
            invoice,
        ):
            return
        self._send(CashierCommand.issue(self._client, invoice, due_on))

    def pay(self, amount: Decimal, method: str) -> None:
        """Confirm the exact amount and capture a new payment intent once."""
        invoice = self._writable_invoice("pay")
        if invoice is None:
            return
        try:
            value = amount_text(amount)
            method = PaymentMethod(method).value
        except ValueError:
            self.notice("Enter a positive DZD amount and select a supported method.")
            return
        intent = "a separate new payment" if invoice.version > ISSUED_VERSION else "a payment"
        if not self._confirm("Confirm payment", f"Record {intent} of {value} DZD?", invoice):
            return
        self._send(CashierCommand.pay(self._client, invoice, value, method))

    def confirm_ledger_review(self) -> None:
        """Require a cashier to verify prior activity in the approved ledger before paying."""
        invoice = self._writable_invoice("review_ledger")
        if invoice is None:
            return
        if not self._confirm("Confirm ledger review", ledger_review_message(invoice), invoice):
            return
        self._reviewed_payment_version = invoice.version
        self._form.inputs["amount"].set("")
        self.notice("Ledger review confirmed. Enter and confirm a separate new payment if due.")

    def reverse(self, payment_id: UUID, amount: Decimal, reason: str) -> None:
        """Confirm a reversal against a receipt known to belong to this invoice."""
        invoice = self._writable_invoice("reverse")
        if invoice is None or self._ledger is None:
            return
        reference = str(payment_id)
        reason = reason.strip()
        payment = self._ledger.payment(reference)
        if not reason or payment is None or reference != self._form.inputs["receipt"].get():
            self.notice("Select a payment receipt for this invoice and enter a reason.")
            return
        try:
            value = amount_text(amount)
        except ValueError as error:
            self.notice(str(error))
            return
        if amount > payment.remaining:
            self.notice(
                f"Reversal rejected. The payment has {payment.remaining:.2f} DZD remaining."
            )
            return
        if (
            not self._confirm(
                "Confirm reversal",
                f"Reverse {value} DZD?\n\nReceipt {reference}\nReason: {reason}",
                invoice,
            )
            or reference != self._form.inputs["receipt"].get()
        ):
            return
        self._send(CashierCommand.reverse(self._client, invoice, payment_id, value, reason))

    def recover(self) -> None:
        """Check the retained key without submitting any replacement write."""
        command = self._pending
        if (
            command is None
            or not self._current()
            or self._work.busy
            or not self._matching_command()
        ):
            return
        self._submit(partial(self._client.command_status, command.key), self._acknowledged)

    def render(self, model: BillingViewModel) -> None:
        """Render a safe projection with actions derived from the current state."""
        command = self._pending
        matching = self._matching_command()
        pending_key = command.key if command and command.operation == "pay" and matching else None
        self._model = replace(model, pending_payment_key=pending_key)
        value = self._selection
        invoice = model.presentation
        patient = ""
        if value is not None and not self._denied and (invoice or value.invoice_id is None):
            patient = invoice.patient_id if invoice else str(value.patient_id or "")
        ledger = self._ledger if invoice else None
        controls = CashierControls(
            closed=self._closed,
            busy=self._work.busy,
            denied=self._denied,
            pending=command.operation if command else None,
            matching=matching,
            held=ledger is not None and payment_held(ledger, self._reviewed_payment_version),
            can_draft=self._references is not None
            and value is not None
            and value.invoice_id is None,
        )
        self._form.render(
            invoice,
            patient=patient,
            payments=ledger.payments if ledger else (),
            enabled=controls.enabled(ledger),
            message=controls.status(self._message, ledger),
        )

    def close(self) -> None:
        """Cancel local waits, release private state and destroy the form once."""
        if self._closed:
            return
        self._closed = True
        self._work.stop()
        self._pending = None
        self._command_selection = None
        self._selection = None
        self._ledger = None
        self._reviewed_payment_version = None
        self._message = ""
        self._form.clear_inputs()
        self.render(BillingViewModel(BillingViewState.ERROR))
        self._form.destroy()

    def _active(self) -> bool:
        """Invalidate a panel when its authenticated host epoch or principal changes."""
        if self._closed:
            return False
        session = self._host.session
        if (session.epoch, session.principal) != self._scope:
            self.close()
            return False
        return True

    def _current(self) -> bool:
        """Reject actions for a selection the host has already replaced."""
        return self._active() and bool(self._selection == self._host.current())

    def _submit[T](
        self, work: Callable[[], Awaitable[T]], done: Callable[[T], None], *, sending: bool = False
    ) -> None:
        """Start a guarded job with the current cashier status."""
        state = BillingViewState.LOADING
        if self._pending is not None:
            state = BillingViewState.SAVING if sending else BillingViewState.RECOVERING
        self._work.submit(
            work,
            done,
            partial(self._failed, sending=sending),
            partial(self.render, replace(self._model, state=state)),
        )

    def _load(self) -> None:
        """Reload both authorized reads for the current selection."""
        value = self._selection
        if value is None or value.invoice_id is None:
            return
        self._work.refresh_queued = None
        self._submit(self._read(value.invoice_id), self._loaded)

    def _read(self, invoice_id: UUID) -> Callable[[], Awaitable[CashierInvoice]]:
        """Bind one invoice ID to an authorized worker read."""
        return partial(read_invoice, self._view, self._references, invoice_id, self._locale)

    def _loaded(self, ledger: CashierInvoice) -> None:
        """Publish authorized data only if it matches the selected patient."""
        invoice = ledger.invoice
        if not self._matches_patient(invoice):
            self._failed(Failure.DENIED)
            return
        if self._denied or self._message in {_EMPTY, _RELOAD}:
            self._message = ""
        self._denied = False
        self._ledger = ledger
        self.render(BillingViewModel(BillingViewState.READY, UUID(invoice.invoice_id), invoice))

    def _send(self, command: CashierCommand) -> None:
        """Mark the intent pending before the host can run the write."""
        self._pending, self._command_selection = command, self._selection
        self._submit(command.receipt, self._acknowledged, sending=True)

    def _acknowledged(self, receipt: CommandReceipt | None) -> None:
        """Verify the receipt and fetch its invoice before unlocking writes."""
        command = self._pending
        if command is None or receipt is None or not command.matches(receipt):
            self._unknown()
            return
        invoice_id = command.invoice_id or receipt.resource_id
        self._work.refresh_queued = None
        self._submit(self._read(invoice_id), partial(self._settled, receipt))

    def _settled(self, receipt: CommandReceipt, ledger: CashierInvoice) -> None:
        """Unlock writes only after matching receipt and current invoice are verified."""
        command, value = self._pending, self._selection
        if command is None or value is None:
            return
        invoice = ledger.invoice
        if not self._matches_patient(invoice):
            self._failed(Failure.DENIED)
            return
        if invoice.version < receipt.resource_version or (
            command.operation == "pay" and ledger.payment(str(receipt.resource_id)) is None
        ):
            self._unknown()
            return
        self._pending, self._command_selection = None, None
        invoice_id = UUID(invoice.invoice_id)
        if command.operation == "pay":
            self._reviewed_payment_version = receipt.resource_version
            self._form.inputs["amount"].set("")
        elif command.operation == "reverse":
            if self._reviewed_payment_version == command.version:
                self._reviewed_payment_version = receipt.resource_version
            self._form.inputs["reversal"].set("")
            self._form.inputs["reason"].set("")
        elif command.operation == "draft":
            self._selection = replace(value, invoice_id=invoice_id)
            self._form.inputs["invoice"].set(str(invoice_id))
            self._host.select(self._selection)
        self._message = command.success_message()
        self._loaded(ledger)

    def _failed(self, failure: Failure, *, sending: bool = False) -> None:
        """Apply server denials, conflicts and unresolved outcomes safely."""
        if failure is Failure.EXPIRED:
            self.close()
            self._host.expire()
            return
        if sending and failure not in {Failure.UNAVAILABLE, Failure.DENIED_UNRESOLVED}:
            self._pending, self._command_selection = None, None
        if failure in {Failure.DENIED, Failure.DENIED_UNRESOLVED}:
            self._deny()
        elif failure is Failure.CONFLICT and sending:
            self.notice("The invoice changed. Review the refreshed balance before trying again.")
            self._load()
        elif failure is Failure.INVALID and sending:
            self._model = replace(self._model, state=BillingViewState.READY)
            self.notice("The server rejected the command. Check the details, amount and balance.")
        elif self._pending is not None:
            self._unknown()
        else:
            self._ledger = None
            self._message = _RELOAD
            self.render(BillingViewModel(BillingViewState.ERROR))

    def _deny(self) -> None:
        """Remove details and receipt choices when access can no longer be confirmed."""
        self._denied = True
        self._reviewed_payment_version = None
        self._ledger = None
        self._form.clear_inputs()
        self._message = f"{_DENIED} {UNKNOWN}" if self._pending else _DENIED
        self.render(BillingViewModel(BillingViewState.ERROR))

    def _unknown(self) -> None:
        """Hide stale financial values while preserving the original command."""
        self._ledger = None
        self.render(BillingViewModel(BillingViewState.RECOVERING))

    def _matches_patient(self, invoice: InvoicePresentation) -> bool:
        """Keep an explicitly selected patient's invoice scoped to that reference."""
        value = self._selection
        return value is not None and value.patient_id in (None, UUID(invoice.patient_id))

    def _matching_command(self) -> bool:
        """Find the original context without forgetting the command on navigation."""
        pending, value = self._pending, self._selection
        if pending is None or value is None:
            return False
        return (
            bool(value == self._command_selection)
            if pending.invoice_id is None
            else (pending.invoice_id == value.invoice_id)
        )

    def _ready_to_write(self) -> bool:
        """Require an idle authorized context with no unresolved command."""
        return self._current() and not (
            self._denied or self._work.busy or self._pending or self._confirming
        )

    def _writable_invoice(self, action: str) -> InvoicePresentation | None:
        """Enforce the same invoice revision, grant and hold for direct command calls."""
        ledger = self._ledger
        if not self._ready_to_write() or ledger is None:
            return None
        held = payment_held(ledger, self._reviewed_payment_version)
        if self._model.presentation is ledger.invoice and action in invoice_actions(
            ledger, held=held
        ):
            return ledger.invoice
        return None

    def _confirm(self, title: str, text: str, invoice: InvoicePresentation) -> bool:
        """Guard against changes made while Tk's modal dialog processes events."""
        selection = self._selection
        self._confirming = True
        try:
            accepted = self._form.confirm(title, text)
        finally:
            self._confirming = False
        if not accepted or not self._ready_to_write() or selection != self._selection:
            return False
        return self._model.presentation is invoice

    def notice(self, message: str) -> None:
        """Keep form input while showing a safe correction or instruction."""
        if not self._current():
            return
        self._message = message
        self.render(self._model)

    def open_invoice(self, invoice_id: UUID) -> None:
        """Open a known invoice reference using a scoped read."""
        if not self._current() or self._selection is None:
            return
        value = self._selection
        if invoice_id == value.invoice_id:
            self.refresh(None)
        else:
            self._host.select(type(value)(invoice_id=invoice_id))

    def open_visit(self, consultation: UUID | None, services: tuple[UUID, ...]) -> None:
        """Resolve a finalized visit for this workstation before allowing a draft."""
        value = self._selection
        if not self._current() or value is None or self._pending or self._confirming:
            return
        empty = type(value)()
        self._host.select(empty)
        if self._selection != empty or not self._current():
            return
        self._work.stop()
        self._denied = False
        if consultation is None or not valid_draft_references((consultation,), services):
            self.notice("Enter a finalized consultation reference and distinct service UUIDs.")
        elif self._references is None:
            self.notice(_RELOAD)
        else:
            self._submit(
                partial(read_visit, self._references, empty, consultation, services),
                self._host.select,
            )
