"""Compose the Windows staff client from explicit optional panel factories."""

import os
import sys
import tkinter as tk
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from tkinter import messagebox
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID

from clinic_management.config.desktop import load_desktop_settings
from clinic_management.config.preferences import (
    DesktopPreferences,
    load_preferences,
    preferences_path,
    save_preferences,
)
from clinic_management.desktop.contracts import LoginFactory, PanelFactory
from clinic_management.desktop.runtime import DesktopJobs
from clinic_management.desktop.shell import PUBLIC, DesktopShell
from clinic_management.domain.shared.errors import ConfigurationError


def public_settings(path: Path, env: Mapping[str, str]) -> dict[str, str]:
    """Load only public desktop settings. Reject insecure or credential-bearing URLs."""
    defaults = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key in PUBLIC:
                defaults[key] = value.strip()
    values = {key: env.get(key, defaults.get(key, "")) for key in PUBLIC}
    if clinic := values["CLINIC_ID"].strip():
        clinic_id = UUID(clinic)
        if not clinic_id.int:
            raise ValueError("Invalid default clinic")
        values["CLINIC_ID"] = str(clinic_id)
    load_desktop_settings(values)
    issuer = urlsplit(values["SUPABASE_URL"])
    if (
        issuer.scheme != "https"
        or not issuer.hostname
        or issuer.username is not None
        or issuer.query
        or issuer.fragment
        or issuer.path not in ("", "/")
        or not values["SUPABASE_PUBLISHABLE_KEY"].startswith("sb_publishable_")
    ):
        raise ValueError("Invalid public identity settings")
    return values


def factories() -> tuple[LoginFactory | None, dict[str, PanelFactory]]:
    """Load only the five trusted modules, surfacing broken internal imports."""
    panels: dict[str, PanelFactory] = {}
    login: LoginFactory | None = None
    for name in ("auth", "patients", "scheduling", "clinical", "billing"):
        path = "clinic_management.desktop.panels." + name
        try:
            module = import_module(path)
        except ModuleNotFoundError as exc:
            if exc.name != path:
                raise
            continue
        if name == "auth":
            login = cast("LoginFactory", module.mount_login)
        else:
            panels[name] = cast("PanelFactory", module.mount)
    return login, panels


def launch(root: tk.Tk, settings: Mapping[str, str], path: Path) -> None:
    """Apply safe geometry and guarantee cleanup on every window exit."""
    width, height = load_preferences(path).window_size
    width = min(max(640, width), root.winfo_screenwidth())
    height = min(max(480, height), max(1, root.winfo_screenheight() - 80))
    root.geometry(f"{width}x{height}")
    login, panels = factories()
    jobs = DesktopJobs(root)
    try:
        shell = DesktopShell(root, jobs, login=login, factories=panels, public=settings)
    except tk.TclError, RuntimeError:
        jobs.shutdown()
        raise

    def finish() -> None:
        """Keep the last normal window size, without delaying sign-out on I/O failure."""
        shell.close()
        try:
            if root.state() == "normal":
                save_preferences(
                    DesktopPreferences(window_size=(root.winfo_width(), root.winfo_height())), path
                )
        except OSError, ValueError:
            pass
        root.quit()

    root.protocol("WM_DELETE_WINDOW", finish)
    try:
        shell.start()
        if "--smoke-test" in sys.argv:
            root.after(300, finish)
        root.mainloop()
    finally:
        shell.close()


def main() -> int:
    """Start the native desktop with a sanitized configuration or an actionable error."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
    try:
        root = tk.Tk()
    except tk.TclError:
        return 1
    try:
        settings = public_settings(base / ".env.example", os.environ)
        launch(root, settings, preferences_path())
    except ConfigurationError, ValueError, OSError, RuntimeError, ImportError, tk.TclError:
        if "--smoke-test" in sys.argv:
            return 1
        messagebox.showerror(
            "Clinic desktop",
            "Startup failed. Check the public settings and installation.",
            parent=root,
        )
        return 1
    finally:
        root.destroy()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
