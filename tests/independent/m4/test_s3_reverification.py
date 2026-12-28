"""Independent follow-up cases for clinical desktop corrections."""

from __future__ import annotations

import asyncio
import tkinter as tk
from contextlib import suppress

from tests.independent.m4.s3_harness import (
    APPOINTMENT,
    PATIENT,
    Api,
    DelayedResponse,
    Selection,
    mounted,
)
from tests.independent.m4.test_s3_by_m5 import (
    ORIGINAL,
    _assert_empty,
    _edit_note,
    _finalize,
    _note,
    _show,
    _start,
)
from tests.independent.m4.test_s3_by_m5 import (
    api as api,
)
from tests.independent.m4.test_s3_by_m5 import (
    tk_root as tk_root,
)


def test_repeated_reconnect_reads_keep_latest_draft(api: Api, tk_root: tk.Tk) -> None:
    """Keep every latest draft across read-only refreshes and still allow reload and save."""
    consultation = _start(api).resource_id
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, consultation))
        before = api.clinic.store.snapshot()
        for draft in ("First local change", "Latest local change", "Latest local change"):
            _edit_note(panel, draft)
            call_count = len(api.clinic.calls)
            panel.refresh(None)
            host.jobs.drain()
            reads = api.clinic.calls[call_count:]
            assert reads and all(call.method == "GET" and call.status == 200 for call in reads)
            assert _note(panel) == panel.state.local_note == draft and panel.state.dirty
            assert api.clinic.store.snapshot() == before

        panel.view_frame.reload_btn.invoke()
        host.jobs.drain()
        assert _note(panel) == ORIGINAL and not panel.state.dirty
        assert api.clinic.store.snapshot() == before
        _edit_note(panel, "Explicitly saved note")
        call_count = len(api.clinic.calls)
        panel.view_frame.save_btn.invoke()
        host.jobs.drain()
        writes = [call for call in api.clinic.calls[call_count:] if call.method != "GET"]
        assert [(call.method, call.status) for call in writes] == [("PATCH", 200)]
        stored = api.runner.run(api.client("second").get_consultation(consultation))
        assert (stored.note, stored.version) == ("Explicitly saved note", 1)


def test_edit_after_refresh_response_survives_callback(api: Api, tk_root: tk.Tk) -> None:
    """Preserve an edit typed after HTTP completion and before Tk renders the refresh."""
    consultation = _start(api).resource_id
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, consultation))
        _edit_note(panel, "Draft at time of refresh")
        panel.refresh(None)
        api.runner.run(host.jobs.run_next())
        assert host.jobs.callbacks
        _edit_note(panel, "Draft typed before callback")
        assert _note(panel) == panel.state.local_note == "Draft typed before callback"
        host.jobs.deliver()
        assert _note(panel) == panel.state.local_note == "Draft typed before callback"


def test_expiry_blocks_inflight_success_after_two_unauthenticated_replies(
    api: Api, tk_root: tk.Tk
) -> None:
    """Keep a live panel empty after expiry even if the host has only recorded notification."""
    consultation = _start(api).resource_id
    path = f"/api/v1/consultations/{consultation}"
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, consultation))
        gate = DelayedResponse(path)
        api.clinic.delayed = gate
        panel.reload()
        job = api.runner.run(host.jobs.start_next())
        try:
            api.runner.run(asyncio.wait_for(gate.reached.wait(), timeout=5))
            assert api.clinic.calls[-1].status == 200
            api.clinic.identity.expired.add("first")
            panel.reload()
            panel.reload()
            host.jobs.drain()
            # Each reload now verifies assignment before fetching the protected note.
            context = f"/api/v1/appointments/{APPOINTMENT}/context"
            statuses = [call.status for call in api.clinic.calls if call.path == context]
            assert api.clinic.calls[-1].path == context
            assert statuses[-2:] == [401, 401]
            assert host.expirations == 1
            _assert_empty(panel.state)
            assert _note(panel) == ""
        finally:
            gate.release.set()

        async def finish_old_read() -> None:
            """Allow either cancellation or safe disposal of the old read."""
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(job, timeout=5)

        api.runner.run(finish_old_read())
        host.jobs.deliver()
        assert host.expirations == 1
        displayed_note, displayed_state = _note(panel), panel.state
        panel.close()
        panel.close()
        assert not panel.frame.winfo_exists()
        _assert_empty(panel.state)
        assert displayed_note == ""
        _assert_empty(displayed_state)


def test_cross_clinic_404_disables_clinical_forms_without_writing(api: Api, tk_root: tk.Tk) -> None:
    """Verify inaccessible records cannot accept clinical document or prescription edits."""
    finalized, _ = _finalize(api)
    before = api.clinic.store.snapshot()
    first_call = len(api.clinic.calls)
    with mounted(tk_root, api, "other-clinic") as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, finalized.resource_id))
        _assert_empty(panel.state)
        assert _note(panel) == "" and panel.view_frame.note_text.cget("state") == "disabled"
        assert not any(var.get() for var in panel.widgets.rx_vars.values())
        assert panel.view_frame.reason_var.get() == panel.view_frame.replacement_text.get() == ""
        assert "NOT_FOUND" in panel.widgets.status_var.get()
        buttons = (
            panel.widgets.start_btn,
            panel.view_frame.save_btn,
            panel.view_frame.finalize_btn,
            panel.view_frame.issue_rx_btn,
            panel.view_frame.amend_btn,
        )
        assert all(button.instate(("disabled",)) for button in buttons)
        for button in buttons:
            button.invoke()
        host.jobs.drain()
        outside_calls = api.clinic.calls[first_call:]
        assert [(call.method, call.status) for call in outside_calls] == [("GET", 404)]
        assert api.clinic.store.snapshot() == before
        form_controls = {"Add Item": panel.widgets.add_rx_btn, **panel.widgets.rx_entries}
        enabled = [
            name for name, field in form_controls.items() if not field.instate(("disabled",))
        ]
        if panel.view_frame.replacement_text.cget("state") != "disabled":
            enabled.append("replacement_text")
        assert enabled == []
