"""Verify mounted panel coordination, authorization boundaries and UI lifecycle."""

import asyncio
import gc
import tkinter as tk
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from aiohttp import ClientSession

from clinic_management.desktop.contracts import Selection
from clinic_management.desktop.runtime import DesktopJobs
from clinic_management.desktop.shell import PUBLIC, DesktopShell
from clinic_management.desktop.ui import Workspace, show_status
from clinic_management.domain.access.enums import Role
from tests.support.desktop_host import synthetic_session


def _shell(worker: Mock, login: Mock, feature: Mock) -> DesktopShell:
    """Mount a shell around deterministic worker callbacks."""
    with patch("clinic_management.desktop.shell.Workspace") as frame:
        frame.return_value.frames = {"clinical": Mock(), "scheduling": Mock()}
        return DesktopShell(
            Mock(),
            worker,
            login=login,
            factories={"clinical": feature, "scheduling": feature, "billing": feature},
            public={"SIGNING_KEY": "private"},
        )


@pytest.mark.parametrize(
    ("role", "areas"),
    [
        (Role.MANAGER, ["billing"]),
        (Role.OWNER, ["billing"]),
        (Role.SECRETARY, ["patients", "scheduling", "billing"]),
        (Role.NURSE, ["patients", "scheduling"]),
        (Role.DOCTOR, ["scheduling", "clinical"]),
    ],
)
def test_workspace_matches_demo_roles(role: Role, areas: list[str]) -> None:
    """Keep unsupported sections out of the menu even with all panels installed."""
    worker, feature = Mock(spec=DesktopJobs), Mock()
    shell = _shell(worker, Mock(), feature)
    shell.factories["patients"] = feature
    session = synthetic_session(role=role)
    shell.start()
    worker.submit.call_args.args[1](session.client.session)
    shell.activate(session.principal, session.client)
    signed_in = shell.window.signed_in
    assert isinstance(signed_in, Mock)
    assert signed_in.call_args.args[1] == areas
    shell.close()


def test_session_replacement_and_navigation() -> None:
    """Invalidate the old subscription before activation, even on repeated login."""
    worker, login, feature = Mock(spec=DesktopJobs), Mock(), Mock()
    panel = feature.return_value
    panel.can_leave = Mock(return_value=True)
    shell = _shell(worker, login, feature)
    one = synthetic_session()
    shell.start()
    shell.start()
    worker.submit.assert_called_once()
    worker.submit.call_args.args[1](one.client.session)
    assert set(login.call_args.args[-1]) == set(PUBLIC)
    shell.activate(one.principal, one.client)
    signed_in = shell.window.signed_in
    assert isinstance(signed_in, Mock)
    assert signed_in.call_args.args[1] == ["scheduling", "clinical"]
    host = shell.host
    assert host and host.session.epoch == 1
    listen, finished, failed = worker.submit.call_args.args
    with patch(
        "clinic_management.desktop.clients.visit.VisitClient.subscribe", new_callable=AsyncMock
    ) as sub:
        asyncio.run(listen())
        refresh = sub.call_args.args[1]
        refresh(None)
        panel.refresh.assert_called_once_with(None)
    _check_navigation(shell, panel)
    shell.activate(one.principal, one.client)
    assert shell.epoch == 2 and host.current() == Selection()
    host.select(Selection(patient_id=uuid4()))
    host.expire()
    refresh(None)
    failed("UNAUTHENTICATED")
    assert shell.host and shell.host.current() == Selection()
    finished(None)
    worker.submit.call_args.args[2]("UNAVAILABLE")
    assert not shell.online
    worker.submit.call_args.args[2]("UNAUTHENTICATED")
    assert not getattr(shell, "host", None)
    login.return_value.sign_out.assert_called_once()
    two = synthetic_session()
    shell.activate(two.principal, one.client)
    assert not getattr(shell, "host", None)
    shell.activate(two.principal, replace(two.client, session=one.client.session))
    assert int(shell.epoch) == 3
    shell.close()
    shell.close()
    shell.activate(one.principal, one.client)
    shell._ready(Mock(spec=ClientSession))
    worker.shutdown.assert_called_once()


def test_absent_panels_and_startup_failure() -> None:
    """A missing feature or failure must not expose a stale workspace."""
    worker = Mock(spec=DesktopJobs)
    with patch("clinic_management.desktop.shell.Workspace") as frame:
        shell = DesktopShell(Mock(), worker)
        shell.start()
        frame.return_value.status.assert_called()
        shell._startup_error("UNAVAILABLE")
        shell._select(Selection())
        shell._ready(Mock())
        one = synthetic_session(role=Role.NURSE)
        shell.http = one.client.session
        shell.activate(one.principal, one.client)
        assert not shell.visible
        shell.close()


def test_adaptive_chrome_without_display() -> None:
    """Exercise page transitions, menus, status updates and safe diagnostics on Linux too."""
    root = Mock()
    with (
        patch("clinic_management.desktop.ui.ttk") as ttk,
        patch("clinic_management.desktop.ui.tk") as toolkit,
    ):

        class Label:
            """Represent a persistent named status widget."""

            def __init__(self, *_args: object, **_kwargs: object) -> None:
                """Expose the widget operations used in this test."""
                self.configure = Mock()
                self.grid = Mock()
                self.pack = Mock()

        ttk.Label = Label
        parent = Mock()
        parent.children = {}
        status = show_status(parent, "ready", kind="info")
        parent.children["clinic_status"] = status
        assert show_status(parent, "retry", kind="warning") is status
        ttk.Frame.return_value.children = {}
        navigation = Mock()
        view = Workspace(root, Mock(), navigation)
        view.signed_in(synthetic_session(), ["clinical"])
        view.resize(Mock(width=850))
        view.resize(Mock(width=1200))
        view.reveal("clinical", Selection(), focus=True)
        view.reveal("clinical", Selection(patient_id=uuid4()), focus=False)
        view.help()
        copy = ttk.Button.call_args_list[-2].kwargs["command"]
        copy()
        root.clipboard_append.assert_called_once_with(view.reference)
        toolkit.Toplevel.return_value.bind.call_args.args[1](None)
        view.signed_out()
        assert not view.frames


def test_real_tk_shell() -> None:
    """Smoke test focus, container teardown and Tk layout when a display is available."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc):
            pytest.skip("Tk display unavailable")
        raise
    try:
        root.withdraw()
        view = Workspace(root, Mock(), Mock())
        view.signed_in(synthetic_session(), ["clinical", "scheduling"])
        view.reveal("clinical", Selection(), focus=True)
        view.status("Loading")
        root.update_idletasks()
        view.signed_out()
    finally:
        root.destroy()
        gc.collect()


def _check_navigation(shell: DesktopShell, panel: Mock) -> None:
    """Keep the old context until the visible panel agrees to navigate."""
    host = shell.host
    assert host
    first = Selection(patient_id=uuid4())
    host.select(first)
    host.select(first)
    assert host.current() == first
    panel.can_leave.return_value = False
    host.select(Selection(patient_id=uuid4()))
    shell.navigate("clinical")
    assert str(shell.visible) == "scheduling" and host.current() == first
    panel.can_leave.return_value = True
    shell.navigate("clinical")
    shell.navigate("clinical")
    shell.navigate("billing")
    assert shell.visible == "clinical"
