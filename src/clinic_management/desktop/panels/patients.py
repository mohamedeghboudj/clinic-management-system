"""Sprint 3 patient directory, duplicate review, registration, and selection panel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.desktop.panels._patients_helpers import (
    PAGE_SIZE,
    build_patient_widgets,
    format_patient_row,
    is_auth_error,
    is_permission_error,
    is_unresolved_error,
    normalized_payload_signature,
    relevant_patient_hint,
    safe_patient_message,
    selected_index,
    validate_patient_input,
)
from clinic_management.desktop.presenters.patients import (
    PatientFormInput,
    PatientPresenter,
    PatientWorkspaceState,
)
from clinic_management.domain.shared.errors import ValidationError

if TYPE_CHECKING:
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        Host,
        Panel,
        Selection,
    )


class PatientPanel:
    """Tk patient search, registration, and UUID selection panel for M1's desktop host."""

    def __init__(
        self,
        parent: tk.Misc,
        host: Host,
        *,
        client: PatientApiClient | None = None,
    ) -> None:
        """Bind the patient workspace to an active authenticated host session."""
        self._host = host
        self._epoch = host.session.epoch
        self._clinic_id = host.session.principal.clinic_id
        self._client = client or PatientApiClient(host.session.client)
        self._presenter = PatientPresenter(client=self._client)
        self._closed = False
        self._selection: Selection | None = host.current()

        self._items: tuple[PatientSummary, ...] = ()
        self._duplicate_candidates: tuple[PatientSummary, ...] = ()
        self._next_cursor: str | None = None
        self._current_cursor: str | None = None
        self._active_query = ""
        self._last_submitted_query: str | None = None
        self._search_token = 0
        self._register_token = 0
        self._search_busy = False
        self._register_busy = False
        self._search_cancel: Callable[[], None] | None = None
        self._register_cancel: Callable[[], None] | None = None
        self._pending_key: UUID | None = None
        self._pending_signature: tuple[str, str, str | None, str | None, str | None] | None = None
        self._last_receipt: CommandReceipt | None = None

        self.widgets = build_patient_widgets(
            parent,
            on_search=self.search,
            on_next_page=lambda: self.search(next_page=True),
            on_select_result=self.select_patient_from_results,
            on_register=self.register,
            on_use_existing=self.select_duplicate_candidate,
            on_confirm_new=self.confirm_duplicate_register,
            on_cancel_duplicate=self.cancel_duplicate_warning,
        )
        self.render()

    def _session_matches(self, epoch: int, clinic_id: UUID) -> bool:
        """Return whether the panel is open and bound to the same epoch and clinic."""
        return (
            not self._closed
            and self._host.session.epoch == epoch
            and self._host.session.principal.clinic_id == clinic_id
        )

    def _set_status(self, kind: str, message: str) -> None:
        """Update the accessible status text when the panel is still open."""
        if not self._closed:
            self.widgets.status_var.set(f"[{kind}] {message}")

    def _clear_sensitive_results(self) -> None:
        """Erase patient records, duplicates, and selection display immediately."""
        self._items = ()
        self._duplicate_candidates = ()
        self._next_cursor = None
        self._current_cursor = None
        self._selection = None
        if not self._closed:
            self.widgets.results_list.delete(0, "end")
            self.widgets.duplicate_list.delete(0, "end")
            self.widgets.duplicate_frame.grid_remove()
            self.widgets.selection_var.set("Active patient: None")

    def _clear_registration_form(self) -> None:
        """Clear registration entry fields only after confirmed success or close."""
        if not self._closed:
            self.widgets.given_var.set("")
            self.widgets.family_var.set("")
            self.widgets.phone_var.set("")
            self.widgets.email_var.set("")
            self.widgets.birth_var.set("")

    def _read_form(self) -> PatientFormInput:
        """Read current user-entered registration form values."""
        return PatientFormInput(
            given_name=self.widgets.given_var.get(),
            family_name=self.widgets.family_var.get(),
            phone=self.widgets.phone_var.get(),
            email=self.widgets.email_var.get(),
            birth_date_text=self.widgets.birth_var.get(),
        )

    def _handle_failure_key(self, key: str | None, *, clear_pending: bool) -> None:
        """Apply consistent auth expiration, permission wipe, and safe status mapping."""
        if is_auth_error(key):
            self._clear_sensitive_results()
            self._pending_key = None
            self._pending_signature = None
            self._set_status("Warning", safe_patient_message(key))
            self._host.expire()
            return
        if is_permission_error(key):
            self._clear_sensitive_results()
            self._pending_key = None
            self._pending_signature = None
            self._set_status("Error", safe_patient_message(key))
            self.render()
            return
        if clear_pending and not is_unresolved_error(key):
            self._pending_key = None
            self._pending_signature = None
        kind = "Warning" if is_unresolved_error(key) else "Error"
        self._set_status(kind, safe_patient_message(key))
        self.render()

    def show(self, value: Selection) -> None:
        """Reflect the host's current selection without issuing server writes."""
        if self._closed:
            return
        self._selection = value
        self.render()

    def refresh(self, hint: ChangeHint | None) -> None:
        """Refetch authorized search results when full reload or patient hints arrive."""
        if self._closed or not relevant_patient_hint(hint):
            return
        self._fetch_page(self._active_query, cursor=self._current_cursor)

    def search(self, query: str | None = None, *, next_page: bool = False) -> None:
        """Search patients, resetting the pagination cursor whenever the query changes."""
        if self._closed:
            return
        if query is not None:
            self.widgets.query_var.set(query)
        target = self.widgets.query_var.get().strip()
        if next_page and target == self._last_submitted_query:
            if self._next_cursor is None:
                return
            cursor: str | None = self._next_cursor
        else:
            cursor = None
        self._active_query = target
        self._last_submitted_query = target
        self._current_cursor = cursor
        self._fetch_page(target, cursor=cursor)

    def _fetch_page(self, query: str, *, cursor: str | None) -> None:
        """Submit a bounded paginated patient search off the Tk thread."""
        if self._search_cancel is not None:
            self._search_cancel()
            self._search_cancel = None
        self._search_token += 1
        token = self._search_token
        epoch = self._host.session.epoch
        clinic_id = self._host.session.principal.clinic_id
        self._search_busy = True
        self._set_status("Info", "Loading patients...")
        self.render()

        def on_done(state: PatientWorkspaceState) -> None:
            """Apply search results only for the latest query, clinic, and epoch."""
            if (
                not self._session_matches(epoch, clinic_id)
                or token != self._search_token
                or query != self._active_query
            ):
                return
            self._search_cancel = None
            self._search_busy = False
            if state.error_key is not None:
                self._handle_failure_key(state.error_key, clear_pending=False)
                return
            self._items = state.items
            self._next_cursor = state.next_cursor
            if not state.items:
                self._set_status("Info", "No patients matched your search.")
            else:
                self._set_status("Ready", f"Showing {len(state.items)} patient(s).")
            self.render()

        def on_failed(code: str) -> None:
            """Handle transport-level search errors safely."""
            if (
                not self._session_matches(epoch, clinic_id)
                or token != self._search_token
                or query != self._active_query
            ):
                return
            self._search_cancel = None
            self._search_busy = False
            self._handle_failure_key(code, clear_pending=False)

        self._search_cancel = self._host.jobs.submit(
            lambda: self._presenter.search(query, limit=PAGE_SIZE, cursor=cursor),
            on_done,
            on_failed,
        )

    def register(self, *, confirm_new: bool = False) -> None:
        """Validate, check duplicates, and register a new patient idempotently."""
        if self._closed or self._register_busy:
            return
        form = self._read_form()
        try:
            validate_patient_input(form)
        except ValidationError as exc:
            self._set_status("Error", safe_patient_message(exc.message_key))
            self.render()
            return

        sig = normalized_payload_signature(form)
        if self._pending_key is None or self._pending_signature != sig:
            self._pending_key = uuid4()
            self._pending_signature = sig
        command_key = self._pending_key

        self._register_token += 1
        token = self._register_token
        epoch = self._host.session.epoch
        clinic_id = self._host.session.principal.clinic_id
        self._register_busy = True
        self._set_status("Info", "Saving patient record...")
        self.render()

        def on_done(state: PatientWorkspaceState) -> None:
            """Handle duplicate warnings, unresolved failures, or confirmed registration."""
            if not self._session_matches(epoch, clinic_id) or token != self._register_token:
                return
            self._register_cancel = None
            self._register_busy = False
            self._apply_register_outcome(state)

        def on_failed(code: str) -> None:
            """Preserve idempotency key on transient failure so retry reconciles safely."""
            if not self._session_matches(epoch, clinic_id) or token != self._register_token:
                return
            self._register_cancel = None
            self._register_busy = False
            self._handle_failure_key(code, clear_pending=True)

        self._register_cancel = self._host.jobs.submit(
            lambda: self._presenter.register(form, key=command_key, confirm_new=confirm_new),
            on_done,
            on_failed,
        )

    def _apply_register_outcome(self, state: PatientWorkspaceState) -> None:
        """Update workspace state after a registration worker call returns."""
        if state.error_key == "patient.duplicate.candidates":
            self._duplicate_candidates = state.duplicate_candidates
            self._set_status(
                "Warning",
                "Possible duplicate patients found. Select existing, edit, or confirm new.",
            )
            self.render()
            return
        if state.error_key is not None:
            self._handle_failure_key(state.error_key, clear_pending=True)
            return
        if state.last_receipt is not None:
            self._last_receipt = state.last_receipt
            self._pending_key = None
            self._pending_signature = None
            self._duplicate_candidates = ()
            self._clear_registration_form()
            self._select_uuid(state.last_receipt.resource_id)
            self._set_status("Ready", "Patient registered and selected.")
            self.render()

    def _select_uuid(self, patient_id: UUID) -> None:
        """Publish only the patient UUID through the shared Selection contract."""
        if self._closed:
            return
        current = self._host.current()
        selection = type(current)(patient_id=patient_id)
        self._selection = selection
        self._host.select(selection)
        self._set_status("Ready", f"Selected patient {str(patient_id)[:8]}.")
        self.render()

    def select_patient_from_results(self) -> None:
        """Select the highlighted patient from the directory search results."""
        if self._closed:
            return
        idx = selected_index(self.widgets.results_list)
        if idx is None:
            self._set_status("Warning", "Choose a patient from the search results first.")
            return
        if 0 <= idx < len(self._items):
            self._select_uuid(self._items[idx].patient_id)

    def select_duplicate_candidate(self) -> None:
        """Select an existing duplicate candidate instead of creating a new patient."""
        if self._closed:
            return
        idx = selected_index(self.widgets.duplicate_list)
        if idx is None:
            self._set_status("Warning", "Choose a matching duplicate patient from the list.")
            return
        if 0 <= idx < len(self._duplicate_candidates):
            chosen = self._duplicate_candidates[idx].patient_id
            self._duplicate_candidates = ()
            self._pending_key = None
            self._pending_signature = None
            self._select_uuid(chosen)

    def confirm_duplicate_register(self) -> None:
        """Explicitly confirm creating a distinct patient despite duplicate candidates."""
        self.register(confirm_new=True)

    def cancel_duplicate_warning(self) -> None:
        """Dismiss duplicate confirmation while preserving valid user-entered form data."""
        if self._closed:
            return
        self._duplicate_candidates = ()
        self._pending_key = None
        self._pending_signature = None
        self._set_status("Info", "Duplicate warning dismissed. Form values preserved.")
        self.render()

    def render(self) -> None:
        """Synchronize lists, buttons, duplicate box, and active patient UUID display."""
        if self._closed:
            return
        self.widgets.results_list.delete(0, "end")
        for item in self._items:
            self.widgets.results_list.insert("end", format_patient_row(item))

        self.widgets.next_button.configure(
            state="normal"
            if (self._next_cursor is not None and not self._search_busy)
            else "disabled"
        )
        self.widgets.register_button.configure(
            state="disabled" if self._register_busy else "normal"
        )
        self.widgets.confirm_new_button.configure(
            state="disabled" if self._register_busy else "normal"
        )

        if self._duplicate_candidates:
            self.widgets.duplicate_var.set(
                f"{len(self._duplicate_candidates)} potential match(es) found:"
            )
            self.widgets.duplicate_list.delete(0, "end")
            for cand in self._duplicate_candidates:
                self.widgets.duplicate_list.insert("end", format_patient_row(cand))
            self.widgets.duplicate_frame.grid()
        else:
            self.widgets.duplicate_list.delete(0, "end")
            self.widgets.duplicate_frame.grid_remove()

        pid = self._selection.patient_id if self._selection is not None else None
        self.widgets.selection_var.set(
            f"Active patient: {str(pid)[:8]}" if pid is not None else "Active patient: None"
        )

    def close(self) -> None:
        """Cancel pending jobs, wipe sensitive fields, and destroy panel widgets idempotently."""
        if self._closed:
            return
        self._search_token += 1
        self._register_token += 1
        if self._search_cancel is not None:
            self._search_cancel()
            self._search_cancel = None
        if self._register_cancel is not None:
            self._register_cancel()
            self._register_cancel = None
        self._search_busy = False
        self._register_busy = False
        self._pending_key = None
        self._pending_signature = None
        self._clear_sensitive_results()
        self._clear_registration_form()
        self._closed = True
        try:
            self.widgets.root_frame.destroy()
        except tk.TclError:
            pass


def mount(parent: tk.Misc, host: Host) -> Panel:
    """Create the M2 PatientPanel inside M1's shell container."""
    return PatientPanel(parent, host)
