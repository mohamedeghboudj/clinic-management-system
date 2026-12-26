"""M5 independent Sprint 3 acceptance for the M4 clinical workspace."""

from __future__ import annotations

import asyncio
import gc
import tkinter as tk
from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID

import pytest

from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.panels.clinical import ClinicalPanel
from clinic_management.desktop.presenters.clinical import ClinicalViewState
from clinic_management.domain.clinical.enums import ConsultationStatus, PrescriptionStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.scheduling.enums import AppointmentStatus
from tests.independent.m4.s3_harness import (
    APPOINTMENT,
    CLINIC,
    DOCTOR,
    PATIENT,
    SAME_PATIENT_APPOINTMENT,
    SECOND_PATIENT,
    SECOND_PATIENT_APPOINTMENT,
    SERVICE,
    Api,
    DelayedResponse,
    Host,
    LoopbackClinic,
    Selection,
    WireCall,
    mounted,
)

ORIGINAL = "M5 synthetic original clinical note"


@pytest.fixture
def api() -> Iterator[Api]:
    """Run one real local HTTP application per scenario."""
    # Cycles containing Tk variables must be collected on the Tk thread.
    gc_enabled = gc.isenabled()
    gc.disable()
    gc.collect()
    try:
        with asyncio.Runner() as runner:
            fixture = Api(LoopbackClinic(), runner)
            try:
                runner.run(fixture.start())
                yield fixture
            finally:
                runner.run(fixture.close())
    finally:
        gc.collect()
        if gc_enabled:
            gc.enable()


@pytest.fixture(scope="module")
def tk_root() -> Iterator[tk.Tk]:
    """Use a real withdrawn Tk desktop or report the display as unavailable."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "display" in str(exc):
            pytest.skip("Requires a graphical Tk display")
        raise
    root.withdraw()
    try:
        yield root
    finally:
        root.destroy()
        gc.collect()


def _show(panel: ClinicalPanel, host: Host, selection: Selection) -> None:
    """Deliver a shell selection and run resulting reads through the real API."""
    host.select(selection)
    panel.show(selection)
    host.jobs.drain()


def _note(panel: ClinicalPanel) -> str:
    """Read the current note widget without the widget's trailing newline."""
    return panel.view_frame.note_text.get("1.0", "end-1c")


def _edit_note(panel: ClinicalPanel, draft: str) -> None:
    """Populate the editor and deliver its note-edited callback."""
    panel.view_frame.note_text.delete("1.0", "end")
    panel.view_frame.note_text.insert("1.0", draft)
    panel._on_note_edited()


def _start(api: Api, *, appointment: UUID = APPOINTMENT, note: str = ORIGINAL) -> CommandReceipt:
    """Seed a draft through the production client and HTTP command route."""
    return api.runner.run(api.client().start_consultation(appointment, note))


def _finalize(api: Api) -> tuple[CommandReceipt, UUID]:
    """Finalize one draft and discover its original entry through the history API."""
    started = _start(api)
    reader = api.client()
    receipt = api.runner.run(reader.finalize_consultation(started.resource_id, 0))
    page = api.runner.run(reader.get_history(PATIENT))
    (entry,) = page.items
    return receipt, entry.entry_id


def _assert_empty(state: ClinicalViewState) -> None:
    """Require private presenter content and loaded context to be cleared."""
    assert state.consultation is None
    assert state.entry_history is None
    assert state.history is None
    assert state.local_note == ""
    assert state.prescription_items == ()
    assert state.server_note_snapshot is None


def test_assigned_doctor_opens_checked_in_appointment(api: Api, tk_root: tk.Tk) -> None:
    """Open a selected encounter without writing and verify the explicit start linkage."""
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT))
        assert (panel.state.patient_id, panel.state.appointment_id) == (PATIENT, APPOINTMENT)
        assert (panel.state.consultation,) == (None,)
        assert api.clinic.calls and all(call.method == "GET" for call in api.clinic.calls)
        assert not panel.widgets.start_btn.instate(("disabled",))
        panel.view_frame.note_text.insert("1.0", ORIGINAL)
        panel.widgets.start_btn.invoke()
        host.jobs.drain()

        consultation = panel.state.consultation
        assert consultation is not None
        assert consultation.status is ConsultationStatus.DRAFT
        assert consultation.version == 0
        assert consultation.appointment_id == panel.state.appointment_id == APPOINTMENT
        assert panel.state.patient_id == PATIENT and _note(panel) == ORIGINAL
        assert panel.state.last_receipt is not None
        assert panel.state.last_receipt.resource_id == consultation.consultation_id
        assert panel.state.last_receipt.resource_version == consultation.version
        with api.clinic.transaction() as tx:
            visit = tx.appointments.get(CLINIC, APPOINTMENT)
            saved = tx.clinical.get_consultation(CLINIC, consultation.consultation_id)
        assert visit is not None and visit.status is AppointmentStatus.CHECKED_IN
        assert saved is not None
        assert (saved.patient_id, saved.appointment_id, saved.doctor_id, saved.version) == (
            PATIENT,
            APPOINTMENT,
            DOCTOR,
            0,
        )


def test_stale_write_keeps_draft_and_requires_deliberate_save(api: Api, tk_root: tk.Tk) -> None:
    """Reject session A's stale PATCH, compare server text, then save only by explicit action."""
    started = _start(api)
    consultation_id = started.resource_id
    selection = Selection(PATIENT, APPOINTMENT, consultation_id)
    path = f"/api/v1/consultations/{consultation_id}/note"
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, selection)
        assert _note(panel) == ORIGINAL
        other = api.client("second")
        peer_view = api.runner.run(other.get_consultation(consultation_id))
        assert peer_view.version == 0
        api.runner.run(other.save_note(consultation_id, "Session B saved note", peer_view.version))
        before_stale_write = api.clinic.store.snapshot()
        _edit_note(panel, "Session A unsaved draft")
        panel.view_frame.save_btn.invoke()
        host.jobs.drain()

        assert api.clinic.calls[-1] == WireCall("PATCH", path, '"0"', 409)
        assert api.clinic.store.snapshot() == before_stale_write
        assert (panel.state.stale_conflict, panel.state.dirty) == (True, True)
        assert _note(panel) == "Session A unsaved draft"
        assert panel.view_frame.save_btn.instate(("disabled",))

        panel.widgets.compare_btn.invoke()
        host.jobs.drain()
        assert panel.state.server_note_snapshot == "Session B saved note"
        assert panel.widgets.conflict_snapshot.get("1.0", "end-1c") == "Session B saved note"
        assert _note(panel) == "Session A unsaved draft"
        panel.view_frame.reload_btn.invoke()
        host.jobs.drain()
        assert not panel.state.stale_conflict
        assert _note(panel) == "Session B saved note"
        assert api.clinic.store.snapshot() == before_stale_write
        assert [call.version for call in api.clinic.calls if call.path == path] == ['"0"', '"0"']

        _edit_note(panel, "Session A reviewed merge")
        panel.view_frame.save_btn.invoke()
        host.jobs.drain()
        view = api.runner.run(other.get_consultation(consultation_id))
        assert (view.note, view.version) == ("Session A reviewed merge", 2)
        assert [call.status for call in api.clinic.calls if call.path == path] == [200, 409, 200]


def test_finalized_content_rejects_overwrite_at_current_version(api: Api) -> None:
    """Verify finality independently from the optimistic version rejection."""
    finalized, entry_id = _finalize(api)
    consultation_id = finalized.resource_id
    reader = api.client("second")
    before = api.runner.run(reader.get_corrections(entry_id))
    assert before.original.content == ORIGINAL and before.amendments == ()
    store_before = api.clinic.store.snapshot()

    status, body = api.runner.run(
        api.raw(
            "first",
            "PATCH",
            f"/consultations/{consultation_id}/note",
            body={"note": "Synthetic prohibited replacement"},
            version=finalized.resource_version,
        )
    )

    assert (status, body["code"]) == (409, "INVALID_TRANSITION")
    assert api.clinic.store.snapshot() == store_before
    assert api.runner.run(reader.get_corrections(entry_id)) == before
    view = api.runner.run(reader.get_consultation(consultation_id))
    assert (view.note, view.status, view.version) == (ORIGINAL, ConsultationStatus.FINAL, 1)


@pytest.mark.parametrize(
    ("name", "allowed_status"),
    [
        ("secretary", 403),
        ("unassigned", 403),
        ("other-clinic", 404),
    ],
)
def test_direct_api_denies_restricted_clinical_reads(
    api: Api, name: str, allowed_status: int
) -> None:
    """Enforce clinical read scopes at the server with a metadata-only error."""
    finalized, entry_id = _finalize(api)
    for path in (
        f"/consultations/{finalized.resource_id}",
        f"/patients/{PATIENT}/history",
        f"/clinical-entries/{entry_id}",
    ):
        status, body = api.runner.run(api.raw(name, "GET", path))
        expected = 403 if path.endswith("/history") else allowed_status
        assert status == expected
        assert set(body) == {"code", "message_key", "correlation_id"}
        assert ORIGINAL not in str(body)


@pytest.mark.parametrize("name", ["secretary", "unassigned", "other-clinic"])
def test_denied_selection_keeps_desktop_private_fields_empty(
    api: Api, tk_root: tk.Tk, name: str
) -> None:
    """Deliver an unauthorized selection without relying on action visibility."""
    finalized, _ = _finalize(api)
    with mounted(tk_root, api, name) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, finalized.resource_id))
        _assert_empty(panel.state)
        assert _note(panel) == ""
        assert panel.view_frame.corrections_text.get("1.0", "end-1c") == "No entry selected."
        assert panel.widgets.history_list.size() == 0
        assert panel.view_frame.note_text.cget("state") == "disabled"


@pytest.mark.parametrize(
    ("next_patient", "next_appointment"),
    [
        (PATIENT, SAME_PATIENT_APPOINTMENT),
        (SECOND_PATIENT, SECOND_PATIENT_APPOINTMENT),
    ],
    ids=["appointment", "patient"],
)
def test_queued_old_response_drops_after_context_change(
    api: Api, tk_root: tk.Tk, next_patient: UUID, next_appointment: UUID
) -> None:
    """Deliver completed old reads after a selection change and check real Tk output."""
    old = _start(api)
    new = _start(api, appointment=next_appointment, note="New encounter synthetic note")
    with mounted(tk_root, api) as (panel, host):
        panel.show(Selection(PATIENT, APPOINTMENT, old.resource_id))
        api.runner.run(host.jobs.run_next())
        assert host.jobs.callbacks and panel.state.local_note == ORIGINAL
        assert _note(panel) == ""

        panel.show(Selection(next_patient, next_appointment, new.resource_id))
        host.jobs.deliver()
        assert _note(panel) == ""
        host.jobs.drain()
        assert (panel.state.patient_id, panel.state.appointment_id) == (
            next_patient,
            next_appointment,
        )
        assert _note(panel) == "New encounter synthetic note"


def test_inflight_old_read_is_cancelled_on_selection_change(api: Api, tk_root: tk.Tk) -> None:
    """Switch patients while an authorized old HTTP response is held in flight."""
    old = _start(api)
    new = _start(api, appointment=SECOND_PATIENT_APPOINTMENT, note="New patient note")
    gate = DelayedResponse(f"/api/v1/consultations/{old.resource_id}")
    api.clinic.delayed = gate
    with mounted(tk_root, api) as (panel, host):
        panel.show(Selection(PATIENT, APPOINTMENT, old.resource_id))
        job = api.runner.run(host.jobs.start_next())
        try:
            api.runner.run(asyncio.wait_for(gate.reached.wait(), timeout=5))
            panel.show(Selection(SECOND_PATIENT, SECOND_PATIENT_APPOINTMENT, new.resource_id))
            with pytest.raises(asyncio.CancelledError):
                api.runner.run(asyncio.wait_for(job, timeout=5))
        finally:
            gate.release.set()
        host.jobs.drain()

        assert host.jobs.cancellations == 1
        assert panel.state.patient_id == SECOND_PATIENT
        assert _note(panel) == "New patient note"
        assert ORIGINAL not in repr(panel.state)


def test_signout_cancels_pending_work_and_close_is_idempotent(api: Api, tk_root: tk.Tk) -> None:
    """Advance the session epoch, then sign out with pending work and posted callbacks."""
    started = _start(api)
    selection = Selection(PATIENT, APPOINTMENT, started.resource_id)
    with mounted(tk_root, api) as (panel, host):
        panel.show(selection)
        api.runner.run(host.jobs.run_next())
        assert host.jobs.callbacks
        panel.refresh(None)
        assert len(host.jobs.work) == 1
        before = len(api.clinic.calls)
        host.session.epoch += 1
        host.jobs.deliver()
        assert _note(panel) == ""

        panel.close()
        cancelled = host.jobs.cancellations
        panel.close()
        panel.show(selection)
        panel.refresh(None)
        host.jobs.drain()
        assert cancelled == host.jobs.cancellations == 1
        assert len(api.clinic.calls) == before
        assert not panel.frame.winfo_exists()
        _assert_empty(panel.state)


def test_patient_switch_clears_unsubmitted_clinical_forms(api: Api, tk_root: tk.Tk) -> None:
    """Clear amendment and prescription form inputs when the encounter changes."""
    finalized, _ = _finalize(api)
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, finalized.resource_id))
        panel.widgets.history_list.selection_set(0)
        panel.widgets.open_entry_btn.invoke()
        host.jobs.drain()
        opened_entry = panel.state.entry_history
        assert opened_entry is not None
        panel.view_frame.reason_var.set("Old patient correction reason")
        panel.view_frame.replacement_text.insert(0, "Old patient proposed correction")
        for field, variable in panel.widgets.rx_vars.items():
            variable.set(f"Old patient {field}")
        panel.widgets.rx_vars["name"].set("Old patient unsubmitted prescription")
        panel.widgets.filter_var.set("Old patient filter text")

        _show(panel, host, Selection(SECOND_PATIENT, SECOND_PATIENT_APPOINTMENT))
        assert panel.state.entry_history is None
        assert _note(panel) == ""
        assert (
            panel.view_frame.reason_var.get(),
            panel.view_frame.replacement_text.get(),
            panel.widgets.rx_vars["name"].get(),
        ) == ("", "", "")
        assert not any(variable.get() for variable in panel.widgets.rx_vars.values())
        assert panel.widgets.filter_var.get() == ""
        assert panel.view_frame.corrections_text.get("1.0", "end-1c") == "No entry selected."


def test_expired_http_session_clears_note_and_notifies_host(api: Api, tk_root: tk.Tk) -> None:
    """Require the expiration notification on a real HTTP 401 during a refresh."""
    started = _start(api)
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, started.resource_id))
        assert _note(panel) == ORIGINAL
        api.clinic.identity.expired.add("first")
        panel.refresh(None)
        host.jobs.drain()

        assert api.clinic.calls[-1].status == 401
        assert _note(panel) == ""
        _assert_empty(panel.state)
        assert host.expirations == 1


def test_second_unsaved_edit_survives_reconnect_refresh(api: Api, tk_root: tk.Tk) -> None:
    """Keep the latest editor text across a read-only refresh of an unchanged version."""
    started = _start(api)
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, Selection(PATIENT, APPOINTMENT, started.resource_id))
        for draft in ("First unsaved edit", "Second unsaved edit"):
            _edit_note(panel, draft)
        assert _note(panel) == "Second unsaved edit" and panel.state.dirty
        before = api.clinic.store.snapshot()
        panel.refresh(None)
        host.jobs.drain()

        assert api.clinic.store.snapshot() == before
        assert _note(panel) == "Second unsaved edit"


def _prescription_item(name: str) -> PrescriptionItem:
    """Build one synthetic prescription line with explicit ordered fields."""
    return PrescriptionItem(
        medication=Medication(name=name, strength="1 unit", form="tablet"),
        dose="1 tablet",
        route="oral",
        frequency="daily",
        duration="2 days",
    )


def test_history_reload_preserves_original_amendments_prescription_and_service(api: Api) -> None:
    """Read a finalized record through a new session and verify persisted relationships."""
    finalized, entry_id = _finalize(api)
    consultation_id = finalized.resource_id
    writer = api.client()
    api.clinic.clock.advance(timedelta(minutes=1))
    first = api.runner.run(writer.amend_entry(entry_id, "First reason", "First correction"))
    first_history = api.runner.run(writer.get_corrections(entry_id))
    api.clinic.clock.advance(timedelta(minutes=1))
    second = api.runner.run(writer.amend_entry(entry_id, "Second reason", "Second correction"))
    items = (_prescription_item("Synthetic item Z"), _prescription_item("Synthetic item A"))
    rx = api.runner.run(writer.issue_prescription(consultation_id, items))

    reader = api.client("second")
    reloaded = api.runner.run(reader.get_corrections(entry_id))
    (summary,) = api.runner.run(reader.get_history(PATIENT)).items
    (catalogue_service,) = api.runner.run(reader.list_services()).items
    assert (summary.entry_id, summary.patient_id, summary.amended) == (entry_id, PATIENT, True)
    assert reloaded.original == first_history.original
    assert reloaded.original.content == ORIGINAL
    assert (reloaded.original.clinic_id, reloaded.original.consultation_id) == (
        CLINIC,
        consultation_id,
    )
    first_row, second_row = reloaded.amendments
    assert (first_row,) == first_history.amendments
    assert (first_row.id, second_row.id) == (first.resource_id, second.resource_id)
    assert first_row.recorded_at < second_row.recorded_at
    assert [row.replacement_content for row in reloaded.amendments] == [
        "First correction",
        "Second correction",
    ]
    for row in reloaded.amendments:
        assert (row.clinic_id, row.patient_id, row.entry_id, row.author_id) == (
            CLINIC,
            PATIENT,
            entry_id,
            DOCTOR,
        )
    with api.clinic.transaction() as tx:
        prescription = tx.clinical.get_prescription(CLINIC, rx.resource_id)
        snapshot = tx.billing_source.snapshot(CLINIC, PATIENT, consultation_id, SERVICE)
    assert prescription is not None and prescription.status is PrescriptionStatus.ISSUED
    assert (prescription.clinic_id, prescription.patient_id, prescription.consultation_id) == (
        CLINIC,
        PATIENT,
        consultation_id,
    )
    assert prescription.doctor_id == DOCTOR and prescription.items() == items
    assert snapshot == catalogue_service and snapshot.service_id == SERVICE


def test_service_handoff_contains_only_reference_ids(api: Api, tk_root: tk.Tk) -> None:
    """Preserve selected encounter IDs when publishing a service to the host."""
    finalized, _ = _finalize(api)
    selection = Selection(PATIENT, APPOINTMENT, finalized.resource_id)
    with mounted(tk_root, api) as (panel, host):
        _show(panel, host, selection)
        before = api.clinic.store.snapshot()
        assert panel.widgets.services_list.size() == 1
        panel.widgets.services_list.selection_set(0)
        panel.widgets.confirm_services_btn.invoke()
        host.jobs.drain()
        assert host.current() == Selection(PATIENT, APPOINTMENT, finalized.resource_id, (SERVICE,))
        assert panel.state.selected_service_ids == (SERVICE,)
        assert api.clinic.store.snapshot() == before
