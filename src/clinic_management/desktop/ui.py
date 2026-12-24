"""Shared keyboard-accessible ttk surfaces. Native controls retain system focus colors."""

import tkinter as tk
from collections.abc import Callable
from functools import partial
from tkinter import ttk
from typing import Literal
from uuid import uuid4

from clinic_management.desktop.contracts import ActiveSession, Selection

type Kind = Literal["info", "success", "warning", "error"]
_LABELS = {
    "patients": "Patients",
    "scheduling": "Schedule",
    "clinical": "Clinical",
    "billing": "Billing",
}


def configure_styles(root: tk.Tk) -> None:
    """Use the platform's color and contrast settings with consistent type and spacing."""
    style = ttk.Style(root)
    style.configure("Clinic.TLabel", font=("TkDefaultFont", 11), padding=(8, 4))
    style.configure("Title.TLabel", font=("TkDefaultFont", 17, "bold"), padding=(0, 8))
    style.configure("Nav.TButton", padding=(16, 10), anchor="w")
    style.configure("Context.TLabel", font=("TkDefaultFont", 11, "bold"), padding=8)


def show_status(parent: tk.Misc, text: str, *, kind: Kind) -> ttk.Label:
    """Update a single named status line using only public messages."""
    name = "clinic_status"
    label = parent.children.get(name)
    if not isinstance(label, ttk.Label):
        label = ttk.Label(parent, name=name, style="Clinic.TLabel", wraplength=620)
    prefix = {"info": "Info", "success": "Ready", "warning": "Attention", "error": "Error"}
    label.configure(text=f"{prefix[kind]} · {text}")
    return label


class Workspace:
    """Own the header, responsive navigation, single panel region and footer."""

    def __init__(
        self, root: tk.Tk, logout: Callable[[], None], navigate: Callable[[str], None]
    ) -> None:
        """Build the permanent frame before any feature or HTTP client is mounted."""
        configure_styles(root)
        root.title("Clinic workspace")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        self.reference = uuid4().hex[:12]
        self.root = root
        self.navigate = navigate
        self.header = ttk.Frame(root, padding=(16, 8))
        self.header.grid(row=0, column=0, sticky="ew")
        self.header.columnconfigure(0, weight=1)
        self.identity = ttk.Label(self.header, text="Clinic workspace", style="Context.TLabel")
        self.identity.grid(row=0, column=0, sticky="w")
        self.connection = ttk.Label(self.header, style="Clinic.TLabel")
        self.connection.grid(row=0, column=1)
        ttk.Button(self.header, text="Help", command=self.help).grid(row=0, column=2, padx=8)
        self.logout = ttk.Button(self.header, text="Sign out", command=logout)
        self.login = ttk.Frame(root, padding=24)
        self.footer = ttk.Frame(root, padding=8)
        self.footer.grid(row=2, column=0, sticky="ew")
        self.footer.columnconfigure(0, weight=1)
        self.body = ttk.Frame(root, padding=(16, 0, 16, 8))
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.columnconfigure(1, weight=1)
        self.body.rowconfigure(1, weight=1)
        self.patient = ttk.Label(self.body, style="Context.TLabel")
        self.patient.grid(row=0, column=1, sticky="ew")
        self.rail = ttk.Frame(self.body, width=180)
        self.rail.grid(row=1, column=0, sticky="ns", padx=(0, 16))
        self.menu = ttk.Menubutton(self.body, text="Sections")
        self.menu.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.choices = tk.Menu(self.menu, tearoff=False)
        self.menu.configure(menu=self.choices)
        self.frames: dict[str, ttk.Frame] = {}
        self.body.bind("<Configure>", self.resize)
        self.signed_out()

    def resize(self, event: tk.Event[tk.Misc]) -> None:
        """Switch to a compact section menu when the rail would squeeze the form."""
        if event.width < 1000:
            self.rail.grid_remove()
            self.menu.grid()
        else:
            self.menu.grid_remove()
            self.rail.grid()

    def status(self, text: str, kind: Kind = "info") -> None:
        """Display a safe and actionable message below the active page."""
        show_status(self.footer, text, kind=kind).grid(row=0, column=0, sticky="ew")

    def signed_out(self) -> None:
        """Remove all prior containers and identifiers before returning to login."""
        self.body.grid_remove()
        self.logout.grid_remove()
        self.connection.configure(text="")
        self.identity.configure(text="Clinic workspace")
        self.patient.configure(text="")
        for frame in self.frames.values():
            frame.destroy()
        self.frames.clear()
        for child in self.rail.winfo_children():
            child.destroy()
        self.choices.delete(0, "end")
        self.login.grid(row=1, column=0, sticky="nsew")
        self.status("Sign in to open your clinic.")

    def signed_in(self, session: ActiveSession, names: list[str]) -> None:
        """Offer only installed panels relevant to this staff member's verified roles."""
        self.login.grid_remove()
        self.body.grid()
        self.logout.grid(row=0, column=3)
        actor = session.principal
        roles = ", ".join(sorted(role.value.title() for role in actor.roles))
        self.identity.configure(text=f"Clinic {str(actor.clinic_id)[:8]}  ·  {roles}")
        for i, name in enumerate(names):
            command = partial(self.navigate, name)
            ttk.Button(
                self.rail, text=_LABELS[name], command=command, style="Nav.TButton", width=18
            ).grid(row=i, column=0, sticky="ew", pady=4)
            self.choices.add_command(label=_LABELS[name], command=command)
            self.frames[name] = ttk.Frame(self.body, padding=(8, 0))

    def reveal(self, name: str, value: Selection, *, focus: bool) -> None:
        """Switch the visible page and retain keyboard focus on background refresh."""
        label = (
            f"Patient reference {str(value.patient_id)[:8]}"
            if value.patient_id
            else "No patient selected"
        )
        self.patient.configure(text=f"{_LABELS[name]}    /    {label}")
        for frame in self.frames.values():
            frame.grid_remove()
        active = self.frames[name]
        active.grid(row=1, column=1, sticky="nsew")
        if focus and (target := active.tk_focusNext()) is not None:
            target.focus_set()

    def help(self) -> None:
        """Offer a random support reference without exporting session or patient data."""
        dialog = tk.Toplevel(self.root)
        dialog.title("Help")
        ttk.Label(dialog, text="Clinic desktop · Sprint 3", style="Title.TLabel").pack(padx=24)
        ttk.Label(dialog, text=f"Support reference  {self.reference}").pack(pady=8)

        def copy() -> None:
            """Copy only the diagnostic reference."""
            self.root.clipboard_clear()
            self.root.clipboard_append(self.reference)

        ttk.Button(dialog, text="Copy diagnostic reference", command=copy).pack(padx=24, pady=8)
        ttk.Button(dialog, text="Close", command=dialog.destroy).pack(pady=8)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
