"""Tk widgets for the cashier panel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import partial
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING
from uuid import UUID

from clinic_management.desktop.panels._cashier_command import parse_amount
from clinic_management.desktop.panels._cashier_references import CashierInvoice
from clinic_management.desktop.presenters.billing import InvoicePresentation
from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod, SettlementStatus

if TYPE_CHECKING:
    from clinic_management.desktop.panels._cashier_references import PaymentReference
    from clinic_management.desktop.panels.billing import CashierPanel

_INVOICE_FIELDS = (
    ("number", "Invoice number"),
    ("status", "Invoice status"),
    ("due_on", "Due date"),
    ("total", "Total"),
    ("paid", "Paid"),
    ("outstanding", "Outstanding"),
    ("settlement", "Settlement"),
)
UNKNOWN = "Outcome unknown. The command may have committed. Check its original status."
_PAYMENT_UNKNOWN = "Payment outcome unknown. The charge may already exist. Check payment status."
_PAYMENT_HOLD = (
    "Payment paused. This invoice has payment activity. Check the approved ledger, then select "
    "Confirm ledger review before starting a separate payment."
)
# Draft starts at version 0. Issue advances it to 1, and only payments and reversals follow.
ISSUED_VERSION = 1


@dataclass(frozen=True, slots=True)
class CashierControls:
    """Determine the displayed actions and status from the current panel state."""

    closed: bool
    busy: bool
    denied: bool
    pending: str | None
    matching: bool
    held: bool
    can_draft: bool

    def enabled(self, ledger: CashierInvoice | None) -> set[str]:
        """Expose only actions available in the current state."""
        if self.closed:
            return set()
        if self.busy:
            return {"open", "load_visit"} if self.pending is None else {"open"}
        actions = {"open", "refresh"}
        if self.pending is not None:
            return actions | {"recover"} if self.matching else actions
        actions.add("load_visit")
        if self.denied:
            return actions
        if ledger is not None:
            return actions | invoice_actions(ledger, held=self.held)
        return actions | {"draft"} if self.can_draft else actions

    def status(self, message: str, ledger: CashierInvoice | None) -> str:
        """Distinguish active work, uncertain commands and required ledger review."""
        if self.closed or self.denied:
            return message
        if self.busy:
            return "Working…"
        if self.pending is not None:
            if not self.matching:
                return "Return to the original invoice or visit to reconcile the pending command."
            return _PAYMENT_UNKNOWN if self.pending == "pay" else UNKNOWN
        if self.held and ledger is not None and not ledger.payments:
            return "Payment paused. Ask an authorized ledger operator to check this invoice."
        return f"{message} {_PAYMENT_HOLD}".strip() if self.held else message


class CashierForm:
    """Lay out the cashier screen using the host's Tk scaling and ttk theme."""

    def __init__(self, parent: tk.Misc, panel: CashierPanel) -> None:
        """Build controls in keyboard traversal order inside the supplied parent."""
        self.frame = ttk.Frame(parent, padding="6p")
        self.frame.pack(fill="both", expand=True)
        self.frame.columnconfigure(0, weight=1)
        self.inputs: dict[str, tk.StringVar] = {}
        self.buttons: dict[str, ttk.Button] = {}
        self._references: dict[str, tk.StringVar] = {}
        self._invoice: dict[str, tk.StringVar] = {}
        self._payment_labels: dict[str, PaymentReference] = {}
        self._can_reverse = False
        self.status = tk.StringVar(master=self.frame)
        self._panel = panel
        actions: dict[str, Callable[[], None]] = {
            "open": self._open,
            "refresh": partial(panel.refresh, None),
            "load_visit": self._load_visit,
            "draft": self._draft,
            "issue": self._issue,
            "pay": self._pay,
            "recover": panel.recover,
            "review_ledger": panel.confirm_ledger_review,
            "reverse": self._reverse,
        }

        lookup = self._section("Open an invoice", 0)
        self._entry(lookup, 0, "invoice", "Invoice reference", width=38)
        self._button(lookup, 0, 2, "open", "Open", actions)
        self._button(lookup, 0, 3, "refresh", "Refresh", actions)

        self._visit_fields(actions)

        invoice = self._section("Invoice", 2)
        for index, (key, label) in enumerate(_INVOICE_FIELDS):
            row, group = divmod(index, 2)
            self._display_field(invoice, row, group * 2, key, label)
        self._entry(invoice, 4, "due", "Issue due date (YYYY-MM-DD)", width=14)
        self._button(invoice, 4, 2, "issue", "Issue invoice", actions)

        payment = self._section("Payment", 3)
        self._entry(payment, 0, "amount", "Amount (DZD)", width=16)
        ttk.Label(payment, text="Method").grid(row=0, column=2, sticky="e", padx="4p")
        self._choice(payment, 0, 3, "method", [item.value for item in PaymentMethod], width=17)
        self.inputs["method"].set(PaymentMethod.CASH.value)
        self._button(payment, 1, 1, "pay", "Pay", actions)
        self._button(payment, 1, 2, "recover", "Check payment status", actions, span=2)
        self._button(payment, 1, 2, "review_ledger", "Confirm ledger review", actions, span=2)

        reversal = self._section("Reverse a payment", 4)
        ttk.Label(reversal, text="Payment receipt").grid(row=0, column=0, sticky="w")
        self.inputs["receipt"] = tk.StringVar(master=self.frame)
        self.payment_receipts = self._choice(reversal, 0, 1, "receipt_display", [], width=57)
        self.payment_receipts.bind("<<ComboboxSelected>>", self._select_receipt)
        self._entry(reversal, 1, "reversal", "Amount (DZD)", width=16)
        self._entry(reversal, 1, "reason", "Reason", width=26, column=2)
        self._button(reversal, 0, 2, "reverse", "Reverse payment", actions, span=2)

        ttk.Label(self.frame, textvariable=self.status, wraplength="410p", justify="left").grid(
            row=5, column=0, sticky="ew", pady=("4p", "0p")
        )

    def _visit_fields(self, actions: dict[str, Callable[[], None]]) -> None:
        """Allow a cashier to load a finalized consultation with chosen service IDs."""
        visit = self._section("Selected visit", 1)
        value = self._references["patient"] = tk.StringVar(master=self.frame)
        ttk.Label(visit, text="Patient reference").grid(row=0, column=0, sticky="w")
        ttk.Label(visit, textvariable=value).grid(row=0, column=1, sticky="w")
        self._entry(visit, 1, "consultation_ref", "Finalized consultation", width=38)
        self._entry(visit, 2, "service_refs", "Service UUIDs, comma-separated", width=38)
        self._button(visit, 1, 2, "load_visit", "Load visit", actions)
        self._button(visit, 2, 2, "draft", "Create draft", actions)

    def _section(self, title: str, row: int) -> ttk.Labelframe:
        """Place a labeled group with a stretchable entry column."""
        section = ttk.Labelframe(self.frame, text=title, padding="3p")
        section.grid(row=row, column=0, sticky="ew", pady=("0p", "2p"))
        section.columnconfigure(1, weight=1)
        return section

    def _entry(
        self, parent: tk.Misc, row: int, key: str, label: str, *, width: int, column: int = 0
    ) -> None:
        """Build an editable field with a persistent external label."""
        ttk.Label(parent, text=label).grid(row=row, column=column, sticky="w", padx=("0p", "6p"))
        value = tk.StringVar(master=self.frame)
        self.inputs[key] = value
        ttk.Entry(parent, textvariable=value, width=width).grid(
            row=row, column=column + 1, sticky="w", pady="1p"
        )

    def _choice(
        self, parent: tk.Misc, row: int, column: int, key: str, values: list[str], *, width: int
    ) -> ttk.Combobox:
        """Place a keyboard-selectable field limited to its authorized choices."""
        value = tk.StringVar(master=self.frame)
        self.inputs[key] = value
        widget = ttk.Combobox(
            parent, textvariable=value, values=values, width=width, state="readonly"
        )
        widget.grid(row=row, column=column, sticky="w", pady="1p")
        return widget

    def _button(
        self,
        parent: tk.Misc,
        row: int,
        column: int,
        key: str,
        title: str,
        actions: dict[str, Callable[[], None]],
        *,
        span: int = 1,
    ) -> None:
        """Register a standard ttk button for a cashier action."""
        button = ttk.Button(parent, text=title, command=actions[key])
        button.grid(row=row, column=column, columnspan=span, sticky="w", padx="3p", pady="1p")
        self.buttons[key] = button

    def _display_field(self, parent: tk.Misc, row: int, column: int, key: str, label: str) -> None:
        """Place an invoice field with aligned financial values."""
        value = tk.StringVar(master=self.frame)
        self._invoice[key] = value
        ttk.Label(parent, text=label).grid(row=row, column=column, sticky="w", padx="4p")
        ttk.Label(parent, textvariable=value, anchor="e", width=20).grid(
            row=row, column=column + 1, sticky="ew", padx="4p"
        )

    def clear_inputs(self) -> None:
        """Discard cashier input when its selection or authorization is lost."""
        for name, value in self.inputs.items():
            value.set(PaymentMethod.CASH.value if name == "method" else "")

    def render(
        self,
        invoice: InvoicePresentation | None,
        *,
        patient: str,
        payments: tuple[PaymentReference, ...],
        enabled: set[str],
        message: str,
    ) -> None:
        """Render one snapshot of authorized data and permitted UI actions."""
        self._references["patient"].set(patient or "—")
        for key, value in self._invoice.items():
            value.set((getattr(invoice, key, None) or "—").replace("_", " "))
        for name, button in self.buttons.items():
            button.state(["!disabled" if name in enabled else "disabled"])
        self._can_reverse = "reverse" in enabled
        self._render_payments(payments)
        shown, hidden = (
            ("review_ledger", "recover")
            if "review_ledger" in enabled
            else (
                "recover",
                "review_ledger",
            )
        )
        self.buttons[hidden].grid_remove()
        self.buttons[shown].grid()
        self.status.set(message)

    def _render_payments(self, payments: tuple[PaymentReference, ...]) -> None:
        """Display the authorized ledger independently of the reversal grant."""
        self._payment_labels = {_payment_label(item): item for item in payments}
        labels = tuple(self._payment_labels)
        self.payment_receipts.configure(values=labels, state="readonly" if labels else "disabled")
        selected = self.inputs["receipt_display"]
        if selected.get() not in self._payment_labels:
            selected.set(labels[-1] if labels else "")
        self._select_receipt()

    def _select_receipt(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        """Keep the selected payment ID and its reversible amount aligned with the widget."""
        item = self._payment_labels.get(self.inputs["receipt_display"].get())
        self.inputs["receipt"].set(str(item.payment_id) if item else "")
        enabled = self._can_reverse and item is not None and item.remaining > 0
        self.buttons["reverse"].state(["!disabled" if enabled else "disabled"])

    def confirm(self, title: str, message: str) -> bool:
        """Ask the cashier to explicitly confirm the displayed financial action."""
        return messagebox.askyesno(title, message, default=messagebox.NO, parent=self.frame)

    def destroy(self) -> None:
        """Release widgets and Tcl variables on the thread that created them."""
        self.frame.destroy()
        self.inputs.clear()
        self._references.clear()
        self._invoice.clear()
        self._payment_labels.clear()
        self.buttons.clear()
        del self.payment_receipts
        del self.frame
        del self.status
        del self._panel

    def _open(self) -> None:
        """Read a known invoice reference from the form."""
        try:
            invoice_id = UUID(self.inputs["invoice"].get().strip())
            if not invoice_id.int:
                raise ValueError("Empty reference")
        except ValueError:
            self._panel.notice("Enter a valid invoice reference.")
            return
        self._panel.open_invoice(invoice_id)

    def _issue(self) -> None:
        """Validate and dispatch the due-date field."""
        text = self.inputs["due"].get().strip()
        try:
            due_on = date.fromisoformat(text)
            if due_on.isoformat() != text:
                raise ValueError("Noncanonical date")
        except ValueError:
            self._panel.notice("Enter a due date in YYYY-MM-DD format.")
            return
        self._panel.issue(due_on)

    def _visit_input(self) -> tuple[UUID | None, tuple[UUID, ...]]:
        """Parse the entered visit and chosen services as references only."""
        try:
            consultation = UUID(self.inputs["consultation_ref"].get().strip())
            services = tuple(
                UUID(value.strip()) for value in self.inputs["service_refs"].get().split(",")
            )
        except ValueError:
            return None, ()
        return consultation, services

    def _load_visit(self) -> None:
        """Request authorization for the entered finalized consultation."""
        self._panel.open_visit(*self._visit_input())

    def _draft(self) -> None:
        """Prevent edits in the reference fields from silently using the previous visit."""
        self._panel.draft(entered=self._visit_input())

    def _pay(self) -> None:
        """Read payment inputs before confirming the intent."""
        try:
            amount = parse_amount(self.inputs["amount"].get())
        except ValueError as error:
            self._panel.notice(str(error))
            return
        self._panel.pay(amount, self.inputs["method"].get())

    def _reverse(self) -> None:
        """Read separate reversal inputs before confirming the intent."""
        try:
            payment_id = UUID(self.inputs["receipt"].get())
            amount = parse_amount(self.inputs["reversal"].get())
        except ValueError:
            self._panel.notice("Select a receipt and enter a DZD amount with up to two decimals.")
            return
        self._panel.reverse(payment_id, amount, self.inputs["reason"].get())


def payable(invoice: InvoicePresentation) -> bool:
    """Use the server settlement projection to determine whether Pay is available."""
    return invoice.settlement in {SettlementStatus.UNPAID, SettlementStatus.PARTIAL}


def payment_held(ledger: CashierInvoice, reviewed_version: int | None) -> bool:
    """Require ledger review before payment on a revision with unreviewed activity."""
    invoice = ledger.invoice
    return (
        ledger.page.can_record
        and invoice.status == InvoiceStatus.ISSUED
        and payable(invoice)
        and (
            invoice.version > ISSUED_VERSION
            or invoice.settlement == SettlementStatus.PARTIAL
            or bool(ledger.payments)
        )
        and invoice.version != reviewed_version
    )


def invoice_actions(ledger: CashierInvoice, *, held: bool) -> set[str]:
    """Show the action appropriate to the authorized invoice state."""
    invoice, page = ledger.invoice, ledger.page
    if invoice.status == InvoiceStatus.DRAFT:
        return {"issue"} if page.can_issue else set()
    if invoice.status != InvoiceStatus.ISSUED:
        return set()
    actions: set[str] = set()
    if held and ledger.payments:
        actions.add("review_ledger")
    if not held and page.can_record and payable(invoice):
        actions.add("pay")
    if page.can_reverse and any(item.remaining > 0 for item in ledger.payments):
        actions.add("reverse")
    return actions


def ledger_review_message(invoice: InvoicePresentation) -> str:
    """Ask the cashier to attest to a completed review in the approved ledger."""
    return (
        f"Invoice {invoice.number or invoice.invoice_id}\n\n"
        "Check the payments in the approved ledger or ask an authorized ledger operator. "
        "If the earlier outcome is still uncertain, leave payment paused.\n\n"
        "Have you verified the earlier activity and resolved any uncertain payments "
        "for this invoice in the approved ledger?"
    )


def _payment_label(item: PaymentReference) -> str:
    """Identify the payment with amounts, method, receipt time and its complete reference."""
    return (
        f"{item.payment_id.hex[-8:]}  {item.amount:.2f} DZD  {item.remaining:.2f} left  "
        f"{item.method.value}  {item.received_at:%Y-%m-%d %H:%M %Z}  {item.payment_id}"
    )
