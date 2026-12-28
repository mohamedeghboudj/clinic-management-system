"""Modular command actions extracted cleanly from ``ClinicalPanel``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.visit import ChangeHint, ServiceSnapshot
from clinic_management.desktop.panels._clinical_dispatch import (
    ConfirmCallback,
    finalize_matches_snapshot,
    finalize_snapshot,
)
from clinic_management.desktop.panels._clinical_helpers import (
    HostLike,
    SelectionLike,
    StatusKind,
    build_service_handoff_selection,
    format_hint_label,
    parse_prescription_form,
    selected_indices,
    validate_amendment_inputs,
    validate_handoff_preconditions,
    validate_issue_rx_preconditions,
    validate_start_context,
)
from clinic_management.desktop.panels._clinical_layout import ClinicalWidgets, LayoutCallbacks
from clinic_management.desktop.panels._clinical_verification import (
    break_widget_cycles as break_widget_cycles,
)
from clinic_management.desktop.panels._clinical_verification import (
    collect_widget_nodes as collect_widget_nodes,
)
from clinic_management.desktop.panels._clinical_verification import verify_visit_step
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.domain.shared.errors import ValidationError


class _CallbackPanel(Protocol):
    """Subset of ``ClinicalPanel`` bound to ``LayoutCallbacks``."""

    def _on_start_clicked(self) -> None:
        """Start consultation from editor text."""

    def save(self, note: str) -> None:
        """Save edited draft note."""

    def finalize(self) -> None:
        """Finalize saved draft note."""

    def reload(self) -> None:
        """Reload consultation from server."""

    def _compare_conflict(self) -> None:
        """Load server note comparison."""

    def _add_rx_item(self) -> None:
        """Add medication line."""

    def _remove_rx_item(self) -> None:
        """Remove medication line."""

    def _move_rx_item(self, delta: int) -> None:
        """Reorder medication line."""

    def _issue_rx(self) -> None:
        """Issue ordered prescription."""

    def _amend_entry(self, reason: str, replacement_content: str) -> None:
        """Append immutable amendment."""

    def _open_selected_history(self) -> None:
        """Open selected history entry."""

    def _apply_filters(self) -> None:
        """Filter lists."""

    def _clear_filter(self) -> None:
        """Clear list filter."""

    def _confirm_services_for_billing(self) -> None:
        """Confirm billing services."""

    def _on_note_edited(self) -> None:
        """Mark draft dirty after edits."""


def build_panel_callbacks(panel: _CallbackPanel) -> LayoutCallbacks:
    """Wire all UI widget callbacks cleanly to ``ClinicalPanel`` methods."""
    return LayoutCallbacks(
        on_start_visit=panel._on_start_clicked,
        on_save_note=panel.save,
        on_finalize=panel.finalize,
        on_reload=panel.reload,
        on_compare_conflict=panel._compare_conflict,
        on_add_rx=panel._add_rx_item,
        on_remove_rx=panel._remove_rx_item,
        on_move_rx_up=lambda: panel._move_rx_item(-1),
        on_move_rx_down=lambda: panel._move_rx_item(1),
        on_issue_rx=panel._issue_rx,
        on_amend=panel._amend_entry,
        on_open_entry=panel._open_selected_history,
        on_filter_changed=panel._apply_filters,
        on_clear_filter=panel._clear_filter,
        on_confirm_services=panel._confirm_services_for_billing,
        on_note_edited=panel._on_note_edited,
    )


def add_rx_from_widgets(widgets: ClinicalWidgets, presenter: ClinicalPresenter) -> None:
    """Validate prescription builder fields and append an ordered item."""
    item, bad_field, message = parse_prescription_form(widgets.read_rx_form())
    if item is None:
        widgets.rx_error_var.set(message or "Invalid prescription input.")
        if bad_field and bad_field in widgets.rx_entries:
            widgets.rx_entries[bad_field].focus_set()
        return
    widgets.clear_rx_form()
    presenter.add_prescription_item(item)


def confirm_and_finalize(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    confirm: ConfirmCallback,
    *,
    epoch: int,
    visit_token: int,
    is_current_context: Callable[[], bool],
    refresh_chrome: Callable[[], None],
    run_write: Callable[[str, Callable[[], Awaitable[object]]], None],
) -> None:
    """Enforce saved-draft match before and after confirmation dialog before finalizing."""
    obs = finalize_snapshot(presenter.state, epoch=epoch, visit_token=visit_token)
    if obs is None:
        return
    editor_text = widgets.view_frame.note_text.get("1.0", "end-1c")
    if presenter.state.dirty or editor_text != obs[4]:
        presenter.state = replace(presenter.state, local_note=editor_text, dirty=True)
        refresh_chrome()
        widgets.set_status("[! Error] Save your draft edits before finalizing", "warning")
        widgets.view_frame.save_btn.focus_set()
        return
    msg = f"Finalize consultation v{obs[3]}? Finalized notes are read-only."
    if not confirm("Finalize Note", msg):
        return
    after_txt = widgets.view_frame.note_text.get("1.0", "end-1c")
    if not is_current_context() or not finalize_matches_snapshot(
        presenter.state, obs, epoch=epoch, visit_token=visit_token, editor_text=after_txt
    ):
        widgets.set_status(
            "[! Error] Draft changed during confirmation — save before finalizing", "warning"
        )
        refresh_chrome()
        return
    run_write("[Saving…] Finalizing consultation", presenter.finalize_current)


def amend_selected_entry(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    selected_history_id: UUID | None,
    confirm: ConfirmCallback,
    reason: str,
    replacement_content: str,
    run_write: Callable[[str, Callable[[], Awaitable[object]]], None],
) -> None:
    """Validate and confirm an append-only correction on the selected entry."""
    entry_hist = presenter.state.entry_history
    target_id = entry_hist.original.id if entry_hist else selected_history_id
    err = validate_amendment_inputs(target_id, reason, replacement_content)
    if err is not None or target_id is None:
        widgets.set_status(err or "[! Error] Open an entry first", "error")
        return
    msg = "Append immutable correction while preserving original clinical entry?"
    if confirm("Add Correction", msg):
        run_write(
            "[Saving…] Appending correction",
            lambda: presenter.append_amendment(target_id, reason, replacement_content),
        )


def open_selected_history_entry(
    widgets: ClinicalWidgets,
    visible_history: tuple[ClinicalEntrySummary, ...],
    submit_read: Callable[[Callable[[], Awaitable[object]]], None],
    load_entry: Callable[[UUID], Awaitable[object]],
) -> UUID | None:
    """Read selected history row and load its original entry plus amendments."""
    sel = selected_indices(widgets.history_list)
    if not sel:
        widgets.set_status("[! Error] Select a patient history entry first", "error")
        return None
    entry_id = visible_history[sel[0]].entry_id
    widgets.set_status("[Refreshing…] Loading entry corrections", "info")
    submit_read(lambda: load_entry(entry_id))
    return entry_id


async def fetch_patient_lists(presenter: ClinicalPresenter, patient_id: UUID | None) -> None:
    """Load patient history and clinic catalogue sequentially."""
    if patient_id is not None:
        if (await presenter.load_patient_history(patient_id)).error_code is not None:
            return
    await presenter.load_services()


async def fetch_encounter_and_lists(
    presenter: ClinicalPresenter,
    patient_id: UUID,
    appointment_id: UUID,
    consultation_id: UUID,
) -> None:
    """Load authorized consultation checking patient/appointment match, then bounded lists."""
    res = await presenter.load_consultation(
        consultation_id,
        expected_appointment_id=appointment_id,
        expected_patient_id=patient_id,
    )
    if res.error_code is None and (presenter.is_current is None or presenter.is_current()):
        await fetch_patient_lists(presenter, patient_id)


async def verify_and_fetch_visit_lists(
    presenter: ClinicalPresenter,
    patient_id: UUID,
    appointment_id: UUID,
) -> None:
    """Verify checked-in encounter assignment before loading patient history and services."""
    ok, err = await verify_visit_step(
        presenter.client.transport,
        patient_id=patient_id,
        appointment_id=appointment_id,
        consultation_id=None,
        is_current=presenter.is_current,
    )
    if not ok:
        if err is not None:
            presenter.reset_context(status_key=err[0], error_code=err[1])
        return
    await fetch_patient_lists(presenter, patient_id)


def refresh_workspace(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    hint: ChangeHint | None,
    submit_read: Callable[..., None],
    *,
    is_active: Callable[[], bool],
) -> None:
    """Refetch permitted clinical resources after reconnect or authorized hint."""
    state = presenter.state
    if state.consultation is None and state.patient_id is None and state.entry_history is None:
        return
    widgets.set_status("[Refreshing…] Synchronizing clinical workspace", "info")

    async def _work() -> str:
        """Refresh presenter safely without overwriting unsaved drafts."""
        await presenter.handle_change_hint(hint)
        return format_hint_label(hint)

    def _announce(message: str) -> None:
        """Show completion only when still active without errors or conflicts."""
        cur = presenter.state
        if is_active() and not cur.error_code and not cur.stale_conflict:
            widgets.set_status(f"[Saved] {message}", "success")

    submit_read(_work, on_complete=_announce)


def _resolve_handoff_selection[SelT: SelectionLike](
    state: ClinicalViewState,
    current_selection: SelT,
    visible_services: tuple[ServiceSnapshot, ...],
    indices: tuple[int, ...],
    confirm: ConfirmCallback,
    *,
    is_valid_now: Callable[[UUID], bool],
) -> tuple[tuple[UUID, ...], SelT] | None:
    """Validate finalized encounter & services, confirm with operator and build selection."""
    chosen = tuple(dict.fromkeys(visible_services[idx].service_id for idx in indices))
    cons = state.consultation
    if cons is None:
        return None
    msg = f"Publish {len(chosen)} service reference(s) for billing? No notes are sent."
    if not confirm("Confirm Services for Billing", msg) or not is_valid_now(cons.consultation_id):
        return None
    handoff = build_service_handoff_selection(
        current_selection,
        patient_id=state.patient_id or cons.appointment_id,
        appointment_id=cons.appointment_id,
        consultation_id=cons.consultation_id,
        service_ids=chosen,
    )
    return chosen, handoff


def confirm_billing_handoff[SelT: SelectionLike](
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    host: HostLike[SelT],
    visible_services: tuple[ServiceSnapshot, ...],
    confirm: ConfirmCallback,
    *,
    epoch: int,
    visit_token: int,
    is_open: Callable[[], bool],
) -> None:
    """Validate finalized encounter and publish distinct services plus real consultation_id."""
    state = presenter.state
    err = validate_handoff_preconditions(state)
    if err is not None:
        widgets.set_status(err, "error")
        return
    indices = selected_indices(widgets.services_list)
    if not indices:
        widgets.set_status("[! Error] Select at least one active service", "error")
        return
    result = _resolve_handoff_selection(
        state,
        host.current(),
        visible_services,
        indices,
        confirm,
        is_valid_now=lambda cid: (
            is_open()
            and host.session.epoch == epoch
            and presenter.state.consultation is not None
            and presenter.state.consultation.consultation_id == cid
            and presenter.state.patient_id is not None
        ),
    )
    if result is None:
        return
    chosen, handoff = result
    presenter.set_selected_services(chosen)
    host.select(handoff)
    widgets.set_status(f"[Saved] Confirmed {len(chosen)} service ID(s)", "success")


def sync_panel_widgets(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    state: ClinicalViewState | None,
    *,
    clear: bool,
    command_in_flight: bool,
    selected_history_id: UUID | None,
    reset: tuple[str, str] | None = None,
    status: tuple[str, StatusKind] | None = None,
) -> tuple[tuple[ClinicalEntrySummary, ...], tuple[ServiceSnapshot, ...]]:
    """Synchronize presenter, widget buffers, chrome, filters and status safely."""
    if reset is not None:
        presenter.reset_context(status_key=reset[0], error_code=reset[1])
        widgets.clear_all(presenter.state)
    elif state is not None:
        if clear:
            widgets.clear_all(state)
        else:
            widgets.render_preserving_cursor(state)
    widgets.apply_chrome(
        presenter.state,
        command_in_flight=command_in_flight,
        selected_history_id=selected_history_id,
    )
    lists = widgets.filter_lists(presenter.state)
    if status is not None:
        widgets.set_status(status[0], status[1])
    return lists


def start_visit_consultation(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    note: str,
    run_write: Callable[[str, Callable[[], Awaitable[object]]], None],
) -> None:
    """Validate checked-in context and start draft consultation safely."""
    state = presenter.state
    if state.consultation is not None or state.loading or state.error_code is not None:
        return
    appt_id, patient_id = state.appointment_id, state.patient_id
    err = validate_start_context(patient_id, appt_id)
    if err is not None or appt_id is None or patient_id is None:
        widgets.set_status(err or "[! Error] Select patient & appointment", "error")
        return
    try:
        widgets.validate_start_note(note)
    except ValidationError:
        return
    run_write(
        "[Saving…] Starting consultation",
        lambda: presenter.start_consultation(appt_id, note, patient_id=patient_id),
    )


def issue_prescription_action(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    confirm: ConfirmCallback,
    run_write: Callable[[str, Callable[[], Awaitable[object]]], None],
) -> None:
    """Validate draft prescription lines and confirm before issuing."""
    err = validate_issue_rx_preconditions(presenter.state)
    if err is not None:
        widgets.set_status(err, "error")
        return
    count = len(presenter.state.prescription_items)
    if confirm("Issue Prescription", f"Issue prescription with {count} item(s)?"):
        run_write("[Saving…] Issuing prescription", presenter.issue_prescription)


def _reset_for_load(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    *,
    patient_id: UUID | None,
    appointment_id: UUID | None,
    status: str | None = None,
) -> None:
    """Reset presenter and widgets before starting a background context load."""
    presenter.reset_context(
        patient_id=patient_id,
        appointment_id=appointment_id,
        status_key="clinical.ui.loading" if patient_id else "clinical.ui.idle",
        loading=patient_id is not None,
    )
    widgets.clear_all(presenter.state)
    if status is not None:
        widgets.set_status(status, "info")


def dispatch_open_visit(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    appointment_id: UUID,
    patient_id: UUID,
    submit_read: Callable[[Callable[[], Awaitable[object]]], None],
) -> None:
    """Prepare checked-in appointment view, verify assignment and fetch lists."""
    _reset_for_load(
        widgets,
        presenter,
        patient_id=patient_id,
        appointment_id=appointment_id,
        status="[Refreshing…] Verifying visit and loading patient lists",
    )
    submit_read(lambda: verify_and_fetch_visit_lists(presenter, patient_id, appointment_id))


def dispatch_selection_load(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    value: SelectionLike,
    *,
    submit_read: Callable[[Callable[[], Awaitable[object]]], None],
    sync_view: Callable[[tuple[str, str]], None],
) -> None:
    """Load selected consultation/visit/patient read path cleanly after context reset."""
    pid, appt_id, cid = value.patient_id, value.appointment_id, value.consultation_id
    _reset_for_load(widgets, presenter, patient_id=pid, appointment_id=appt_id)
    presenter.set_selected_services(value.service_ids)
    if pid is None:
        return
    if cid is not None:
        if appt_id is None:
            sync_view(("clinical.ui.context_mismatch", "CONTEXT_MISMATCH"))
            return
        widgets.set_status("[Refreshing…] Verifying and loading consultation", "info")
        submit_read(lambda: fetch_encounter_and_lists(presenter, pid, appt_id, cid))
    elif appt_id is not None:
        dispatch_open_visit(widgets, presenter, appt_id, pid, submit_read)
    else:
        submit_read(lambda: fetch_patient_lists(presenter, pid))


def save_visit_draft(
    widgets: ClinicalWidgets,
    presenter: ClinicalPresenter,
    note: str,
    start_fn: Callable[[str], None],
    run_write: Callable[[str, Callable[[], Awaitable[object]]], None],
) -> None:
    """Save current consultation draft note or trigger deliberate start when unstarted."""
    if presenter.state.consultation is None:
        start_fn(note)
        return
    if not note.strip():
        widgets.set_status("[! Error] Clinical note cannot be blank", "error")
        widgets.view_frame.note_text.focus_set()
        return
    run_write("[Saving…] Saving draft note", lambda: presenter.save_draft(note))
