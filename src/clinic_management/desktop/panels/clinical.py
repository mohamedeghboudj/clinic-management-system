"""Sprint 3 clinical care and history panel implementing M1's ``Panel`` contract."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.visit import ChangeHint, ServiceSnapshot
from clinic_management.desktop.clients.clinical import ClinicalApiClient
from clinic_management.desktop.panels._clinical_actions import (
    add_rx_from_widgets,
    amend_selected_entry,
    build_panel_callbacks,
    confirm_and_finalize,
    confirm_billing_handoff,
    fetch_encounter_and_lists,
    fetch_patient_lists,
    issue_prescription_action,
    open_selected_history_entry,
    refresh_workspace,
    start_visit_consultation,
    sync_panel_widgets,
)
from clinic_management.desktop.panels._clinical_dispatch import (
    ConfirmCallback,
    EpochGuardedViewPort,
    PanelJobTracker,
    apply_panel_state,
    break_widget_cycles,
    collect_widget_nodes,
    default_confirm,
    run_panel_failure,
    same_encounter_selection,
    should_prompt_before_leave,
)
from clinic_management.desktop.panels._clinical_helpers import (
    HostLike,
    SelectionLike,
    StatusKind,
    selected_indices,
)
from clinic_management.desktop.panels._clinical_layout import (
    ClinicalWidgets,
    build_clinical_layout,
)
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.domain.clinical.enums import ConsultationStatus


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

        self.widgets: ClinicalWidgets = build_clinical_layout(parent, build_panel_callbacks(self))
        self.view_frame = self.widgets.view_frame
        self._viewport = EpochGuardedViewPort(self)
        self._presenter = ClinicalPresenter(
            client=ClinicalApiClient(host.session.client),
            view=self._viewport,
            is_current=self._viewport.is_current,
        )
        self.widgets.bind_shortcuts(
            on_ctrl_f=self._focus_filter,
            on_escape=self._on_escape,
            on_configure=self._on_resize,
            on_note_edited=self._on_note_edited,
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

    def can_leave(self, target: SelectionLike) -> bool:
        """Ask once before switching away from unsaved clinical draft edits."""
        if self.closed or not self._shown_once:
            return True
        self._on_note_edited()
        editor_text = self.view_frame.note_text.get("1.0", "end-1c")
        if not should_prompt_before_leave(
            self._presenter.state, target, editor_text, expired=self._session_expired
        ):
            return True
        msg = "Switching encounter or leaving this panel will discard unsaved edits. Continue?"
        return self._confirm("Discard unsaved draft?", msg)

    def show(self, value: SelectionLike) -> None:
        """Apply shared selection changes without triggering unrequested writes."""
        if self.closed:
            return
        current = self._presenter.state
        if self._shown_once and same_encounter_selection(current, value):
            if value.service_ids != current.selected_service_ids:
                self._presenter.set_selected_services(value.service_ids)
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
            self._load_context_with_consultation(
                value.patient_id, value.appointment_id, value.consultation_id
            )
        elif value.appointment_id is not None:
            self.open_visit(value.appointment_id, value.patient_id)
        else:
            self._submit_read(lambda: fetch_patient_lists(self._presenter, value.patient_id))

    def _load_context_with_consultation(
        self, patient_id: UUID, appointment_id: UUID | None, consultation_id: UUID
    ) -> None:
        """Fetch consultation and validate encounter consistency before loading history."""
        if appointment_id is None:
            self.sync_panel_view(
                None, clear=True, reset=("clinical.ui.context_mismatch", "CONTEXT_MISMATCH")
            )
            return
        self.widgets.set_status("[Refreshing…] Loading consultation and history", "info")
        self._submit_read(
            lambda: fetch_encounter_and_lists(
                self._presenter, patient_id, appointment_id, consultation_id
            )
        )

    def _is_same_visit(self, epoch: int, visit_token: int) -> bool:
        """Return True when panel, session epoch and visit token match an earlier snapshot."""
        return (
            not self.closed
            and self.host.session.epoch == epoch
            and (self.epoch, self.visit_token) == (epoch, visit_token)
        )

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
        self._submit_read(lambda: fetch_patient_lists(self._presenter, patient_id))

    def _on_start_clicked(self) -> None:
        """Handle deliberate Start Consultation click with inline text validation."""
        self.start(self.view_frame.note_text.get("1.0", "end-1c"))

    def start(self, note: str) -> None:
        """Create a consultation deliberately for the active checked-in appointment."""
        if not self.closed and not self._command_in_flight:
            start_visit_consultation(self.widgets, self._presenter, note, self._run_write)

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
        """Finalize saved draft consultation only after explicit current confirmation."""
        if self.closed or self._command_in_flight:
            return
        obs_epoch, obs_visit = self.epoch, self.visit_token
        confirm_and_finalize(
            self.widgets,
            self._presenter,
            self._confirm,
            epoch=obs_epoch,
            visit_token=obs_visit,
            is_current_context=lambda: (
                not self._command_in_flight and self._is_same_visit(obs_epoch, obs_visit)
            ),
            refresh_chrome=self._refresh_chrome,
            run_write=self._run_write,
        )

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
        if not self.closed:
            add_rx_from_widgets(self.widgets, self._presenter)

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
        if not self.closed and not self._command_in_flight:
            issue_prescription_action(self.widgets, self._presenter, self._confirm, self._run_write)

    def _open_selected_history(self) -> None:
        """Load original immutable entry and chronological corrections for selected row."""
        if not self.closed:
            chosen = open_selected_history_entry(
                self.widgets,
                self._visible_history,
                self._submit_read,
                self._presenter.load_entry_corrections,
            )
            if chosen is not None:
                self._selected_history_id = chosen

    def _amend_entry(self, reason: str, replacement_content: str) -> None:
        """Confirm and append an immutable clinical correction."""
        if not self.closed and not self._command_in_flight:
            amend_selected_entry(
                self.widgets,
                self._presenter,
                self._selected_history_id,
                self._confirm,
                reason,
                replacement_content,
                self._run_write,
            )

    def _confirm_services_for_billing(self) -> None:
        """Publish encounter IDs and distinct confirmed service UUIDs without clinical text."""
        if self.closed:
            return
        obs_epoch, obs_visit = self.epoch, self.visit_token
        confirm_billing_handoff(
            self.widgets,
            self._presenter,
            self.host,
            self._visible_services,
            self._confirm,
            epoch=obs_epoch,
            visit_token=obs_visit,
            is_open=lambda: self._is_same_visit(obs_epoch, obs_visit),
        )

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refetch permitted clinical views on hint or reconnect without creating visits."""
        if not self.closed and self.host.session.epoch == self.epoch:
            refresh_workspace(
                self.widgets,
                self._presenter,
                hint,
                self._submit_read,
                is_active=lambda: not self.closed,
            )

    def _submit_read(
        self,
        work: Callable[[], Awaitable[object]],
        *,
        on_complete: Callable[[str], None] | None = None,
    ) -> None:
        """Submit non-mutating async read tracked by epoch and visit token."""
        exp_epoch, exp_visit = self.epoch, self.visit_token

        def _done(result: object) -> None:
            """Complete read on Tk if epoch and visit match."""
            if not self.closed and self.host.session.epoch == exp_epoch:
                if self.visit_token == exp_visit and on_complete and isinstance(result, str):
                    on_complete(result)

        self._submit_tracked(exp_epoch, exp_visit, work, _done)

    def _run_write(self, pending_label: str, work: Callable[[], Awaitable[object]]) -> None:
        """Guard a write command against duplicate submissions until completion."""
        self._command_in_flight = True
        self.widgets.set_write_controls(
            self._presenter.state, enabled=False, selected_history_id=self._selected_history_id
        )
        self.widgets.set_status(pending_label, "info")
        exp_epoch, exp_visit = self.epoch, self.visit_token

        def _done(_result: object = None) -> None:
            """Restore command availability once write completes on Tk."""
            self._command_in_flight = False
            if not self.closed and self.host.session.epoch == exp_epoch:
                self._refresh_chrome()

        self._submit_tracked(exp_epoch, exp_visit, work, _done)

    def _submit_tracked(
        self,
        exp_epoch: int,
        exp_visit: int,
        work: Callable[[], Awaitable[object]],
        on_done: Callable[[object], None],
    ) -> None:
        """Schedule guarded async work releasing command lock safely on errors."""

        def _on_err(code: str | Exception) -> None:
            """Restore controls and display safe recovery status."""
            self._command_in_flight = False
            run_panel_failure(self, code, exp_epoch=exp_epoch, exp_visit=exp_visit)

        self._tracker.submit_guarded(
            self.host.jobs,
            epoch=exp_epoch,
            visit_token=exp_visit,
            work=work,
            on_done=on_done,
            on_error=_on_err,
        )

    def _cancel_all_jobs(self) -> None:
        """Cancel all tracked pending background reads/writes."""
        self._tracker.cancel_all()
        self._command_in_flight = False

    def mark_expired(self) -> bool:
        """Record first expiration on Tk; return True only on first transition."""
        if self._session_expired:
            return False
        self._session_expired = True
        return True

    def sync_panel_view(
        self,
        state: ClinicalViewState | None,
        *,
        clear: bool,
        reset: tuple[str, str] | None = None,
        status: tuple[str, StatusKind] | None = None,
    ) -> None:
        """Synchronize presenter, widget buffers, chrome, filters and status safely."""
        self._visible_history, self._visible_services = sync_panel_widgets(
            self.widgets,
            self._presenter,
            state,
            clear=clear,
            command_in_flight=self._command_in_flight,
            selected_history_id=self._selected_history_id,
            reset=reset,
            status=status,
        )

    def apply_state(
        self, state: ClinicalViewState, *, expected_epoch: int, expected_visit: int
    ) -> None:
        """Update Tk widgets on the main thread when epoch and visit are still current."""
        apply_panel_state(self, state, expected_epoch=expected_epoch, expected_visit=expected_visit)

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
        self._viewport.release()
        self._presenter.reset_context(status_key="clinical.ui.closed")
        self.widgets.clear_all(self._presenter.state)
        self.widgets.release()
        nodes = collect_widget_nodes(self.widgets.root)
        self.widgets.root.destroy()
        break_widget_cycles(nodes, self.widgets.root)


def mount(parent: tk.Misc, host: HostLike) -> ClinicalPanel:
    """Mount M4's clinical panel into an M1 host container and render initial selection."""
    panel = ClinicalPanel(parent, host)
    panel.show(host.current())
    return panel
