"""Sprint 3 staff sign-in, clinic verification, recovery, and sign-out panel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Mapping
from tkinter import ttk
from typing import TYPE_CHECKING
from uuid import UUID

from aiohttp import ClientSession

from clinic_management.config.desktop import load_desktop_settings
from clinic_management.desktop.clients.auth import SupabaseAuthClient
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.presenters.auth import AuthPresenter, AuthState
from clinic_management.domain.shared._invariants import require_uuid
from clinic_management.domain.shared.errors import AuthenticationError, ClinicError

if TYPE_CHECKING:
    from clinic_management.desktop.contracts import (  # type: ignore[import-not-found, unused-ignore]
        LoginPanel,
        LoginPort,
    )

type AuthBuilder = Callable[[ClientSession, Mapping[str, str], UUID], AuthPresenter]

_AUTH_MESSAGES: dict[str, str] = {
    "auth.credentials.invalid": "Sign-in failed. Check your email, password, and clinic.",
    "auth.session.expired": "Session expired. Sign in again.",
    "auth.required": "Session expired. Sign in again.",
    "auth.account.disabled": "This account is disabled or inactive for the selected clinic.",
    "auth.membership.invalid": "This account has no active membership for the selected clinic.",
    "auth.principal.invalid": "Could not verify clinic membership from the server.",
    "auth.provider.invalid": "Authentication provider returned an invalid response.",
    "auth.provider.unavailable": "Authentication service is unavailable. Try again shortly.",
    "clinic.denied": "Access denied for the selected clinic.",
    "ACCESS_DENIED": "Access denied for the selected clinic.",
    "UNAUTHENTICATED": "Sign-in failed or session expired. Sign in again.",
    "UNAVAILABLE": "Authentication service is unavailable. Try again shortly.",
    "api.busy": "Service is busy. Try again shortly.",
    "api.disconnected": "Cannot reach the clinic service. Check your connection.",
    "api.request.failed": "Sign-in could not be verified for the selected clinic.",
    "config.invalid": "Check the public desktop configuration.",
}


def safe_auth_message(key: str | None) -> str:
    """Map an internal error key or code to a safe user-facing message."""
    if key and key in _AUTH_MESSAGES:
        return _AUTH_MESSAGES[key]
    return "Sign-in could not be completed. Check your clinic ID and credentials."


def build_auth(
    http: ClientSession,
    public: Mapping[str, str],
    clinic_id: UUID,
) -> AuthPresenter:
    """Build an AuthPresenter wired to Supabase Auth and a clinic-scoped VisitClient."""
    require_uuid(clinic_id)
    settings = load_desktop_settings(public)
    auth_client = SupabaseAuthClient(
        supabase_url=public.get("SUPABASE_URL", ""),
        publishable_key=public.get("SUPABASE_PUBLISHABLE_KEY", ""),
        session=http,
    )
    holder: list[AuthPresenter] = []

    def token_provider() -> str:
        """Read the current in-memory bearer token without persisting it."""
        if not holder:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        return holder[0].current_token()

    visit_client = VisitClient(
        settings=settings,
        session=http,
        token=token_provider,
        clinic_id=clinic_id,
    )
    presenter = AuthPresenter(auth_client=auth_client, visit_client=visit_client)
    holder.append(presenter)
    return presenter


def _initial_clinic(public: Mapping[str, str]) -> str:
    """Extract an optional non-sensitive default clinic UUID from public configuration."""
    raw = (public.get("CLINIC_ID") or public.get("DEFAULT_CLINIC_ID") or "").strip()
    if not raw:
        return ""
    try:
        return str(UUID(raw))
    except ValueError:
        return ""


class StaffLoginPanel:
    """Tk staff authentication card implementing M1's LoginPanel lifecycle."""

    def __init__(
        self,
        parent: tk.Misc,
        port: LoginPort,
        http: ClientSession,
        public: Mapping[str, str],
        *,
        auth_builder: AuthBuilder | None = None,
    ) -> None:
        """Build the keyboard-accessible login form without starting network calls."""
        self._port = port
        self._http = http
        self._public = public
        self._auth_builder = auth_builder or build_auth
        self._presenter: AuthPresenter | None = None
        self._attempt_id = 0
        self._busy = False
        self._closed = False
        self._cancel: Callable[[], None] | None = None

        self.frame = ttk.Frame(parent, padding=16)
        self.frame.grid(row=0, column=0, sticky="nsew")
        self.frame.columnconfigure(1, weight=1)

        self.clinic_var = tk.StringVar(master=self.frame, value=_initial_clinic(public))
        self.email_var = tk.StringVar(master=self.frame)
        self.password_var = tk.StringVar(master=self.frame)
        self.status_var = tk.StringVar(
            master=self.frame,
            value="[Info] Enter your clinic UUID and staff credentials.",
        )

        ttk.Label(self.frame, text="Staff sign-in", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )
        ttk.Label(self.frame, text="Clinic ID (UUID)", style="Clinic.TLabel").grid(
            row=1, column=0, sticky="w", pady=4
        )
        self.clinic_entry = ttk.Entry(self.frame, textvariable=self.clinic_var, width=42)
        self.clinic_entry.grid(row=1, column=1, sticky="ew", pady=4)

        ttk.Label(self.frame, text="Staff email", style="Clinic.TLabel").grid(
            row=2, column=0, sticky="w", pady=4
        )
        self.email_entry = ttk.Entry(self.frame, textvariable=self.email_var, width=42)
        self.email_entry.grid(row=2, column=1, sticky="ew", pady=4)

        ttk.Label(self.frame, text="Password", style="Clinic.TLabel").grid(
            row=3, column=0, sticky="w", pady=4
        )
        self.password_entry = ttk.Entry(
            self.frame, textvariable=self.password_var, show="*", width=42
        )
        self.password_entry.grid(row=3, column=1, sticky="ew", pady=4)
        self.password_entry.bind("<Return>", lambda _event: self.submit())

        actions = ttk.Frame(self.frame)
        actions.grid(row=4, column=0, columnspan=2, sticky="w", pady=(12, 8))
        self.submit_button = ttk.Button(actions, text="Sign in", command=self.submit)
        self.submit_button.grid(row=0, column=0, padx=(0, 8))
        self.refresh_button = ttk.Button(
            actions, text="Refresh session", command=self.recover_session
        )
        self.refresh_button.grid(row=0, column=1, padx=(0, 8))
        self.sign_out_button = ttk.Button(actions, text="Sign out", command=self.sign_out)
        self.sign_out_button.grid(row=0, column=2)

        self.status_label = ttk.Label(
            self.frame,
            textvariable=self.status_var,
            style="Clinic.TLabel",
            wraplength=520,
        )
        self.status_label.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))

    def _set_status(self, kind: str, message: str) -> None:
        """Render an explicit non-color-only status message when not closed."""
        if not self._closed:
            self.status_var.set(f"[{kind}] {message}")

    def _set_busy(self, busy: bool) -> None:
        """Toggle submission lock and Sign in button state safely."""
        self._busy = busy
        if not self._closed:
            state = "disabled" if busy else "normal"
            self.submit_button.configure(state=state)
            self.refresh_button.configure(state=state)

    def _parse_inputs(self) -> tuple[UUID, str, str] | None:
        """Validate clinic UUID and credentials, clearing password immediately."""
        raw_clinic = self.clinic_var.get().strip()
        email = self.email_var.get().strip()
        password = self.password_var.get()
        self.password_var.set("")
        try:
            clinic_id = UUID(raw_clinic)
        except ValueError:
            self._set_status("Error", "Enter a valid clinic UUID.")
            return None
        if not email or not password:
            self._set_status("Error", "Enter both staff email and password.")
            return None
        return clinic_id, email, password

    def submit(self) -> None:
        """Authenticate against Supabase Auth and verify /me for the selected clinic."""
        if self._closed or self._busy:
            return
        parsed = self._parse_inputs()
        if parsed is None:
            return
        clinic_id, email, password = parsed
        try:
            presenter = self._auth_builder(self._http, self._public, clinic_id)
        except ClinicError as exc:
            self._set_status("Error", safe_auth_message(exc.message_key))
            return

        self._attempt_id += 1
        attempt = self._attempt_id
        self._set_busy(True)
        self._set_status("Info", "Signing in and verifying clinic access...")

        def on_done(state: AuthState) -> None:
            """Activate the session only if this attempt is still current and verified."""
            self._handle_auth_result(attempt, presenter, clinic_id, state)

        def on_failed(code: str) -> None:
            """Clear local access if the background sign-in worker fails."""
            if self._closed or attempt != self._attempt_id:
                return
            self._cancel = None
            self._set_busy(False)
            self._presenter = None
            self._port.clear()
            self._set_status("Error", safe_auth_message(code))

        self._cancel = self._port.jobs.submit(
            lambda: presenter.sign_in(email, password),
            on_done,
            on_failed,
        )

    def _handle_auth_result(
        self,
        attempt: int,
        presenter: AuthPresenter,
        clinic_id: UUID,
        state: AuthState,
    ) -> None:
        """Verify principal clinic and staff link before activating the shell."""
        if self._closed or attempt != self._attempt_id:
            return
        self._cancel = None
        self._set_busy(False)
        principal = state.principal
        if (
            not state.signed_in
            or principal is None
            or principal.clinic_id != clinic_id
            or principal.staff_id is None
        ):
            self._presenter = None
            self._port.clear()
            key = state.error_key or (
                "clinic.denied"
                if principal is not None and principal.clinic_id != clinic_id
                else "auth.membership.invalid"
            )
            self._set_status("Error", safe_auth_message(key))
            return

        self._presenter = presenter
        self._set_status("Ready", "Verified clinic session active.")
        self._port.activate(principal, presenter.visit_client)

    def recover_session(self) -> None:
        """Refresh the active token via AuthPresenter and re-verify /me."""
        if self._closed or self._busy:
            return
        presenter = self._presenter
        if presenter is None:
            self._port.clear()
            self._set_status("Warning", safe_auth_message("auth.session.expired"))
            return

        clinic_id = presenter.visit_client.clinic_id
        self._attempt_id += 1
        attempt = self._attempt_id
        self._set_busy(True)
        self._set_status("Info", "Refreshing session...")

        def on_done(state: AuthState) -> None:
            """Re-activate session if refresh succeeded for the same clinic."""
            self._handle_auth_result(attempt, presenter, clinic_id, state)

        def on_failed(code: str) -> None:
            """Invalidate local state when refresh fails."""
            if self._closed or attempt != self._attempt_id:
                return
            self._cancel = None
            self._set_busy(False)
            self._presenter = None
            self._port.clear()
            self._set_status("Warning", safe_auth_message(code))

        self._cancel = self._port.jobs.submit(presenter.recover_session, on_done, on_failed)

    def sign_out(self) -> None:
        """Invalidate local access immediately, then revoke the remote session best-effort."""
        self._attempt_id += 1
        if self._cancel is not None:
            self._cancel()
            self._cancel = None
        self._set_busy(False)
        if not self._closed:
            self.password_var.set("")
        presenter = self._presenter
        self._presenter = None
        self._port.clear()
        self._set_status("Info", "Signed out.")
        if presenter is not None:
            self._port.jobs.submit(presenter.sign_out, lambda _state: None, lambda _code: None)

    def close(self) -> None:
        """Cancel pending work, sign out locally, and destroy widgets idempotently."""
        if self._closed:
            return
        self.sign_out()
        self._closed = True
        try:
            self.frame.destroy()
        except tk.TclError:
            pass


def mount_login(
    parent: tk.Misc,
    port: LoginPort,
    http: ClientSession,
    public: Mapping[str, str],
) -> LoginPanel:
    """Mount the M2 StaffLoginPanel into the shell's login container."""
    return StaffLoginPanel(parent, port, http, public)
