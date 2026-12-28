"""Executable examples for teams implementing desktop panels."""

from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from clinic_management.desktop.contracts import Host, LoginPort, Panel, Selection
from tests.support.desktop_host import FakeHost, FakeJobs, FakeLoginPort, synthetic_session


def test_panel_contract() -> None:
    """A fake panel can work with identifiers and close without Tk or a network."""
    host: Host = FakeHost()
    panel: Panel = Mock()
    selected = Selection(patient_id=uuid4())
    host.select(selected)
    panel.show(host.current())
    panel.refresh(None)
    panel.close()
    assert host.current() == selected
    host.expire()
    host.select(selected)
    assert host.current() == Selection()


def test_epochs() -> None:
    """Require verified clinic context on every activation."""
    port = FakeLoginPort()
    login: LoginPort = port
    one = synthetic_session()
    for _ in range(2):
        login.activate(one.principal, one.client)
    assert port.active and port.active.epoch == 2
    login.clear()
    with pytest.raises(ValueError):
        login.activate(replace(one.principal, clinic_id=uuid4()), one.client)
    assert port.active is None


def test_reordered_jobs() -> None:
    """Choose completion order and cancel both work and pending delivery."""
    jobs = FakeJobs()
    results: list[str] = []

    async def read(value: str) -> str:
        """Return a deterministic result."""
        return value

    async def fail() -> str:
        """Raise an error whose details must stay hidden."""
        raise ValueError("private")

    jobs.submit(lambda: read("first"), results.append, results.append)
    jobs.submit(lambda: read("second"), results.append, results.append)
    jobs.complete(1)
    jobs.complete()
    cancel = jobs.submit(fail, results.append, results.append)
    jobs.complete()
    cancel()
    jobs.submit(fail, results.append, results.append)()
    jobs.complete()
    jobs.submit(fail, results.append, results.append)
    jobs.complete()
    jobs.drain()
    assert results == ["second", "first", "UNAVAILABLE"]
