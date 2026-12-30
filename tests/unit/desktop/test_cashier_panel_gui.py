"""Real Tk geometry, traversal and keyboard activation with synthetic billing."""

import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk

import pytest

from tests.support.billing_fixtures import CONSULTATION_ID
from tests.unit.application.test_billing_workflow import principal
from tests.unit.desktop.cashier_support import (
    DUE,
    SERVICES,
    Host,
    Selection,
    Session,
    Transport,
    mount_cashier,
)


def _activate(root: tk.Tk, button: ttk.Button) -> None:
    """Focus and activate a ttk button using its native space-key binding."""
    button.focus_set()
    root.update()
    assert root.focus_get() is button
    button.event_generate("<KeyPress-space>")
    button.event_generate("<KeyRelease-space>")


@pytest.mark.parametrize("scale", [100, 125, 150])
def test_real_tk_scaling_and_keyboard(scale: int) -> None:
    """Isolate each real Tk interpreter from the other tests and their worker threads."""
    result = subprocess.run(  # noqa: S603 -- fixed local test module and synthetic case
        [sys.executable, "-m", "tests.unit.desktop.test_cashier_panel_gui", str(scale)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 77:
        pytest.skip("Requires a real Tk display")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not result.stderr
    print(result.stdout, end="")


def _exercise(scale: int) -> None:
    """Fit the real form in a 1366×768 window and exercise its keyboard bindings."""
    try:
        root = tk.Tk()
    except tk.TclError as error:
        if "no display name" in str(error) or "couldn't connect to display" in str(error):
            raise SystemExit(77) from error
        raise
    confirmations: list[str] = []

    def confirm(_title: str, message: str, **_: object) -> bool:
        """Accept the explicit confirmation and verify its exact amount later."""
        confirmations.append(message)
        return True

    transport = Transport()
    host = Host(Session(principal(), transport.client()), Selection())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(messagebox, "askyesno", confirm)
        try:
            _exercise_window(root, host, transport, confirmations, scale)
        finally:
            host.sign_out()
            root.destroy()


def _exercise_window(
    root: tk.Tk, host: Host, transport: Transport, confirmations: list[str], scale: int
) -> None:
    """Drive draft, issue, payment and status lookup via real ttk keyboard events."""
    root.geometry("1366x768")
    root.tk.call("tk", "scaling", (96 / 72) * (scale / 100))
    panel = mount_cashier(root, host)
    form = panel._form
    root.update()
    size = (form.frame.winfo_reqwidth(), form.frame.winfo_reqheight())
    assert size[0] <= 1366 and size[1] <= 768, f"Initial form size at {scale}%: {size}"
    root.focus_force()
    form.inputs["consultation_ref"].set(str(CONSULTATION_ID))
    form.inputs["service_refs"].set(", ".join(map(str, SERVICES)))
    _activate(root, form.buttons["load_visit"])
    host.jobs.drain()
    assert host.current().consultation_id == CONSULTATION_ID and not transport.state.invoices
    draft = form.buttons["draft"]
    assert draft.tk_focusNext() is not draft
    _activate(root, draft)
    host.jobs.drain()
    assert panel._model.presentation and panel._model.presentation.status == "DRAFT"
    form.inputs["due"].set(DUE)
    _activate(root, form.buttons["issue"])
    host.jobs.drain()
    form.inputs["amount"].set("400.00")
    transport.payment_loss = 0
    _activate(root, form.buttons["pay"])
    host.jobs.drain()
    assert "outcome unknown" in form.status.get()
    _verify_recovery_layout(root, form.frame, scale)
    _activate(root, form.buttons["recover"])
    host.jobs.drain()
    assert confirmations == [
        f"Issue this 1,000.00 DZD invoice due {DUE}?",
        "Record a payment of 400.00 DZD?",
    ]
    assert panel._model.presentation and panel._model.presentation.outstanding == "600.00 DZD"
    reference = host.current().invoice_id
    host.sign_out()
    reopened = Host(Session(principal(), transport.client()), Selection(invoice_id=reference))
    try:
        fresh = mount_cashier(root, reopened)
        reopened.jobs.drain()
        form = fresh._form
        assert form.buttons["pay"].instate(["disabled"])
        assert "approved ledger" in form.status.get()
        _verify_recovery_layout(root, form.frame, scale)
        _activate(root, form.buttons["review_ledger"])
        assert form.buttons["pay"].instate(["!disabled"])
        assert "approved ledger" in confirmations[-1]
        assert len(transport.state.payments) == 1
    finally:
        reopened.sign_out()


def _verify_recovery_layout(root: tk.Tk, frame: ttk.Frame, scale: int) -> None:
    """Measure the rendered form with the payment hold message visible."""
    root.update_idletasks()
    width, height = frame.winfo_reqwidth(), frame.winfo_reqheight()
    print(f"Tk scale {scale}%: {width}x{height} with payment paused")
    assert width <= 1366 and height <= 768


if __name__ == "__main__":
    _exercise(int(sys.argv[1]))
