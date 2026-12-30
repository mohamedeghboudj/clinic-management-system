"""Exercise the assembled desktop with real Tk panels and a disconnected transport."""

import gc
import tkinter as tk
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from clinic_management.bootstrap.desktop import factories
from clinic_management.desktop.contracts import Selection
from clinic_management.desktop.panels.billing import CashierPanel
from clinic_management.desktop.panels.scheduling import SchedulePanel
from clinic_management.desktop.shell import DesktopShell
from clinic_management.domain.access.enums import Role
from tests.support.m2_fixtures import make_clinic_b_principal, make_secretary_principal


@pytest.fixture
def desktop() -> Iterator[DesktopShell]:
    """Require every production factory and fail on swallowed Tk callback errors."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc):
            pytest.skip("Tk display unavailable")
        raise
    try:
        root.withdraw()
        errors = Mock()
        root.report_callback_exception = errors
        login, panels = factories()
        assert login and set(panels) == {"patients", "scheduling", "clinical", "billing"}
        shell = DesktopShell(root, Mock(), login=login, factories=panels, public={})
        shell._ready(Mock())
        assert shell.login is not None
        yield shell
        shell.clear()
        root.update_idletasks()
        errors.assert_not_called()
    finally:
        root.destroy()
        gc.collect()


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (Role.SECRETARY, {"patients", "scheduling", "billing"}),
        (Role.NURSE, {"patients", "scheduling"}),
        (Role.DOCTOR, {"scheduling", "clinical"}),
        (Role.MANAGER, {"billing"}),
        (Role.OWNER, {"billing"}),
    ],
)
def test_workspace_routes(desktop: DesktopShell, role: Role, expected: set[str]) -> None:
    """Mount every permitted panel and attempt navigation to every excluded route."""
    actor = replace(make_secretary_principal(), roles=frozenset({role}))
    desktop.activate(actor, Mock(clinic_id=actor.clinic_id, session=desktop.http))
    assert set(desktop.window.frames) == expected
    for area in sorted(expected):
        desktop.navigate(area)
        frame = desktop.window.frames[area]
        frame.update_idletasks()
        assert desktop.visible == area
        assert any(child.winfo_manager() for child in frame.winfo_children())
    for area in desktop.factories.keys() - expected:
        previous = desktop.visible
        desktop.navigate(area)
        assert desktop.visible == previous
    assert set(desktop.panels) == expected


def test_schedule_to_billing_and_relogin(desktop: DesktopShell) -> None:
    """Clear stale charges on patient switch and ignore an old clinic's late callbacks."""
    actor = make_secretary_principal()
    desktop.activate(actor, Mock(clinic_id=actor.clinic_id, session=desktop.http))
    first = desktop.host
    assert first
    first.select(Selection(uuid4(), uuid4(), uuid4(), (uuid4(),)))
    first.select(replace(first.current(), invoice_id=uuid4()))
    assert first.current().invoice_id and first.current().service_ids
    desktop.navigate("scheduling")
    schedule = desktop.panels["scheduling"]
    assert isinstance(schedule, SchedulePanel)
    visit = Selection(uuid4(), uuid4())
    schedule._publish(visit)
    desktop.navigate("billing")
    cashier = desktop.panels["billing"]
    assert isinstance(cashier, CashierPanel)
    assert cashier._selection == first.current() == visit
    other = make_clinic_b_principal()
    desktop.activate(other, Mock(clinic_id=other.clinic_id, session=desktop.http))
    first.select(visit)
    first.expire()
    assert not first.active and first.current() == Selection()
    assert desktop.host and desktop.host.session.principal == other
    assert desktop.host.current() == Selection()
    assert cashier._selection is None
