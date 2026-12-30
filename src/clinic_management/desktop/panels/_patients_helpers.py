"""Validation, safe message mapping, and ttk layout helpers for the patient panel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from tkinter import ttk
from typing import cast

from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.presenters.patients import PatientFormInput
from clinic_management.domain.people.dates import validate_birth_date
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.domain.shared.validation import require_non_empty

PAGE_SIZE = 25

_PATIENT_MESSAGES: dict[str, str] = {
    "patient.name.required": "Given name and family name are required.",
    "validation.empty": "Given name and family name are required.",
    "validation.too_long": "Name exceeds the 100-character limit.",
    "patient.birth_date.invalid": "Birth date must use YYYY-MM-DD format.",
    "person.birth_date.invalid": "Birth date must use YYYY-MM-DD format.",
    "person.birth_date.future": "Birth date cannot be in the future.",
    "contact.phone.invalid": "Enter a valid phone number (e.g. +213555010101 or 0555010101).",
    "contact.email.invalid": "Enter a valid email address.",
    "patient.duplicate.candidates": "Possible duplicate patients found. Review before creating.",
    "ACCESS_DENIED": "Access denied for patient records.",
    "clinic.denied": "Access denied for this clinic.",
    "patient.read.denied": "Access denied for patient records.",
    "patient.write.denied": "Access denied for patient registration.",
    "UNAUTHENTICATED": "Session expired. Sign in again.",
    "auth.required": "Session expired. Sign in again.",
    "auth.session.expired": "Session expired. Sign in again.",
    "api.busy": "Clinic service is busy. Retry with unchanged fields to reconcile.",
    "api.disconnected": "Connection lost. Retry with unchanged fields to check status.",
    "UNAVAILABLE": "Clinic service unavailable. Retry with unchanged fields to reconcile.",
    "api.request.failed": "The server rejected this patient request. Check fields and retry.",
    "IDEMPOTENCY_KEY_REUSED": "Form changed after an unresolved submit; retry with a new attempt.",
}

_AUTH_ERROR_KEYS = frozenset(
    {
        "UNAUTHENTICATED",
        "auth.required",
        "auth.session.expired",
        "auth.session.invalidated",
        "auth.session.revoked",
        "auth.account.disabled",
        "auth.membership.invalid",
    }
)
_PERMISSION_ERROR_KEYS = frozenset(
    {"ACCESS_DENIED", "clinic.denied", "patient.read.denied", "patient.write.denied"}
)
_UNRESOLVED_ERROR_KEYS = frozenset(
    {"api.busy", "api.disconnected", "UNAVAILABLE", "RETRY_EXHAUSTED", "events.disconnected"}
)


def safe_patient_message(key: str | None) -> str:
    """Translate an internal error key into a safe non-disclosing UI message."""
    if key and key in _PATIENT_MESSAGES:
        return _PATIENT_MESSAGES[key]
    return "Patient operation could not be completed. Review inputs and try again."


def is_auth_error(key: str | None) -> bool:
    """Return whether the error key indicates an expired or unauthenticated session."""
    return bool(key and key in _AUTH_ERROR_KEYS)


def is_permission_error(key: str | None) -> bool:
    """Return whether the error key indicates an authorization denial."""
    return bool(key and key in _PERMISSION_ERROR_KEYS)


def is_unresolved_error(key: str | None) -> bool:
    """Return whether the error represents an unresolved/transient transport failure."""
    return bool(key and key in _UNRESOLVED_ERROR_KEYS)


def relevant_patient_hint(hint: ChangeHint | None) -> bool:
    """Determine whether an invalidation hint requires refreshing patient results."""
    return hint is None or "patient" in hint.event_type.lower()


def normalized_payload_signature(
    form: PatientFormInput,
) -> tuple[str, str, str | None, str | None, str | None]:
    """Compute a normalized tuple for detecting form changes before idempotent retries."""
    phone = form.phone.strip() if form.phone and form.phone.strip() else None
    email = form.email.strip().lower() if form.email and form.email.strip() else None
    birth = (
        form.birth_date_text.strip()
        if form.birth_date_text and form.birth_date_text.strip()
        else None
    )
    return (form.given_name.strip(), form.family_name.strip(), phone, email, birth)


def validate_patient_input(
    form: PatientFormInput,
    *,
    reference_date: date | None = None,
) -> tuple[str, str, ContactInfo, date | None]:
    """Validate patient form inputs with domain name, phone, email, and birth-date helpers."""
    given = require_non_empty(form.given_name, field="given_name", max_length=100)
    family = require_non_empty(form.family_name, field="family_name", max_length=100)
    contact = ContactInfo(
        phone=form.phone.strip() if form.phone and form.phone.strip() else None,
        email=form.email.strip() if form.email and form.email.strip() else None,
    )
    birth_date: date | None = None
    if form.birth_date_text and form.birth_date_text.strip():
        try:
            parsed = date.fromisoformat(form.birth_date_text.strip())
        except ValueError as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="patient.birth_date.invalid"
            ) from exc
        today = reference_date or datetime.now(UTC).date()
        birth_date = validate_birth_date(parsed, reference_date=today)
    return given, family, contact, birth_date


def format_patient_row(summary: PatientSummary) -> str:
    """Format a PatientSummary row for accessible list display."""
    base = f"{summary.patient_number} · {summary.display_name}"
    if summary.phone:
        return f"{base} · {summary.phone}"
    return base


@dataclass
class PatientWidgets:
    """Hold references to the Tk controls owned by PatientPanel."""

    root_frame: ttk.Frame
    query_var: tk.StringVar
    given_var: tk.StringVar
    family_var: tk.StringVar
    phone_var: tk.StringVar
    email_var: tk.StringVar
    birth_var: tk.StringVar
    status_var: tk.StringVar
    selection_var: tk.StringVar
    duplicate_var: tk.StringVar
    search_entry: ttk.Entry
    search_button: ttk.Button
    next_button: ttk.Button
    select_button: ttk.Button
    results_list: tk.Listbox
    register_button: ttk.Button
    duplicate_frame: ttk.LabelFrame
    duplicate_list: tk.Listbox
    use_existing_button: ttk.Button
    confirm_new_button: ttk.Button
    cancel_duplicate_button: ttk.Button


def selected_index(listbox: tk.Listbox) -> int | None:
    """Return the first selected row index from a Tk Listbox."""
    raw = cast("tuple[int, ...]", listbox.curselection())  # type: ignore[no-untyped-call]
    return int(raw[0]) if raw else None


def _add_labeled_entry(
    parent: tk.Misc,
    row: int,
    label: str,
    var: tk.StringVar,
) -> ttk.Entry:
    """Create a persistent-label entry row inside a form grid."""
    ttk.Label(parent, text=label, style="Clinic.TLabel").grid(row=row, column=0, sticky="w", pady=2)
    entry = ttk.Entry(parent, textvariable=var, width=28)
    entry.grid(row=row, column=1, sticky="ew", pady=2)
    return entry


def _build_search_bar(
    root_frame: ttk.Frame,
    query_var: tk.StringVar,
    *,
    on_search: Callable[[], None],
    on_next_page: Callable[[], None],
    on_select_result: Callable[[], None],
) -> tuple[ttk.Entry, ttk.Button, ttk.Button, ttk.Button]:
    """Create the search entry, Search, Next page, and Select patient controls."""
    search_bar = ttk.Frame(root_frame)
    search_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
    search_bar.columnconfigure(1, weight=1)
    ttk.Label(search_bar, text="Search patient", style="Clinic.TLabel").grid(
        row=0, column=0, sticky="w", padx=(0, 6)
    )
    search_entry = ttk.Entry(search_bar, textvariable=query_var)
    search_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6))
    search_entry.bind("<Return>", lambda _event: on_search())
    search_button = ttk.Button(search_bar, text="Search", command=on_search)
    search_button.grid(row=0, column=2, padx=(0, 6))
    next_button = ttk.Button(search_bar, text="Next page", command=on_next_page, state="disabled")
    next_button.grid(row=0, column=3, padx=(0, 6))
    select_button = ttk.Button(search_bar, text="Select patient", command=on_select_result)
    select_button.grid(row=0, column=4)
    return search_entry, search_button, next_button, select_button


def _build_duplicate_section(
    root_frame: ttk.Frame,
    duplicate_var: tk.StringVar,
    *,
    on_use_existing: Callable[[], None],
    on_confirm_new: Callable[[], None],
    on_cancel_duplicate: Callable[[], None],
) -> tuple[ttk.LabelFrame, tk.Listbox, ttk.Button, ttk.Button, ttk.Button]:
    """Build the hidden-by-default duplicate candidate confirmation panel."""
    duplicate_frame = ttk.LabelFrame(root_frame, text="Possible duplicate patients", padding=6)
    duplicate_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    duplicate_frame.columnconfigure(0, weight=1)
    ttk.Label(duplicate_frame, textvariable=duplicate_var, style="Clinic.TLabel").grid(
        row=0, column=0, sticky="w"
    )
    duplicate_list = tk.Listbox(duplicate_frame, height=4, exportselection=False)
    duplicate_list.grid(row=1, column=0, sticky="ew", pady=4)
    dup_actions = ttk.Frame(duplicate_frame)
    dup_actions.grid(row=2, column=0, sticky="w")
    use_existing_button = ttk.Button(
        dup_actions, text="Select existing patient", command=on_use_existing
    )
    use_existing_button.grid(row=0, column=0, padx=(0, 6))
    confirm_new_button = ttk.Button(
        dup_actions, text="Create new patient anyway", command=on_confirm_new
    )
    confirm_new_button.grid(row=0, column=1, padx=(0, 6))
    cancel_duplicate_button = ttk.Button(dup_actions, text="Cancel", command=on_cancel_duplicate)
    cancel_duplicate_button.grid(row=0, column=2)
    duplicate_frame.grid_remove()
    return (
        duplicate_frame,
        duplicate_list,
        use_existing_button,
        confirm_new_button,
        cancel_duplicate_button,
    )


def build_patient_widgets(
    parent: tk.Misc,
    *,
    on_search: Callable[[], None],
    on_next_page: Callable[[], None],
    on_select_result: Callable[[], None],
    on_register: Callable[[], None],
    on_use_existing: Callable[[], None],
    on_confirm_new: Callable[[], None],
    on_cancel_duplicate: Callable[[], None],
) -> PatientWidgets:
    """Build the compact, keyboard-accessible patient search and registration layout."""
    root_frame = ttk.Frame(parent, padding=8)
    root_frame.grid(row=0, column=0, sticky="nsew")
    root_frame.columnconfigure(0, weight=3)
    root_frame.columnconfigure(1, weight=2)
    root_frame.rowconfigure(2, weight=1)

    query_var = tk.StringVar(master=root_frame)
    given_var = tk.StringVar(master=root_frame)
    family_var = tk.StringVar(master=root_frame)
    phone_var = tk.StringVar(master=root_frame)
    email_var = tk.StringVar(master=root_frame)
    birth_var = tk.StringVar(master=root_frame)
    status_var = tk.StringVar(master=root_frame, value="[Info] Search or register a patient.")
    selection_var = tk.StringVar(master=root_frame, value="Active patient: None")
    duplicate_var = tk.StringVar(master=root_frame, value="")

    header = ttk.Frame(root_frame)
    header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
    header.columnconfigure(0, weight=1)
    ttk.Label(header, text="Patient directory & registration", style="Title.TLabel").grid(
        row=0, column=0, sticky="w"
    )
    ttk.Label(header, textvariable=selection_var, style="Context.TLabel").grid(
        row=0, column=1, sticky="e"
    )

    search_entry, search_button, next_button, select_button = _build_search_bar(
        root_frame,
        query_var,
        on_search=on_search,
        on_next_page=on_next_page,
        on_select_result=on_select_result,
    )

    results_frame = ttk.LabelFrame(root_frame, text="Search results", padding=6)
    results_frame.grid(row=2, column=0, sticky="nsew", padx=(0, 8))
    results_frame.columnconfigure(0, weight=1)
    results_frame.rowconfigure(0, weight=1)
    results_list = tk.Listbox(results_frame, height=10, exportselection=False)
    results_list.grid(row=0, column=0, sticky="nsew")
    results_list.bind("<Double-Button-1>", lambda _event: on_select_result())
    scroll = ttk.Scrollbar(results_frame, orient="vertical", command=results_list.yview)
    scroll.grid(row=0, column=1, sticky="ns")
    results_list.configure(yscrollcommand=scroll.set)

    form_frame = ttk.LabelFrame(root_frame, text="Register new patient", padding=8)
    form_frame.grid(row=2, column=1, sticky="nsew")
    form_frame.columnconfigure(1, weight=1)
    _add_labeled_entry(form_frame, 0, "Given name *", given_var)
    _add_labeled_entry(form_frame, 1, "Family name *", family_var)
    _add_labeled_entry(form_frame, 2, "Phone", phone_var)
    _add_labeled_entry(form_frame, 3, "Email", email_var)
    _add_labeled_entry(form_frame, 4, "Birth date (YYYY-MM-DD)", birth_var)
    register_button = ttk.Button(form_frame, text="Register patient", command=on_register)
    register_button.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))

    dup_frame, dup_list, use_btn, confirm_btn, cancel_btn = _build_duplicate_section(
        root_frame,
        duplicate_var,
        on_use_existing=on_use_existing,
        on_confirm_new=on_confirm_new,
        on_cancel_duplicate=on_cancel_duplicate,
    )
    ttk.Label(root_frame, textvariable=status_var, style="Clinic.TLabel", wraplength=760).grid(
        row=4, column=0, columnspan=2, sticky="w", pady=(6, 0)
    )

    return PatientWidgets(
        root_frame=root_frame,
        query_var=query_var,
        given_var=given_var,
        family_var=family_var,
        phone_var=phone_var,
        email_var=email_var,
        birth_var=birth_var,
        status_var=status_var,
        selection_var=selection_var,
        duplicate_var=duplicate_var,
        search_entry=search_entry,
        search_button=search_button,
        next_button=next_button,
        select_button=select_button,
        results_list=results_list,
        register_button=register_button,
        duplicate_frame=dup_frame,
        duplicate_list=dup_list,
        use_existing_button=use_btn,
        confirm_new_button=confirm_btn,
        cancel_duplicate_button=cancel_btn,
    )
