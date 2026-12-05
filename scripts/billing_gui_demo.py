"""Launch a local synthetic graphical billing demonstration."""

from __future__ import annotations

import asyncio
import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from tkinter import messagebox, ttk
from typing import cast
from uuid import UUID, uuid4

from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient
from clinic_management.desktop.presenters.billing import BillingPresenter
from clinic_management.desktop.views.billing import BillingView, BillingViewModel, BillingViewState
from clinic_management.domain.billing.enums import InvoiceStatus, SettlementStatus
from clinic_management.domain.shared.errors import DependencyUnavailableError, NotFoundError

INVOICE_ID = UUID(int=80)


@dataclass
class DemoState:
    """Mutable synthetic billing state for the local GUI demonstration."""

    total: Decimal = Decimal("1000.00")
    paid: Decimal = Decimal("0.00")
    version: int = 1
    payment_recorded: bool = False
    response_lost: bool = False
    recovery_available: bool = True


class DemoTransport:
    """Contract-compatible local transport with a simulated lost payment response."""

    def __init__(self, state: DemoState) -> None:
        """Bind the transport to synthetic in-memory state."""
        self.state = state
        self.receipts: dict[UUID, tuple[CommandReceipt, dict[str, object]]] = {}
        self.receipt: CommandReceipt | None = None

    async def request(  # noqa: C901
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Serve synthetic billing routes without opening a network connection."""
        del version
        if method == "POST" and path.endswith("/payments"):
            if not isinstance(body, dict) or key is None:
                raise ValueError("invalid synthetic payment")
            amount = body["amount"]
            if not isinstance(amount, dict):
                raise ValueError("invalid synthetic amount")
            value = Decimal(str(amount["amount"]))
            if key in self.receipts:
                existing, original = self.receipts[key]
                if body != original:
                    raise ValueError("changed synthetic command")
                return self._receipt_wire(existing)
            if not value.is_finite() or not 0 < value <= self.state.total - self.state.paid:
                raise ValueError("invalid synthetic payment amount")
            self.state.paid += value
            self.state.version += 1
            self.state.payment_recorded = True
            self.receipt = CommandReceipt(
                key=key,
                operation="BillingWorkflow.pay",
                resource_id=uuid4(),
                resource_version=self.state.version,
                committed_at=datetime.now(UTC),
            )
            self.receipts[key] = (self.receipt, body)
            if self.state.response_lost:
                self.state.response_lost = False
                raise DependencyUnavailableError(
                    code="RETRY_EXHAUSTED",
                    message_key="transport.retry.exhausted",
                )
            return self._receipt_wire(self.receipt)
        if method == "GET" and path.startswith("/commands/"):
            entry = self.receipts.get(UUID(path.rsplit("/", 1)[1]))
            if entry is None or not self.state.recovery_available:
                raise NotFoundError(code="NOT_FOUND", message_key="command.missing")
            return self._receipt_wire(entry[0])
        if method == "GET" and path.endswith("/balance"):
            return self._balance_wire()
        if method == "GET" and path.startswith("/invoices/"):
            return self._summary_wire()
        raise NotFoundError(code="NOT_FOUND", message_key="demo.route.missing")

    @staticmethod
    def _receipt_wire(receipt: CommandReceipt) -> dict[str, object]:
        """Serialize the synthetic payment receipt."""
        return {
            "key": str(receipt.key),
            "operation": receipt.operation,
            "resource_id": str(receipt.resource_id),
            "resource_version": receipt.resource_version,
            "committed_at": receipt.committed_at.isoformat(),
        }

    def _summary_wire(self) -> dict[str, object]:
        """Serialize the synthetic invoice summary."""
        return {
            "invoice_id": str(INVOICE_ID),
            "patient_id": str(UUID(int=20)),
            "number": "INV-2026-0000001",
            "status": InvoiceStatus.ISSUED.value,
            "total": {"amount": "1000.00", "currency": "DZD"},
            "outstanding": {
                "amount": format(self.state.total - self.state.paid, ".2f"),
                "currency": "DZD",
            },
            "due_on": "2026-12-03",
            "version": self.state.version,
        }

    def _balance_wire(self) -> dict[str, object]:
        """Serialize the synthetic balance projection."""
        outstanding = self.state.total - self.state.paid
        settlement = SettlementStatus.PARTIAL if self.state.paid else SettlementStatus.UNPAID
        if outstanding == Decimal("0.00"):
            settlement = SettlementStatus.PAID
        return {
            "invoice_id": str(INVOICE_ID),
            "total": {"amount": "1000.00", "currency": "DZD"},
            "net_paid": {"amount": format(self.state.paid, ".2f"), "currency": "DZD"},
            "outstanding": {"amount": format(outstanding, ".2f"), "currency": "DZD"},
            "settlement": settlement.value,
        }


class BillingDemoWindow:
    """Tkinter window demonstrating invoice, payment and recovery behavior."""

    def __init__(self, root: tk.Tk) -> None:
        """Build visible labels, inputs, buttons and recovery controls."""
        self.root = root
        self.state = DemoState(response_lost=True)
        self.transport = DemoTransport(self.state)
        self.view = BillingView(BillingClient(self.transport), BillingPresenter())
        self._build_widgets()
        self._run(self.view.load(INVOICE_ID))

    def _build_widgets(self) -> None:
        """Create the visible billing form and status regions."""
        self.root.title("Clinic Management — Billing")
        self.root.geometry("620x470")
        self.root.minsize(560, 420)
        outer = ttk.Frame(self.root, padding=18)
        outer.grid(sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        outer.columnconfigure(1, weight=1)
        ttk.Label(outer, text="Invoice details", font=("Segoe UI", 16, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )
        self.number = ttk.Label(outer, text="Invoice: loading…")
        self.number.grid(row=1, column=0, columnspan=2, sticky="w")
        self.status = ttk.Label(outer, text="Status: loading…")
        self.status.grid(row=2, column=0, columnspan=2, sticky="w")
        self.total = ttk.Label(outer, text="Total: —")
        self.total.grid(row=3, column=0, sticky="w", pady=(12, 0))
        self.paid = ttk.Label(outer, text="Paid: —")
        self.paid.grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.outstanding = ttk.Label(outer, text="Outstanding: —")
        self.outstanding.grid(row=4, column=1, sticky="w", pady=(8, 0))
        ttk.Separator(outer).grid(row=5, column=0, columnspan=2, sticky="ew", pady=14)
        ttk.Label(outer, text="Simulation scenario").grid(row=6, column=0, sticky="w")
        self.scenario = ttk.Combobox(
            outer,
            values=("Normal response", "Lost response (recovery required)"),
            state="readonly",
            width=28,
        )
        self.scenario.set("Lost response (recovery required)")
        self.scenario.bind("<<ComboboxSelected>>", self._scenario_changed)
        self.scenario.grid(row=6, column=1, sticky="w")
        ttk.Label(outer, text="Payment amount (DZD)").grid(row=7, column=0, sticky="w", pady=(8, 0))
        self.amount = ttk.Entry(outer, width=18)
        self.amount.insert(0, "400.00")
        self.amount.grid(row=7, column=1, sticky="w", pady=(8, 0))
        ttk.Label(outer, text="Payment method").grid(row=8, column=0, sticky="w", pady=8)
        self.method = ttk.Combobox(
            outer,
            values=("CASH", "CARD", "CHEQUE", "BANK_TRANSFER"),
            state="readonly",
        )
        self.method.set("CASH")
        self.method.grid(row=8, column=1, sticky="w", pady=8)
        self.pay_button = ttk.Button(outer, text="Record payment", command=self.record_payment)
        self.pay_button.grid(row=9, column=0, sticky="w", pady=8)
        self.recover_button = ttk.Button(
            outer,
            text="Recover lost response",
            command=self.recover_payment,
        )
        self.recover_button.grid(row=9, column=1, sticky="w", pady=8)
        self.receipt = ttk.Label(outer, text="Receipt: —", wraplength=560)
        self.receipt.grid(row=10, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.message = ttk.Label(outer, text="Ready", wraplength=560)
        self.message.grid(row=11, column=0, columnspan=2, sticky="w", pady=(12, 0))

    def _scenario_changed(self, _event: object) -> None:
        """Select the normal-response or lost-response synthetic path."""
        if self.state.payment_recorded:
            return
        self.state.response_lost = self.scenario.get() == "Lost response (recovery required)"
        self.message.configure(text=f"Scenario selected: {self.scenario.get()}")

    def record_payment(self) -> None:
        """Validate the visible amount and submit the synthetic payment."""
        try:
            value = Decimal(self.amount.get())
            if (
                not value.is_finite()
                or not 0 < value <= self.state.total - self.state.paid
                or value != value.quantize(Decimal("0.01"))
            ):
                raise ValueError
        except ArithmeticError, ValueError:
            self.message.configure(
                text="Enter a positive amount within the balance, with at most two decimal places."
            )
            return
        if (
            self.view.model.pending_payment_key is not None
            or self.view.model.state is not BillingViewState.READY
        ):
            self.message.configure(
                text="Payment outcome unknown. Use recovery; do not submit another payment."
            )
            return
        self.pay_button.configure(state="disabled")
        self.recover_button.configure(state="disabled")
        self._run(
            self.view.pay(
                INVOICE_ID,
                amount={"amount": format(value, ".2f"), "currency": "DZD"},
                method=self.method.get(),
                key=uuid4(),
                version=self.state.version,
            ),
            on_error=self._show_error,
        )

    def recover_payment(self) -> None:
        """Use the original payment key to resolve a lost response."""
        self.recover_button.configure(state="disabled")
        self.message.configure(text="Recovering payment outcome…")
        key = self.view.model.pending_payment_key
        if key is not None:
            self._run(self.view.recover(INVOICE_ID, key=key), on_error=self._show_error)

    def _run(self, operation: object, on_error: Callable[[Exception], None] | None = None) -> None:
        """Run one async facade/view action while keeping the demo event loop responsive."""
        async_operation = operation

        async def execute() -> None:
            """Await the operation and render its resulting state."""
            try:
                model = await cast("Awaitable[BillingViewModel]", async_operation)
            except Exception as exc:  # noqa: BLE001 -- demo renders a safe message
                if on_error:
                    on_error(exc)
                return
            self._render(model)

        asyncio.run(execute())

    def _render(self, model: BillingViewModel) -> None:
        """Render view-coordinator state into visible widgets."""
        if model.presentation:
            self._render_presentation(model)
        self._render_controls(model)
        self._render_receipt(model)
        self.message.configure(text=self._message_for(model))

    def _render_presentation(self, model: BillingViewModel) -> None:
        """Render the latest invoice totals and status."""
        if model.presentation is None:
            return
        self.number.configure(text=f"Invoice: {model.presentation.number or 'DRAFT'}")
        self.status.configure(text=f"Status: {model.presentation.status}")
        self.total.configure(text=f"Total: {model.presentation.total}")
        self.paid.configure(text=f"Paid: {model.presentation.paid}")
        self.outstanding.configure(text=f"Outstanding: {model.presentation.outstanding}")

    def _render_controls(self, model: BillingViewModel) -> None:
        """Enable only the controls allowed by the current payment state."""
        self.scenario.configure(state="disabled" if self.state.payment_recorded else "readonly")
        pending = model.pending_payment_key is not None
        payable = model.state is BillingViewState.READY and self.state.paid < self.state.total
        self.pay_button.configure(state="normal" if payable and not pending else "disabled")
        self.recover_button.configure(state="normal" if pending else "disabled")

    def _render_receipt(self, model: BillingViewModel) -> None:
        """Render a recovered or normally returned receipt."""
        receipt = model.recovery.receipt if model.recovery else None
        if (
            receipt is None
            and model.state is BillingViewState.READY
            and self.state.payment_recorded
        ):
            receipt = self.transport.receipt
        if receipt:
            self.receipt.configure(text=self._format_receipt(receipt))

    def _message_for(self, model: BillingViewModel) -> str:
        """Return the safe user-facing status for a rendered view model."""
        if model.state is BillingViewState.ERROR:
            return f"Error: {model.error_message_key}"
        if model.state is BillingViewState.RECOVERING:
            if model.error_message_key in {"payment.outcome.unknown", "payment.recovery.unknown"}:
                return "Payment may already have been recorded. Use Recover lost response."
            return f"Recovery: {model.error_message_key or 'pending'}"
        if model.state is BillingViewState.READY:
            return "Payment state refreshed."
        return "Ready"

    def _format_receipt(self, receipt: CommandReceipt) -> str:
        """Format the available command receipt as readable multiline text."""
        return (
            "Receipt\n"
            f"  Operation: {receipt.operation}\n"
            f"  Payment ID: {receipt.resource_id}\n"
            f"  Command key: {receipt.key}\n"
            f"  Invoice version: {receipt.resource_version}\n"
            f"  Committed: {receipt.committed_at.isoformat()}"
        )

    def _show_error(self, error: Exception) -> None:
        """Render a safe error without exposing exception details."""
        self.message.configure(text=f"Error: {getattr(error, 'message_key', 'demo.failure')}")
        messagebox.showwarning("Billing", self.message.cget("text"))


def main() -> None:
    """Launch the synthetic local billing window."""
    root = tk.Tk()
    BillingDemoWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
