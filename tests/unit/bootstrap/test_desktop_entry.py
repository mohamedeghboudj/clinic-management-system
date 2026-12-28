"""Verify public configuration and optional panel loading without an installed database."""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from clinic_management.bootstrap import desktop
from clinic_management.desktop.shell import PUBLIC


def test_only_public_configuration(tmp_path: Path) -> None:
    """Reject issuer substitution with insecure URLs or server keys."""
    path = Path(".env.example")
    settings = desktop.public_settings(path, {"DATABASE_URL": "private"})
    assert set(settings) == set(PUBLIC)
    assert settings["CLINIC_ID"] == ""
    clinic = "00000000-0000-0000-0000-000000000ABC"
    assert desktop.public_settings(path, {"CLINIC_ID": clinic})["CLINIC_ID"] == clinic.lower()
    for invalid in ("invalid", "0" * 32):
        with pytest.raises(ValueError):
            desktop.public_settings(path, {"CLINIC_ID": invalid})
    assert desktop.public_settings(tmp_path / "missing", settings) == settings
    for value in ("http://example.com", "https://user@invalid", "https://example.com?x=1"):
        with pytest.raises(ValueError):
            desktop.public_settings(path, {"SUPABASE_URL": value})


def test_explicit_imports() -> None:
    """Allow missing peers only and surface broken transitive dependencies."""
    module = Mock()
    with patch.object(desktop, "import_module", return_value=module):
        login, panels = desktop.factories()
        assert login == module.mount_login and len(panels) == 4
    with patch.object(desktop, "import_module", side_effect=ModuleNotFoundError(name="other")):
        with pytest.raises(ModuleNotFoundError):
            desktop.factories()

    def missing(name: str) -> None:
        """Represent not-yet-merged peers."""
        raise ModuleNotFoundError(name=name)

    with patch.object(desktop, "import_module", side_effect=missing):
        assert desktop.factories() == (None, {})


def test_launch_and_exit(tmp_path: Path) -> None:
    """Clamp geometry, save normal sizes and tear down even on mount failure."""
    root = Mock()
    root.winfo_screenwidth.return_value = 900
    root.winfo_screenheight.return_value = 700
    root.state.return_value = "normal"
    root.winfo_width.return_value = 900
    root.winfo_height.return_value = 620
    root.mainloop.side_effect = lambda: root.protocol.call_args.args[1]()
    with (
        patch.object(desktop, "DesktopShell") as shell,
        patch.object(desktop, "DesktopJobs") as jobs,
        patch.object(desktop, "factories", return_value=(None, {})),
        patch.object(sys, "argv", ["desktop", "--smoke-test"]),
    ):
        desktop.launch(root, {}, tmp_path / "window.json")
        root.geometry.assert_called_with("900x620")
        assert (tmp_path / "window.json").is_file()
        root.state.return_value = "zoomed"
        desktop.launch(root, {}, tmp_path / "ignored")
        assert not (tmp_path / "ignored").exists()
        shell.side_effect = RuntimeError()
        with pytest.raises(RuntimeError):
            desktop.launch(root, {}, tmp_path / "missing")
        jobs.return_value.shutdown.assert_called_once()


def test_main_errors() -> None:
    """Show a safe error and destroy the root even if startup failed."""
    with (
        patch("tkinter.Tk") as root,
        patch.object(desktop, "launch") as launch,
        patch("tkinter.messagebox.showerror") as error,
        patch.object(desktop, "public_settings", return_value={}),
    ):
        assert desktop.main() == 0
        launch.side_effect = RuntimeError("private")
        assert desktop.main() == 1
        error.assert_called_once()
        assert "private" not in str(error.call_args)
        assert root.return_value.destroy.call_count == 2
