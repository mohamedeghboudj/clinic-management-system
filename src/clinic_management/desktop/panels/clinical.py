"""Sprint 3 clinical care and history panel implementing M1's ``Panel`` contract."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.visit import ChangeHint, ServiceSnapshot
from clinic_management.desktop.clients.clinical import ClinicalApiClient
from clinic_management.desktop.panels._clinical_helpers import (
    DENIED_OR_UNAVAILABLE_CODES,
    ConfirmCallback,
    EpochGuardedViewPort,
    HostLike,
    PanelJobTracker,
    SelectionLike,
    default_confirm,
    format_hint_label,
    parse_prescription_form,
    replace_selection_services,
    selected_indices,
)
from clinic_management.desktop.panels._clinical_layout import (
    ClinicalWidgets,
    LayoutCallbacks,
    build_clinical_layout,
)
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.shared.errors import ValidationError


class ClinicalPanel:
    """Authorized clinical documentation, prescription and amendment panel."""

    def __init__(
        self,
        parent: tk.Misc,
        host: HostLike,
        *,
        confirm: ConfirmCallback | None = None,
    ) -> None:
        """Construct widgets, presenter, keyboard bindings and job tracking."""
        self.host = host
        self.epoch = host.session.epoch
        self.visit_token = 0
        self.closed = False
        self._confirm = confirm or default_confirm
        self._shown_once = False
        self._command_in_flight = False
        self._session_expired = False
        self._tracker = PanelJobTracker()
        self._visible_history: tuple[ClinicalEntrySummary, ...] = ()
        self._visible_services: tuple[ServiceSnapshot, ...] = ()
        self._selected_history_id: UUID | None = None

        callbacks = LayoutCallbacks(
            on_start_visit=self._on_start_clicked,
            on_save_note=self.save,
            on_finalize=self.finalize,
            on_reload=self.reload,
            on_compare_conflict=self._compare_conflict,
            on_add_rx=self._add_rx_item,
            on_remove_rx=self._remove_rx_item,
            on_move_rx_up=lambda: self._move_rx_item(-1),
            on_move_rx_down=lambda: self._move_rx_item(1),
            on_issue_rx=self._issue_rx,
            on_amend=self._amend_entry,
            on_open_entry=self._open_selected_history,
            on_filter_changed=self._apply_filters,
            on_clear_filter=self._clear_filter,
            on_confirm_services=self._confirm_services_for_billing,
            on_note_edited=self._on_note_edited,
        )
        self.widgets: ClinicalWidgets = build_clinical_layout(parent, callbacks)
        self.view_frame = self.widgets.view_frame
        self._presenter = ClinicalPresenter(
            client=ClinicalApiClient(host.session.client),
            view=EpochGuardedViewPort(self),
        )
        self.widgets.bind_shortcuts(
            on_ctrl_f=self._focus_filter,
            on_escape=self._on_escape,
            on_configure=self._on_resize,
        )

    @property
    def frame(self) -> tk.Misc:
        """Expose top-level Tk container widget."""
        return self.widgets.root

    @property
    def state(self) -> ClinicalViewState:
        """Expose latest immutable presenter view state."""
        return self._presenter.state

    def _focus_filter(self, _event: object = None) -> str:
        """Focus the active history and service filter box."""
        if not self.closed:
            self.widgets.filter_entry.focus_set()
        return "break"

    def _on_escape(self, _event: object = None) -> str:
        """Clear non-destructive filter text on Escape."""
        if not self.closed and self.widgets.filter_var.get():
            self._clear_filter()
        return "break"

    def _on_resize(self, event: tk.Event[tk.Misc]) -> None:
        """Respond to container resize events by adjusting column/row stacking."""
        if not self.closed and event.widget is self.widgets.root:
            self.set_responsive_width(event.width)

    def set_responsive_width(self, width: int) -> None:
        """Stack secondary lists under the primary note editor at narrow widths."""
        if not self.closed:
            self.widgets.set_responsive_width(width)

    def show(self, value: SelectionLike) -> None:
        """Apply shared selection changes without triggering unrequested writes."""
        if self.closed:
            return
        current = self._presenter.state
        same_patient = value.patient_id == current.patient_id
        same_appt = value.appointment_id == current.appointment_id
        cur_cons_id = current.consultation.consultation_id if current.consultation else None
        same_cons = value.consultation_id == cur_cons_id
        if self._shown_once and same_patient and same_appt and same_cons:
            if value.service_ids != current.selected_service_ids:
                self._presenter.set_selected_services(value.service_ids)
            return
        if self._shown_once and not same_patient and current.dirty and value.patient_id is not None:
            msg = "Switching patient will discard unsaved clinical note edits. Continue?"
            if not self._confirm("Discard unsaved draft?", msg):
                return
        self._shown_once = True
        self._cancel_all_jobs()
        self.visit_token += 1
        self._selected_history_id = None
        self._presenter.reset_context(
            patient_id=value.patient_id,
            appointment_id=value.appointment_id,
            status_key="clinical.ui.loading" if value.patient_id else "clinical.ui.idle",
        )
        self.widgets.clear_all(self._presenter.state)
        self._presenter.set_selected_services(value.service_ids)
        if value.patient_id is None:
            return
        if value.consultation_id is not None:
            self._load_context_with_consultation(value.patient_id, value.consultation_id)
        elif value.appointment_id is not None:
            self.open_visit(value.appointment_id, value.patient_id)
        else:
            self._submit_read(lambda: self._load_patient_lists(value.patient_id))

    def _load_context_with_consultation(self, patient_id: UUID, consultation_id: UUID) -> None:
        """Fetch existing consultation alongside bounded patient history and services."""
        self.widgets.set_status("[Refreshing…] Loading consultation and history", "info")

        async def _work() -> None:
            """Load consultation, then bounded lists unless access was denied."""
            res = await self._presenter.load_consultation(consultation_id)
            if res.error_code is None:
                await self._load_patient_lists(patient_id)

        self._submit_read(_work)

    async def _load_patient_lists(self, patient_id: UUID | None) -> None:
        """Fetch patient history and clinic catalogue cleanly."""
        if patient_id is not None:
            if (await self._presenter.load_patient_history(patient_id)).error_code is not None:
                return
        await self._presenter.load_services()

    def open_visit(self, appointment_id: UUID, patient_id: UUID) -> None:
        """Prepare the panel for a checked-in appointment without creating a draft yet."""
        if self.closed:
            return
        self.visit_token += 1
        self._presenter.reset_context(
            patient_id=patient_id,
            appointment_id=appointment_id,
            status_key="clinical.ui.appointment_ready",
        )
        self.widgets.clear_all(self._presenter.state)
        self.widgets.set_status("[Refreshing…] Loading patient history and services", "info")
        self._submit_read(lambda: self._load_patient_lists(patient_id))

    def _on_start_clicked(self) -> None:
        """Handle deliberate Start Consultation click with inline text validation."""
        note = self.view_frame.note_text.get("1.0", "end-1c")
        self.start(note)

    def start(self, note: str) -> None:
        """Create a consultation deliberately for the active checked-in appointment."""
        if self.closed or self._command_in_flight:
            return
        appt_id = self._presenter.state.appointment_id
        patient_id = self._presenter.state.patient_id
        if appt_id is None or patient_id is None:
            self.widgets.set_status("[! Error] Select patient & checked-in appointment", "error")
            return
        try:
            self.widgets.validate_start_note(note)
        except ValidationError:
            return
        self._run_write(
            "[Saving…] Starting consultation",
            lambda: self._presenter.start_consultation(appt_id, note, patient_id=patient_id),
        )

    def save(self, note: str) -> None:
        """Save draft note at the observed version; preserve local edits on conflict."""
        if self.closed or self._command_in_flight:
            return
        if self._presenter.state.consultation is None:
            self.start(note)
            return
        if not note.strip():
            self.widgets.set_status("[! Error] Clinical note cannot be blank", "error")
            self.view_frame.note_text.focus_set()
            return
        self._run_write("[Saving…] Saving draft note", lambda: self._presenter.save_draft(note))

    def finalize(self) -> None:
        """Finalize consultation only after explicit user confirmation."""
        if self.closed or self._command_in_flight:
            return
        cons = self._presenter.state.consultation
        if cons is None or cons.status is not ConsultationStatus.DRAFT:
            return
        msg = (
            f"Finalize consultation v{cons.version}? "
            "Finalized notes are read-only; edits use amendments."
        )
        if not self._confirm("Finalize Note", msg):
            return
        self._run_write("[Saving…] Finalizing consultation", self._presenter.finalize_current)

    def reload(self) -> None:
        """Reload authoritative consultation state from the server."""
        if self.closed:
            return
        cons = self._presenter.state.consultation
        if cons is None:
            return
        self.widgets.set_status("[Refreshing…] Reloading consultation from server", "info")
        self._submit_read(lambda: self._presenter.load_consultation(cons.consultation_id))

    def _compare_conflict(self) -> None:
        """Fetch latest server note for side-by-side comparison while keeping unsaved draft."""
        if self.closed or self._presenter.state.consultation is None:
            return
        self.widgets.set_status("[Refreshing…] Fetching server version for comparison", "info")
        self._submit_read(self._presenter.inspect_server_conflict)

    def _on_note_edited(self) -> None:
        """Track dirty draft state without rewriting widget text or stealing cursor."""
        if self.closed:
            return
        cons = self._presenter.state.consultation
        if cons is None or cons.status is not ConsultationStatus.DRAFT:
            return
        current_text = self.view_frame.note_text.get("1.0", "end-1c")
        if current_text != self._presenter.state.local_note:
            was_dirty = self._presenter.state.dirty
            self._presenter.state = replace(
                self._presenter.state, local_note=current_text, dirty=True
            )
            if not was_dirty:
                self._refresh_chrome()

    def _add_rx_item(self) -> None:
        """Validate prescription builder fields and append an ordered item."""
        if self.closed:
            return
        item, bad_field, message = parse_prescription_form(self.widgets.read_rx_form())
        if item is None:
            self.widgets.rx_error_var.set(message or "Invalid prescription input.")
            if bad_field and bad_field in self.widgets.rx_entries:
                self.widgets.rx_entries[bad_field].focus_set()
            return
        self.widgets.clear_rx_form()
        self._presenter.add_prescription_item(item)

    def _remove_rx_item(self) -> None:
        """Remove currently selected draft medication line."""
        selection = selected_indices(self.view_frame.rx_list)
        if selection:
            self._presenter.remove_prescription_item(selection[0])

    def _move_rx_item(self, delta: int) -> None:
        """Reorder selected prescription line up or down."""
        selection = selected_indices(self.view_frame.rx_list)
        if selection:
            self._presenter.move_prescription_item(selection[0], delta=delta)

    def _issue_rx(self) -> None:
        """Confirm and issue ordered prescription items for the active consultation."""
        if self.closed or self._command_in_flight:
            return
        items = self._presenter.state.prescription_items
        cons = self._presenter.state.consultation
        if cons is None or not items:
            self.widgets.set_status("[! Error] Load a visit and add at least one item", "error")
            return
        ok = self._confirm(
            "Issue Prescription",
            f"Issue prescription with {len(items)} ordered item(s) for this visit?",
        )
        if ok:
            self._run_write("[Saving…] Issuing prescription", self._presenter.issue_prescription)

    def _open_selected_history(self) -> None:
        """Load original immutable entry and chronological corrections for selected row."""
        if self.closed:
            return
        sel = selected_indices(self.widgets.history_list)
        if not sel:
            self.widgets.set_status("[! Error] Select a patient history entry first", "error")
            return
        entry_id = self._visible_history[sel[0]].entry_id
        self._selected_history_id = entry_id
        self.widgets.set_status("[Refreshing…] Loading entry corrections", "info")
        self._submit_read(lambda: self._presenter.load_entry_corrections(entry_id))

    def _amend_entry(self, reason: str, replacement_content: str) -> None:
        """Confirm and append an immutable clinical correction."""
        if self.closed or self._command_in_flight:
            return
        entry_hist = self._presenter.state.entry_history
        target_id = entry_hist.original.id if entry_hist else self._selected_history_id
        if target_id is None:
            self.widgets.set_status("[! Error] Open an entry before adding a correction", "error")
            return
        if not reason.strip() or not replacement_content.strip():
            self.widgets.set_status("[! Error] Provide both correction reason and text", "error")
            return
        msg = "Append immutable correction while preserving original clinical entry?"
        if self._confirm("Add Correction", msg):
            self._run_write(
                "[Saving…] Appending correction",
                lambda: self._presenter.append_amendment(target_id, reason, replacement_content),
            )

    def _confirm_services_for_billing(self) -> None:
        """Publish distinct confirmed service UUIDs via ``Host.select`` without clinical text."""
        if self.closed:
            return
        indices = selected_indices(self.widgets.services_list)
        if not indices:
            self.widgets.set_status("[! Error] Select at least one active service", "error")
            return
        chosen = tuple(self._visible_services[idx].service_id for idx in indices)
        ok = self._confirm(
            "Confirm Services for Billing",
            f"Publish {len(chosen)} service reference(s) for billing? No notes are sent.",
        )
        if not ok:
            return
        self._presenter.set_selected_services(chosen)
        self.host.select(replace_selection_services(self.host.current(), chosen))
        self.widgets.set_status(
            f"[Saved] Confirmed {len(chosen)} service ID(s) for billing", "success"
        )

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refetch permitted clinical views on hint or reconnect without creating visits."""
        if self.closed or self.host.session.epoch != self.epoch:
            return
        state = self._presenter.state
        if state.consultation is None and state.patient_id is None and state.entry_history is None:
            return
        self.widgets.set_status("[Refreshing…] Synchronizing clinical workspace", "info")

        async def _work() -> str:
            """Refresh presenter safely without stealing edits."""
            await self._presenter.handle_change_hint(hint)
            return format_hint_label(hint)

        self._submit_read(_work, on_complete=self._announce_after_refresh)

    def _announce_after_refresh(self, message: str) -> None:
        """Announce refresh completion only after refetch succeeds without errors."""
        if self.closed or self._presenter.state.error_code or self._presenter.state.stale_conflict:
            return
        self.widgets.set_status(f"[Saved] {message}", "success")

    def _submit_read(
        self,
        work: Callable[[], Awaitable[object]],
        *,
        on_complete: Callable[[str], None] | None = None,
    ) -> None:
        """Submit non-mutating async read tracked by epoch and visit token."""
        expected_epoch = self.epoch
        expected_visit = self.visit_token

        def _done(result: object) -> None:
            """Complete read on Tk if epoch and visit match."""
            if self.closed or self.host.session.epoch != expected_epoch:
                return
            if self.visit_token == expected_visit and on_complete and isinstance(result, str):
                on_complete(result)

        def _error(exc: Exception) -> None:
            """Show safe failure without exposing raw exception text."""
            if not self.closed and self.host.session.epoch == expected_epoch:
                self.widgets.set_status(f"[! Error] {type(exc).__name__}", "error")

        self._tracker.submit(self.host.jobs, work, _done, _error)

    def _run_write(self, pending_label: str, work: Callable[[], Awaitable[object]]) -> None:
        """Guard a write command against duplicate submissions until completion."""
        self._command_in_flight = True
        self.widgets.set_write_controls(
            self._presenter.state, enabled=False, selected_history_id=self._selected_history_id
        )
        self.widgets.set_status(pending_label, "info")
        expected_epoch = self.epoch

        def _finish(_result: object = None) -> None:
            """Restore command availability once write completes on Tk."""
            self._command_in_flight = False
            if not self.closed and self.host.session.epoch == expected_epoch:
                self._refresh_chrome()

        self._tracker.submit(self.host.jobs, work, _finish, _finish)

    def _cancel_all_jobs(self) -> None:
        """Cancel all tracked pending background reads/writes."""
        self._tracker.cancel_all()
        self._command_in_flight = False

    def apply_state(
        self,
        state: ClinicalViewState,
        *,
        expected_epoch: int,
        expected_visit: int,
    ) -> None:
        """Update Tk widgets on the main thread when epoch and visit are still current."""
        if self.closed or self.host.session.epoch != expected_epoch or expected_epoch != self.epoch:
            return
        if (
            self.visit_token != expected_visit
            and state.error_code not in DENIED_OR_UNAVAILABLE_CODES
        ):
            return
        if state.error_code == "UNAUTHENTICATED" and not self._session_expired:
            self._session_expired = True
            self.host.expire()
        if state.error_code in DENIED_OR_UNAVAILABLE_CODES:
            self.widgets.clear_all(state)
        else:
            self.widgets.render_preserving_cursor(state)
        self._refresh_chrome()
        self._apply_filters()

    def _refresh_chrome(self) -> None:
        """Sync header, status banner, conflict box and write controls."""
        self.widgets.apply_chrome(
            self._presenter.state,
            command_in_flight=self._command_in_flight,
            selected_history_id=self._selected_history_id,
        )

    def _clear_filter(self) -> None:
        """Clear filter entry and refresh filtered side lists."""
        self.widgets.filter_var.set("")
        self._apply_filters()

    def _apply_filters(self) -> None:
        """Filter patient history and active services without touching clinical notes."""
        self._visible_history, self._visible_services = self.widgets.filter_lists(
            self._presenter.state
        )

    def close(self) -> None:
        """Idempotently cancel pending jobs, wipe private widgets and release bindings."""
        if self.closed:
            return
        self.closed = True
        self._cancel_all_jobs()
        self._presenter.reset_context(status_key="clinical.ui.closed")
        self.widgets.clear_all(self._presenter.state)
        self.widgets.root.destroy()


def mount(parent: tk.Misc, host: HostLike) -> ClinicalPanel:
    """Mount M4's clinical panel into an M1 host container and render initial selection."""
    panel = ClinicalPanel(parent, host)
    panel.show(host.current())
    return panel
