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
    Failure,
    amount_text,
    recover_payment,
    relevant_hint,
    resolve,
    valid_draft_references,
)
from clinic_management.desktop.panels._cashier_form import (
    ISSUED_VERSION,
    UNKNOWN,
    CashierControls,
    CashierForm,
    ledger_review_message,
    payable,
    payment_held,
)
from clinic_management.desktop.presenters.billing import BillingPresenter, InvoicePresentation
from clinic_management.desktop.views.billing import BillingView, BillingViewModel, BillingViewState
from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod

if TYPE_CHECKING:
    # #65 owns this module. The published interface has no runtime role in this adapter.
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        Host,
        Panel,
        Selection,
    )

_EMPTY = "Select a visit with services to bill, or open a known invoice reference."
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
        self._locale: str = session.client.settings.locale
        self._view = BillingView(self._client, BillingPresenter())
        self._selection: Selection | None = None
        self._model = BillingViewModel(BillingViewState.LOADING)
        self._message = _EMPTY
        self._pending: CashierCommand | None = None
        self._command_selection: Selection | None = None
        self._receipts: dict[UUID, list[str]] = {}
        self._reviewed_payment_version: int | None = None
        self._job: object | None = None
        self._cancel: Callable[[], None] | None = None
        self._refresh_queued: bool | None = None
        self._confirming = False
        self._denied = False
        self._closed = False
        self._form = CashierForm(parent, self)
        self.show(host.current())

    def show(self, value: Selection) -> None:
        """Discard the old projection and load the newly selected invoice."""
        if not self._active() or self._selection == value:
            return
        self._stop_job()
        self._selection = value
        self._denied = False
        self._reviewed_payment_version = None
        self._form.clear_inputs()
        self._form.inputs["invoice"].set(str(value.invoice_id or ""))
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
        if self._job is not None:
            self._refresh_queued = bool(self._refresh_queued) or hint is None
        elif hint is None and self._matching_command():
            self.recover()
        elif invoice_id is not None:
            self._load()

    def draft(self, value: Selection | None = None) -> None:
        """Submit the selected visit references without client-supplied prices."""
        value = self._selection if value is None else value
        if value is None or value != self._selection or value.invoice_id is not None:
            return
        if not self._ready_to_write():
            return
        patient, consultation = value.patient_id, value.consultation_id
        services = value.service_ids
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
        invoice = self._writable_invoice(InvoiceStatus.DRAFT)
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
        invoice = self._writable_invoice(InvoiceStatus.ISSUED)
        if (
            invoice is None
            or not payable(invoice)
            or payment_held(invoice, self._reviewed_payment_version)
        ):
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
        invoice = self._writable_invoice(InvoiceStatus.ISSUED)
        if invoice is None or not payment_held(invoice, self._reviewed_payment_version):
            return
        if not self._confirm("Confirm ledger review", ledger_review_message(invoice), invoice):
            return
        self._reviewed_payment_version = invoice.version
        self._form.inputs["amount"].set("")
        self.notice("Ledger review confirmed. Enter and confirm a separate new payment if due.")

    def reverse(self, payment_id: UUID, amount: Decimal, reason: str) -> None:
        """Confirm a reversal against a receipt known to belong to this invoice."""
        invoice = self._writable_invoice(InvoiceStatus.ISSUED)
        if invoice is None:
            return
        invoice_id = UUID(invoice.invoice_id)
        reference = str(payment_id)
        reason = reason.strip()
        if not reason or not self._selected_receipt(invoice_id, reference):
            self.notice("Select a payment receipt for this invoice and enter a reason.")
            return
        try:
            value = amount_text(amount)
        except ValueError as error:
            self.notice(str(error))
            return
        if not self._confirm(
            "Confirm reversal",
            f"Reverse {value} DZD?\n\nReceipt {reference}\nReason: {reason}",
            invoice,
        ) or not self._selected_receipt(invoice_id, reference):
            return
        self._send(CashierCommand.reverse(self._client, invoice, payment_id, value, reason))

    def _selected_receipt(self, invoice_id: UUID, reference: str) -> bool:
        """Check the active receipt choice against the receipts known for this invoice."""
        receipts = self._receipts.get(invoice_id, ())
        return reference in receipts and self._form.inputs["receipt"].get() == reference

    def recover(self) -> None:
        """Check the retained key without submitting any replacement write."""
        command = self._pending
        if command is None or not self._current() or self._job or not self._matching_command():
            return
        if command.operation == "pay" and command.invoice_id is not None:
            self._submit(
                partial(
                    recover_payment,
                    self._client,
                    self._view,
                    command,
                    command.invoice_id,
                    self._locale,
                ),
                self._payment_recovered,
            )
        else:
            self._submit(partial(self._client.command_status, command.key), self._acknowledged)

    def render(self, model: BillingViewModel) -> None:
        """Render a safe projection with actions derived from the current state."""
        command = self._pending
        matching = self._matching_command()
        pending_key = command.key if command and command.operation == "pay" and matching else None
        self._model = replace(model, pending_payment_key=pending_key)
        value = self._selection
        invoice = model.presentation
        references = ("", "", "")
        if value is not None and not self._denied and (invoice or value.invoice_id is None):
            references = (
                invoice.patient_id if invoice else str(value.patient_id or ""),
                str(value.consultation_id or ""),
                ", ".join(map(str, value.service_ids)),
            )
        receipts = tuple(self._receipts.get(UUID(invoice.invoice_id), ())) if invoice else ()
        controls = CashierControls(
            closed=self._closed,
            busy=self._job is not None,
            denied=self._denied,
            pending=command.operation if command else None,
            matching=matching,
            held=invoice is not None and payment_held(invoice, self._reviewed_payment_version),
            can_draft=value is not None and value.invoice_id is None,
        )
        self._form.render(
            invoice,
            references=references,
            receipts=receipts,
            enabled=controls.enabled(invoice, receipts),
            message=controls.status(self._message),
        )

    def close(self) -> None:
        """Cancel local waits, release private state and destroy the form once."""
        if self._closed:
            return
        self._closed = True
        self._stop_job()
        self._pending = None
        self._command_selection = None
        self._selection = None
        self._receipts.clear()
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

    def _stop_job(self) -> None:
        """Invalidate completion before asking the host to cancel its local wait."""
        cancel, self._cancel = self._cancel, None
        self._job = None
        self._refresh_queued = None
        if cancel is not None:
            cancel()

    def _submit[T](
        self, work: Callable[[], Awaitable[T]], done: Callable[[T], None], *, sending: bool = False
    ) -> None:
        """Submit plain asynchronous work and gate both callbacks by job and session."""
        ticket = self._job = object()
        state = BillingViewState.LOADING
        if self._pending is not None:
            state = BillingViewState.SAVING if sending else BillingViewState.RECOVERING
        self.render(replace(self._model, state=state))

        def received(result: T | Failure) -> None:
            """Accept only the current job and drain one queued invalidation."""
            if not self._current() or self._job is not ticket:
                return
            self._job = self._cancel = None
            if isinstance(result, Failure):
                self._failed(result, sending=sending)
            else:
                done(result)
            if self._refresh_queued is not None and self._job is None and self._current():
                reconnect, self._refresh_queued = self._refresh_queued, None
                if reconnect:
                    self.refresh(None)
                else:
                    self._load()

        def failed(_code: str) -> None:
            """Report a worker failure without rendering transport details."""
            received(Failure.UNAVAILABLE)

        cancel: Callable[[], None] = self._host.jobs.submit(
            partial(resolve, work), received, failed
        )
        if self._job is ticket:
            self._cancel = cancel

    def _load(self) -> None:
        """Reload both authorized reads for the current selection."""
        value = self._selection
        if value is None or value.invoice_id is None:
            return
        self._refresh_queued = None
        self._submit(partial(self._view.read, value.invoice_id, locale=self._locale), self._loaded)

    def _loaded(self, invoice: InvoicePresentation) -> None:
        """Publish authorized data only if it matches the selected patient."""
        if not self._matches_patient(invoice):
            self._failed(Failure.DENIED)
            return
        if self._denied or self._message in {_EMPTY, _RELOAD}:
            self._message = ""
        self._denied = False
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
        self._refresh_queued = None
        self._submit(
            partial(self._view.read, invoice_id, locale=self._locale),
            partial(self._settled, receipt),
        )

    def _payment_recovered(self, result: tuple[CommandReceipt, InvoicePresentation] | None) -> None:
        """Keep Pay locked when the bounded recovery has no matching result."""
        if result is None:
            self._unknown()
        else:
            self._settled(*result)

    def _settled(self, receipt: CommandReceipt, invoice: InvoicePresentation) -> None:
        """Unlock writes only after matching receipt and current invoice are verified."""
        command, value = self._pending, self._selection
        if command is None or value is None:
            return
        if not self._matches_patient(invoice):
            self._failed(Failure.DENIED)
            return
        if invoice.version < receipt.resource_version:
            self._unknown()
            return
        self._pending, self._command_selection = None, None
        invoice_id = UUID(invoice.invoice_id)
        if command.operation == "pay":
            self._receipts.setdefault(invoice_id, []).append(str(receipt.resource_id))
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
        self._message = {
            "draft": "Draft created.",
            "issue": "Invoice issued.",
            "pay": f"Payment confirmed for {command.amount} DZD.",
            "reverse": "Payment reversal confirmed.",
        }[command.operation]
        self._loaded(invoice)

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
            self._message = _RELOAD
            self.render(BillingViewModel(BillingViewState.ERROR))

    def _deny(self) -> None:
        """Remove details and receipt choices when access can no longer be confirmed."""
        self._denied = True
        self._reviewed_payment_version = None
        if self._selection is not None and self._selection.invoice_id is not None:
            self._receipts.pop(self._selection.invoice_id, None)
        self._form.clear_inputs()
        self._message = f"{_DENIED} {UNKNOWN}" if self._pending else _DENIED
        self.render(BillingViewModel(BillingViewState.ERROR))

    def _unknown(self) -> None:
        """Hide stale financial values while preserving the original command."""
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
            self._denied or self._job or self._pending or self._confirming
        )

    def _writable_invoice(self, status: InvoiceStatus) -> InvoicePresentation | None:
        """Use the observed version from a ready invoice of the requested status."""
        invoice = self._model.presentation
        return invoice if self._ready_to_write() and invoice and invoice.status == status else None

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
