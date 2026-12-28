"""Exercise real worker lifetime and deterministic selection races."""

import asyncio
import gc
import json
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from aiohttp import WSServerHandshakeError

from clinic_management.config.preferences import (
    DesktopPreferences,
    load_preferences,
    preferences_path,
    save_preferences,
)
from clinic_management.desktop.context import ScopedJobs, transition
from clinic_management.desktop.contracts import Selection
from clinic_management.desktop.runtime import DesktopJobs
from clinic_management.domain.shared.errors import AuthenticationError, PermissionDeniedError
from tests.support.desktop_host import FakeJobs


def test_window_preferences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing and corrupt state cannot block startup or inject unrelated fields."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = preferences_path()
    assert load_preferences(path) == DesktopPreferences()
    value = DesktopPreferences(window_size=(770, 560))
    save_preferences(value, path)
    assert load_preferences(path) == value
    previous = path.read_bytes()
    expected = json.loads(previous)
    assert set(expected) == {"version", "window_size", "theme", "locale"}
    for key, item in [
        ("token", "x"),
        ("window_size", [1, False]),
        ("window_size", "bad"),
        ("window_size", [0, 99]),
        ("theme", "other"),
        ("locale", "xx"),
        ("version", True),
        ("version", 2),
    ]:
        path.write_text(json.dumps({**expected, key: item}), encoding="utf-8")
        assert load_preferences(path) == DesktopPreferences()
    for corrupt in (b"[", b"x" * 5000, b"[]"):
        path.write_bytes(corrupt)
        assert load_preferences(path) == DesktopPreferences()
    path.write_bytes(previous)
    with patch("os.replace", side_effect=OSError), pytest.raises(OSError):
        save_preferences(DesktopPreferences(), path)
    assert path.read_bytes() == previous and list(path.parent.iterdir()) == [path]
    with (
        patch(
            "clinic_management.config.preferences.NamedTemporaryFile", side_effect=PermissionError
        ),
        pytest.raises(PermissionError),
    ):
        save_preferences(value, path)
    assert path.read_bytes() == previous


def test_selection_context() -> None:
    """Reject incomplete paths and remove downstream IDs when parent IDs change."""
    patient, appointment, consultation, service, invoice = (uuid4() for _ in range(5))
    selected = Selection(patient, appointment, consultation, (service,), invoice)
    assert transition(Selection(), selected) == selected
    other = uuid4()
    assert transition(selected, replace(selected, patient_id=other)) == Selection(other)
    assert transition(selected, replace(selected, appointment_id=other)) == Selection(
        patient, other
    )
    assert transition(selected, replace(selected, consultation_id=other)) == Selection(
        patient, appointment, other
    )
    assert transition(selected, replace(selected, service_ids=(other,))).invoice_id is None
    assert transition(selected, Selection()) == Selection()
    assert transition(Selection(), Selection(invoice_id=invoice)).invoice_id == invoice
    for bad in (
        Selection(appointment_id=appointment),
        Selection(service_ids=(service,)),
        replace(selected, service_ids=(service, service)),
        Selection(patient_id=type(patient)(int=0)),
    ):
        with pytest.raises(ValueError):
            transition(Selection(), bad)


def test_old_callbacks_and_posts_are_dropped() -> None:
    """Navigation invalidates worker results even between network completion and Tk dispatch."""
    jobs = FakeJobs()
    scope = ScopedJobs(jobs)
    seen: list[str] = []

    async def fetch() -> str:
        """Simulate a presenter posting and returning separately."""
        scope.post(lambda: seen.append("render"))
        return "response"

    for _ in range(2):
        scope.submit(fetch, seen.append, seen.append)
        jobs.complete()
        scope.reset()
        jobs.drain()
    assert not seen
    scope.submit(fetch, seen.append, seen.append)
    jobs.complete()
    jobs.drain()
    assert seen == ["render", "response"]
    scope.reset(close=True)
    scope.submit(fetch, seen.append, seen.append)()
    scope.post(lambda: seen.append("wrong"))
    jobs.drain()
    assert not jobs.work and len(seen) == 2


def test_worker_and_shutdown() -> None:
    """Deliver on Tk only, cancel pending results and close HTTP on the owned loop."""
    # Collect widgets left by prior GUI tests on the owning thread before starting a worker.
    gc.collect()
    root = Mock(spec=tk.Tk)
    jobs = DesktopJobs(root)
    seen: list[str] = []
    worker_ids: list[int] = []
    http = asyncio.run_coroutine_threadsafe(jobs.connect(), jobs.loop).result(3)
    assert http is asyncio.run_coroutine_threadsafe(jobs.connect(), jobs.loop).result(3)

    async def read() -> str:
        """Check worker identity."""
        worker_ids.append(threading.get_ident())
        return "ready"

    async def pending() -> str:
        """Leave a pending operation for shutdown."""
        await asyncio.sleep(100)
        return "late"

    def done(value: str) -> None:
        """Assert delivery occurs on the UI test thread."""
        assert threading.current_thread() is threading.main_thread()
        seen.append(value)

    try:
        jobs.submit(read, done, done)
        cancel = jobs.submit(read, done, done)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), jobs.loop).result(3)
        cancel()
        jobs._drain()
        assert seen == ["ready"] and worker_ids[0] != threading.get_ident()
        jobs.submit(pending, done, done)
        jobs.post(lambda: done("queued"))
    finally:
        jobs.shutdown()
        jobs.shutdown()
    jobs.submit(read, done, done)()
    jobs.post(lambda: done("closed"))
    jobs._drain()
    assert http.closed and not jobs.thread.is_alive() and seen == ["ready"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("private"), "UNAVAILABLE"),
        (
            AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required"),
            "UNAUTHENTICATED",
        ),
        (PermissionDeniedError(code="ACCESS_DENIED", message_key="access.denied"), "ACCESS_DENIED"),
        (WSServerHandshakeError(Mock(), (), status=401), "UNAUTHENTICATED"),
        (WSServerHandshakeError(Mock(), (), status=503), "UNAVAILABLE"),
    ],
)
def test_public_failure_codes(error: Exception, expected: str) -> None:
    """Suppress the exception text and notify the caller exactly once."""
    jobs = DesktopJobs(Mock(spec=tk.Tk))
    seen: list[str] = []

    async def fail() -> str:
        """Trigger each transport failure path."""
        raise error

    try:
        jobs.submit(fail, seen.append, seen.append)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), jobs.loop).result(3)
        jobs._drain()
        assert seen == [expected]
    finally:
        jobs.shutdown()
