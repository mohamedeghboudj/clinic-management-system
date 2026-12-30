"""Exercise the desktop schedule with real controls, synthetic staff and in-memory HTTP."""

import gc
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from clinic_management.desktop.clients.references import ReferenceClient
from clinic_management.desktop.contracts import Selection
from clinic_management.desktop.panels._scheduling_helpers import (
    format_appointment_row,
    friendly_error_text,
    parse_clinic_slot,
)
from clinic_management.desktop.panels._scheduling_layout import (
    ScheduleCallbacks,
    build_schedule_callbacks,
)
from clinic_management.domain.access.enums import Role
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    PermissionDeniedError,
    ValidationError,
)
from tests.unit.desktop.test_schedule_panel import _create_panel, _StubJobs


@pytest.fixture(autouse=True)
def _finalize_tk_variables() -> Iterator[None]:
    """Collect Tk callbacks on the creating thread before asyncio starts another worker."""
    yield
    gc.collect()


DAY = date(2026, 11, 9)
SLOT = parse_clinic_slot(DAY, "10:00", "11:00", timezone_name="UTC")


@pytest.mark.parametrize("expired", [True, False])
def test_failed_authorization_wipes_display(
    monkeypatch: pytest.MonkeyPatch, *, expired: bool
) -> None:
    """Hide every row and action before expiring only an unauthenticated session."""
    root, panel, host, jobs, pid, _, _ = _create_panel()
    try:
        panel.show(Selection(patient_id=pid))
        jobs.drain()
        panel.book_selected(SLOT)
        jobs.drain()
        assert panel.widgets.tree.get_children()
        error = AuthenticationError if expired else PermissionDeniedError
        monkeypatch.setattr(
            host.session.client,
            "request",
            AsyncMock(side_effect=error(code="REQUEST_FAILED", message_key="denied")),
        )
        panel.refresh(None)
        jobs.drain()
        assert not panel.widgets.tree.get_children()
        assert not panel._state.appointments and panel._patient_id is None
        assert host.expired == expired
        assert panel.widgets.book_btn.instate(["disabled"])
        assert panel.widgets.cancel_btn.instate(["disabled"])
        assert not panel.widgets.doctor_var.get()
        panel.book_selected(SLOT)
        assert not jobs.pending
    finally:
        panel.close()
        root.destroy()


def test_changed_patient_during_confirmation() -> None:
    """Cancel the original write when a modal dialog admits a nested navigation event."""
    root, panel, host, jobs, pid, _, _ = _create_panel(confirm_result=False)
    try:
        panel.show(Selection())
        jobs.drain()
        panel.book_selected(SLOT)
        panel.show(Selection(patient_id=pid))
        panel.book_selected(SLOT)
        assert not jobs.pending

        def navigate(_title: str, _prompt: str) -> bool:
            """Select another patient before the dialog resolves."""
            host.select(Selection(patient_id=uuid4()))
            panel.show(host.current())
            return True

        panel._confirm = navigate
        panel.book_selected(SLOT)
        assert not jobs.pending
        assert not panel._state.appointments
    finally:
        panel.close()
        root.destroy()


def test_controls_paging_and_stale_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check visible widgets, invalid entries, page changes and stale mutation guards."""
    root, panel, host, jobs, pid, _, _ = _create_panel()
    try:
        panel.show(Selection(patient_id=pid))
        jobs.drain()
        ui = panel.widgets
        assert panel.view_frame.winfo_manager()
        cb = build_schedule_callbacks(panel)
        _navigate(cb, jobs)
        cb.on_check_in()
        cb.on_cancel()
        cb.on_row_selected()
        cb.on_next_page()
        ui.start_var.set("bad")
        cb.on_book()
        assert not jobs.pending
        ui.start_var.set("10:00")
        ui.end_var.set("11:00")
        cb.on_book()
        cb.on_refresh()
        jobs.drain()
        row = panel._state.appointments[0]
        assert format_appointment_row(row, room_labels={}, timezone_name="Bad/Zone")[0] == "10:00"
        ui.tree.selection_set(str(row.appointment_id))
        cb.on_row_selected()
        assert panel._selected_row == row
        cb.on_cancel()
        cb.on_check_in()
        jobs.drain()
        assert not jobs.pending
        panel.render(replace(panel._state, next_cursor="1"))
        assert not panel.widgets.details_var.get()
        panel.cancel_selected(replace(row, version=99), "Stale")
        assert not jobs.pending
        from clinic_management.application.contracts.paging import Page

        monkeypatch.setattr(
            type(panel._client),
            "schedule",
            AsyncMock(return_value=Page(items=(), next_cursor=None)),
        )
        cb.on_next_page()
        jobs.drain()
        assert not panel._state.appointments
        panel.close()
        assert not panel.view_frame.winfo_exists()
        panel.show(host.current())
        panel.refresh(None)
        panel.load_day(uuid4(), DAY)
        panel.render(panel._state)
        assert not jobs.pending
    finally:
        panel.close()
        root.destroy()


@pytest.mark.parametrize("existing", [True, False])
def test_doctor_opens_assigned_visit_without_duplicate_checkin(
    monkeypatch: pytest.MonkeyPatch, *, existing: bool
) -> None:
    """Use a fresh doctor's session after reception has checked in the patient."""
    root, panel, host, jobs, pid, _, _ = _create_panel()
    try:
        panel.show(Selection(patient_id=pid))
        jobs.drain()
        panel.book_selected(SLOT)
        jobs.drain()
        panel.check_in_selected(panel._state.appointments[0])
        jobs.drain()
        row = panel._state.appointments[0]
        assert row.status is AppointmentStatus.CHECKED_IN
        panel.close()
    finally:
        root.destroy()
    root, panel, host, jobs, _, _, _ = _create_panel(role=Role.DOCTOR)
    try:
        panel.show(Selection())
        jobs.drain()
        panel.render(replace(panel._state, appointments=(row,)))
        host.select(Selection(patient_id=uuid4()))
        cid = uuid4() if existing else None
        payload = {
            "patient_id": str(pid),
            "appointment_id": str(row.appointment_id),
            "consultation_id": str(cid) if cid else None,
            "status": "CHECKED_IN",
        }
        request = AsyncMock(return_value=payload)
        monkeypatch.setattr(host.session.client, "request", request)
        panel.check_in_selected(row)
        jobs.drain()
        request.assert_awaited_once_with("GET", f"/appointments/{row.appointment_id}/context")
        assert host.current() == Selection(pid, row.appointment_id, cid)
        assert panel.widgets.book_btn.instate(["disabled"])
        panel.check_in_selected(row)
        request.side_effect = PermissionDeniedError(code="ACCESS_DENIED", message_key="denied")
        jobs.drain()
        assert not panel._state.appointments
    finally:
        panel.close()
        root.destroy()


def test_invalid_reference_and_clinic_times() -> None:
    """Reject malformed references, invalid wall times, and daylight-saving folds and gaps."""
    import asyncio

    transport = AsyncMock()
    ref = ReferenceClient(transport)
    for payload in ({}, {"appointment_id": str(uuid4())}):
        transport.request.return_value = payload
        with pytest.raises(ValidationError):
            asyncio.run(ref.checked_in_visit(uuid4(), uuid4()))
    for day, start, end in (
        (DAY, "1:0", "11:00"),
        (date(2026, 3, 8), "01:00", "02:30"),
        (date(2026, 11, 1), "01:30", "03:00"),
    ):
        with pytest.raises(ValidationError):
            parse_clinic_slot(day, start, end, timezone_name="America/New_York")
    assert friendly_error_text(None, None) == ""
    assert "changed" in friendly_error_text("STALE_VERSION", None)


def _navigate(cb: ScheduleCallbacks, jobs: _StubJobs) -> None:
    """Exercise doctor, room and date controls, draining changes in order."""
    cb.on_room_selected()
    cb.on_doctor_selected()
    jobs.drain()
    cb.on_prev_day()
    jobs.drain()
    cb.on_next_day()
    jobs.drain()
    cb.on_today()
    jobs.drain()


def test_booking_confirmation_defaults_to_no(monkeypatch: pytest.MonkeyPatch) -> None:
    """Attach the cancellation-first confirmation to the schedule frame."""
    from tkinter import messagebox
    from unittest.mock import Mock

    from clinic_management.desktop.panels._scheduling_helpers import default_confirm

    confirm = Mock(return_value=False)
    monkeypatch.setattr(messagebox, "askyesno", confirm)
    frame = Mock()
    assert not default_confirm(frame, "Book", "Confirm")
    confirm.assert_called_once_with("Book", "Confirm", parent=frame, default=messagebox.NO)


def test_missing_resource_filters() -> None:
    """Ignore selections after a clinic resource disappears."""
    root, panel, _, jobs, _, _, _ = _create_panel()
    try:
        cb = build_schedule_callbacks(panel)
        cb.on_doctor_selected()
        cb.on_room_selected()
        cb.on_today()
        assert not jobs.pending
    finally:
        panel.close()
        root.destroy()
