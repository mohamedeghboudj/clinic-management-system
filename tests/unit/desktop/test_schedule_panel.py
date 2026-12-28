"""Unit tests for Sprint 3 SchedulePanel and scripts.measure_schedule."""

from __future__ import annotations

import asyncio
import gc
import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest

from clinic_management.api.scheduling_routes import SchedulingHTTP
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.scheduling import SchedulingClient
from clinic_management.desktop.contracts import Selection as SelectionUpdate
from clinic_management.desktop.panels._scheduling_helpers import (
    parse_clinic_slot,
)
from clinic_management.desktop.panels.scheduling import SchedulePanel, mount
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import ClinicError, ValidationError
from clinic_management.domain.shared.time_slot import TimeSlot
from scripts.measure_schedule import measure_day, measure_day_summary, percentile_ms
from tests.unit.api.test_scheduling_http_api import _FakeRequest
from tests.unit.application.test_booking_workflow import _seed_environment

if TYPE_CHECKING:
    from clinic_management.desktop.clients.visit import VisitClient


@dataclass
class _StubSession:
    """In-test ActiveSession matching M1 desktop.contracts.ActiveSession."""

    principal: Principal
    client: VisitClient
    epoch: int


@dataclass
class _QueuedWork:
    """Pending async work item submitted via ``_StubJobs``."""

    work: Callable[[], Awaitable[object]]
    done: Callable[[object], None]
    failed: Callable[[str], None]
    cancelled: bool = False


class _StubJobs:
    """Deterministic in-test Jobs harness matching ``desktop.contracts.Jobs``."""

    def __init__(self) -> None:
        """Initialize empty pending job queue."""
        self.pending: list[_QueuedWork] = []

    def post(self, callback: Callable[[], None]) -> None:
        """Invoke UI-thread callback synchronously."""
        callback()

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Queue async work and return a cancellation closure."""
        item = _QueuedWork(
            work=work,
            done=done,  # type: ignore[arg-type]
            failed=failed,
        )
        self.pending.append(item)

        def _cancel() -> None:
            """Mark queued job as cancelled."""
            item.cancelled = True

        return _cancel

    def drain(self) -> None:
        """Execute all non-cancelled queued jobs in FIFO order."""
        while self.pending:
            item = self.pending.pop(0)
            if item.cancelled:
                continue
            try:
                result = asyncio.run(item.work())
            except ClinicError as exc:
                if not item.cancelled:
                    item.failed(exc.code)
                continue
            if not item.cancelled:
                item.done(result)


@dataclass
class _StubHost:
    """In-test Host harness matching ``desktop.contracts.Host``."""

    jobs: _StubJobs
    session: _StubSession
    selection: SelectionUpdate = field(default_factory=SelectionUpdate)
    expired: bool = False

    def current(self) -> SelectionUpdate:
        """Return active selection."""
        return self.selection

    def select(self, value: SelectionUpdate) -> None:
        """Update active selection."""
        self.selection = value

    def expire(self) -> None:
        """Record session expiration."""
        self.expired = True


class _LoopbackVisitTransport:
    """Route ``VisitClient``-compatible calls directly to ``SchedulingHTTP``."""

    def __init__(self, http: SchedulingHTTP, principal: Principal) -> None:
        """Bind loopback transport to HTTP handlers and principal."""
        self._http = http
        self._principal = principal
        self.calls: list[tuple[str, str]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Dispatch request to ``SchedulingHTTP``."""
        import json

        self.calls.append((method, path))
        headers: dict[str, str] = {}
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        body_text = "" if body is None else json.dumps(body)
        q = query or {}
        if method == "GET" and path == "/booking-resources":
            return await self._http.resources(_FakeRequest(query=q), self._principal)
        if method == "GET" and path == "/appointments":
            return await self._http.schedule(_FakeRequest(query=q), self._principal)
        if method == "POST" and path == "/appointments":
            return await self._http.book(
                _FakeRequest(headers=headers, body_text=body_text), self._principal
            )
        parts = path.strip("/").split("/")
        req = _FakeRequest(
            headers=headers,
            match_info={"appointment_id": parts[1]},
            body_text=body_text,
        )
        action = parts[2]
        if action == "check-in":
            return await self._http.check_in(req, self._principal)
        if action == "cancel":
            return await self._http.cancel(req, self._principal)
        if action == "reschedule":
            return await self._http.reschedule(req, self._principal)
        return await self._http.complete(req, self._principal)


def _create_panel(
    *, confirm_result: bool = True, role: Role = Role.SECRETARY
) -> tuple[tk.Tk, SchedulePanel, _StubHost, _StubJobs, UUID, UUID, UUID]:
    """Mount a real Tk ``SchedulePanel`` against an in-memory ``BookingService``."""
    # Finalize orphaned Tk variables on the UI thread before the next async worker.
    gc.collect()
    _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
    http = SchedulingHTTP(workflow=service)
    transport = _LoopbackVisitTransport(http, principal)
    jobs = _StubJobs()
    session = _StubSession(
        principal=principal,
        client=transport,  # type: ignore[arg-type]
        epoch=1,
    )
    host = _StubHost(jobs=jobs, session=session)
    host.session.principal = replace(principal, roles=frozenset({role}))
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc):
            pytest.skip("A display is required for Tk")
        raise
    root.withdraw()
    panel = SchedulePanel(
        root,
        host,  # type: ignore[arg-type]
        clinic_timezone="UTC",
        confirm=lambda _t, _m: confirm_result,
        today_fn=lambda: date(2026, 11, 9),
    )
    return root, panel, host, jobs, pid, did, rid


class TestSchedulePanel:
    """Verify SchedulePanel lifecycle, booking, check-in, races and usability guards."""

    def test_mount_load_book_adjacent_and_check_in_flow(self) -> None:
        """Panel mounts, loads day, books adjacent slots, checks in and publishes selection."""
        root, panel, host, jobs, pid, did, _rid = _create_panel()
        try:
            mounted = mount(root, host)  # type: ignore[arg-type]
            mounted.close()

            panel.show(SelectionUpdate(patient_id=pid))
            jobs.drain()
            assert len(panel._state.doctors) == 1
            assert len(panel._state.rooms) == 1

            # Book 10:00-11:00 and adjacent 11:00-12:00
            slot_a = parse_clinic_slot(date(2026, 11, 9), "10:00", "11:00", timezone_name="UTC")
            slot_b = parse_clinic_slot(date(2026, 11, 9), "11:00", "12:00", timezone_name="UTC")
            panel.book_selected(slot_a)
            jobs.drain()
            panel.book_selected(slot_b)
            jobs.drain()
            assert len(panel._state.appointments) == 2

            # Overlapping booking surfaces conflict without losing date/doctor filters
            overlap = TimeSlot(
                start=datetime(2026, 11, 9, 10, 30, tzinfo=UTC),
                end=datetime(2026, 11, 9, 11, 30, tzinfo=UTC),
            )
            panel.book_selected(overlap)
            jobs.drain()
            assert panel._state.error_code == "APPOINTMENT_OVERLAP"
            assert "Refresh availability" in panel.widgets.status_var.get()
            assert panel._day == date(2026, 11, 9)
            assert panel._selected_doctor_id == did

            # Check in first row -> Selection published with patient_id & appointment_id
            row = panel._state.appointments[0]
            panel.check_in_selected(row)
            jobs.drain()
            assert host.selection.patient_id == pid
            assert host.selection.appointment_id == row.appointment_id

            # Stale version check-in fails cleanly and reloads
            panel.check_in_selected(row)
            jobs.drain()
            assert panel._state.appointments[0].status is AppointmentStatus.CHECKED_IN

            # Complete checked-in row
            panel.complete_selected(panel._state.appointments[0])
            jobs.drain()
            assert panel._state.appointments[0].status.value == "COMPLETED"

            # Reschedule & cancel second row
            row2 = panel._state.appointments[1]
            slot_c = parse_clinic_slot(date(2026, 11, 9), "13:00", "14:00", timezone_name="UTC")
            panel.reschedule_selected(row2, slot_c)
            jobs.drain()
            panel.cancel_selected(panel._state.appointments[1], "Patient rescheduled")
            jobs.drain()
            assert panel._state.appointments[1].status is AppointmentStatus.CANCELLED
        finally:
            panel.close()
            panel.close()
            root.destroy()

    def test_slow_request_generation_and_epoch_cancellation(self) -> None:
        """Changing day discards stale responses; closing or switching epoch drops callbacks."""
        root, panel, host, jobs, pid, did, _rid = _create_panel()
        try:
            panel.show(SelectionUpdate(patient_id=pid))
            jobs.drain()
            day_one = date(2026, 11, 9)
            day_two = date(2026, 11, 10)

            panel.load_day(did, day_one)
            assert len(jobs.pending) == 1
            stale_job = jobs.pending[0]

            # User switches date before first lookup completes -> generation increments
            panel.load_day(did, day_two)
            assert len(jobs.pending) == 2

            # Run stale job first, verify it does NOT overwrite day_two
            stale_result = asyncio.run(stale_job.work())
            stale_job.done(stale_result)
            assert panel._day == day_two

            # Complete current job
            jobs.drain()
            assert panel._day == day_two

            # Refresh on hint & reconnect
            panel.refresh(
                ChangeHint(
                    event_id=uuid4(),
                    event_type="APPOINTMENT_BOOKED",
                    entity_id=uuid4(),
                    entity_version=0,
                )
            )
            jobs.drain()
            panel.refresh(None)
            jobs.drain()

            # Epoch mismatch suppresses callbacks
            host.session = _StubSession(
                principal=Principal(
                    account_id=uuid4(),
                    clinic_id=uuid4(),
                    membership_id=uuid4(),
                    staff_id=uuid4(),
                    patient_id=None,
                    roles=frozenset({Role.SECRETARY}),
                    auth_version=1,
                ),
                client=host.session.client,
                epoch=2,
            )
            assert not panel._is_active()
        finally:
            panel.close()
            root.destroy()

    def test_invalid_time_and_percentile_measurements(self) -> None:
        """Invalid HH:MM / timezone rejected; measure_day & percentile_ms compute stats."""
        with pytest.raises(ValidationError):
            parse_clinic_slot(date(2026, 11, 9), "25:99", "10:00", timezone_name="UTC")
        with pytest.raises(ValidationError):
            parse_clinic_slot(date(2026, 11, 9), "09:00", "10:00", timezone_name="Bad/Zone")

        with pytest.raises(ValueError):
            percentile_ms([], 0.5)
        with pytest.raises(ValueError):
            percentile_ms([1.0], 1.5)
        samples = [10.0, 20.0, 30.0, 40.0, 50.0]
        assert percentile_ms(samples, 0.5) == 30.0
        assert percentile_ms(samples, 0.95) == 50.0

        _store, service, _pub, principal, _cid, _pid, did, _rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)
        client = SchedulingClient(transport=_LoopbackVisitTransport(http, principal))
        warm = asyncio.run(measure_day(client, did, date(2026, 11, 9), samples=5))
        assert len(warm) == 5
        assert all(ms >= 0.0 for ms in warm)
        cold, warm2, failures = asyncio.run(
            measure_day_summary(client, did, date(2026, 11, 9), samples=3)
        )
        assert cold is not None and len(warm2) == 3 and failures == 0
