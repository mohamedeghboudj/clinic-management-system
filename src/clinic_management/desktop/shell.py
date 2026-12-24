"""Orchestrate authentication, panel lifetime and one event subscription per epoch."""

import tkinter as tk
from collections.abc import Callable, Mapping
from types import MappingProxyType

from aiohttp import ClientSession

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.context import NavigationGuard, ScopedJobs, SessionHost
from clinic_management.desktop.contracts import (
    ActiveSession,
    Jobs,
    LoginFactory,
    LoginPanel,
    Panel,
    PanelFactory,
    Selection,
)
from clinic_management.desktop.runtime import DesktopJobs
from clinic_management.desktop.ui import Workspace
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal

PUBLIC = (
    "API_BASE_URL",
    "REQUEST_TIMEOUT_SECONDS",
    "LOCALE",
    "ALLOW_INSECURE_LOCALHOST",
    "SUPABASE_URL",
    "SUPABASE_PUBLISHABLE_KEY",
)
_AREAS = {
    "patients": {Role.SECRETARY, Role.NURSE, Role.MANAGER, Role.OWNER},
    "scheduling": {Role.SECRETARY, Role.DOCTOR, Role.NURSE, Role.MANAGER},
    "clinical": {Role.DOCTOR},
    "billing": {Role.SECRETARY, Role.MANAGER, Role.OWNER},
}


class DesktopShell:
    """Coordinate the login port and expose separate scoped hosts to trusted panels."""

    def __init__(
        self,
        root: tk.Tk,
        jobs: DesktopJobs,
        *,
        login: LoginFactory | None = None,
        factories: Mapping[str, PanelFactory] | None = None,
        public: Mapping[str, str] | None = None,
    ) -> None:
        """Prepare the window with explicit dependencies and no network activity."""
        self.worker = jobs
        self.jobs: Jobs = jobs
        self.login_factory = login
        self.factories = dict(factories or {})
        self.public = MappingProxyType({key: (public or {}).get(key, "") for key in PUBLIC})
        self.window = Workspace(root, self.sign_out, self.navigate)
        self.login: LoginPanel | None = None
        self.host: SessionHost | None = None
        self.scope = ScopedJobs(jobs)
        self.epoch = 0
        self.panels: dict[str, Panel] = {}
        self.visible = ""
        self.closed = False
        self.started = False
        self.cancel: Callable[[], None] | None = None
        self.http: ClientSession | None = None
        self.online = False

    def start(self) -> None:
        """Initialize the transport before creating the login adapter."""
        if self.closed or self.started:
            return
        self.started = True
        if self.login_factory is None:
            self.window.status(
                "Sign-in is unavailable. Install a build with the login panel.", "warning"
            )
            return
        self.jobs.submit(self.worker.connect, self._ready, self._startup_error)

    def _startup_error(self, _code: str) -> None:
        """Show a public failure message, excluding diagnostics from the worker."""
        self.window.status("Could not start the network service. Restart the application.", "error")

    def _ready(self, http: ClientSession) -> None:
        """Pass an allowlisted mapping to the login factory."""
        if not self.closed and self.login_factory:
            self.http = http
            self.login = self.login_factory(self.window.login, self, http, self.public)

    def activate(self, principal: Principal, client: VisitClient) -> None:
        """Activate one verified staff identity and discard prior callbacks first."""
        if self.closed:
            return
        self.clear()
        if (
            principal.staff_id is None
            or principal.clinic_id != client.clinic_id
            or client.session is not self.http
        ):
            self._expire()
            return
        self.epoch += 1
        session = ActiveSession(principal, client, self.epoch)
        self.scope = ScopedJobs(self.jobs)
        host = SessionHost(session, self.scope, self._select, self._expire)
        self.host = host
        names = [
            key
            for key, roles in _AREAS.items()
            if key in self.factories and principal.roles.intersection(roles)
        ]
        self.window.signed_in(session, names)
        if not names:
            self.window.status("No installed workspace is available for this account.", "warning")
            return
        self.navigate(names[0])
        self._subscribe(host)

    def _subscribe(self, host: SessionHost) -> None:
        """Keep the event stream independent of selection-bound requests."""
        self.window.connection.configure(text="Connecting…")
        self.window.status("Waiting for live updates.")

        def refresh(hint: ChangeHint | None) -> None:
            """Reconcile only the active session and visible page."""
            if host.active and self.visible:
                self.online = True
                self.window.connection.configure(text="Connected")
                if hint is None:
                    self.window.status("Connected. Refreshing authorized records.")
                self.panels[self.visible].refresh(hint)

        def failed(code: str) -> None:
            """Stop on lost authorization and require fresh sign-in after exhaustion."""
            if not host.active:
                return
            if code == "UNAUTHENTICATED":
                host.expire()
                return
            self.online = False
            self.window.connection.configure(text="Offline")
            self.window.status(
                "Updates stopped. Sign out and reconnect before new changes.", "error"
            )
            self.window.body.grid_remove()

        async def listen() -> None:
            """Run the authorized WebSocket client on the transport loop."""
            await host.session.client.subscribe(self.jobs.post, refresh)

        self.cancel = self.jobs.submit(listen, lambda _: failed("UNAVAILABLE"), failed)

    def _allowed(self, value: Selection) -> bool:
        """Consult a dirty panel before committing any navigation change."""
        panel: object = self.panels.get(self.visible)
        return not isinstance(panel, NavigationGuard) or panel.can_leave(value)

    def navigate(self, name: str) -> None:
        """Mount lazily and refresh the newly visible context without synthetic commands."""
        host = self.host
        if not host or name == self.visible or name not in self.window.frames:
            return
        if not self._allowed(host.value) or not host.active:
            return
        if name not in self.panels:
            self.panels[name] = self.factories[name](self.window.frames[name], host)
        self.visible = name
        self.panels[name].show(host.value)
        self.window.reveal(name, host.value, focus=True)
        if self.online:
            self.panels[name].refresh(None)

    def _select(self, value: Selection) -> None:
        """Commit a guarded selection and suppress late callbacks for the previous visit."""
        host = self.host
        if not host or host.value == value:
            return
        if not self._allowed(value) or not host.active:
            return
        self.scope.reset()
        host.value = value
        if self.visible:
            self.panels[self.visible].show(value)
            self.window.reveal(self.visible, value, focus=False)

    def clear(self) -> None:
        """Revoke the host before cancelling work and clearing all private widgets."""
        if self.host:
            self.host.active = False
            self.host.value = Selection()
            self.host = None
        self.online = False
        self.scope.reset(close=True)
        if self.cancel:
            self.cancel()
            self.cancel = None
        self.visible = ""
        for panel in self.panels.values():
            panel.close()
        self.panels.clear()
        if not self.closed:
            self.window.signed_out()

    def _expire(self) -> None:
        """Stop rendering data immediately when authorization ends."""
        self.sign_out()
        self.window.status("Session expired. Sign in again.", "warning")

    def sign_out(self) -> None:
        """Wipe panels first and ask the login adapter to forget and revoke its tokens."""
        self.clear()
        if self.login:
            self.login.sign_out()

    def close(self) -> None:
        """Release subscribers, widgets and HTTP resources once."""
        if not self.closed:
            self.closed = True
            try:
                self.clear()
                if self.login:
                    self.login.close()
            finally:
                self.worker.shutdown()
