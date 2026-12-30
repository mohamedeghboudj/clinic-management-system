"""Persist only non-sensitive window settings using an atomic sibling replacement."""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True, slots=True)
class DesktopPreferences:
    """Version one of the public desktop settings."""

    version: int = 1
    locale: str = "en"
    window_size: tuple[int, int] = (1100, 760)
    theme: str = "system"

    def __post_init__(self) -> None:
        """Reject unsupported formats, booleans and invalid dimensions."""
        if (
            type(self.version) is not int
            or self.version != 1
            or self.locale != "en"
            or self.theme != "system"
            or type(self.window_size) is not tuple
            or len(self.window_size) != 2
            or any(type(d) is not int or not 1 <= d <= 32768 for d in self.window_size)
        ):
            raise ValueError("Unsupported desktop preferences")


def preferences_path() -> Path:
    """Locate user-specific settings without relying on the working directory."""
    return (
        Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config")
        / "ClinicDesktop"
        / "window.json"
    )


def load_preferences(path: Path) -> DesktopPreferences:
    """Return defaults when a file cannot be read or fails strict schema validation."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return DesktopPreferences()
        obj = json.loads(raw)
        if (
            not isinstance(obj, dict)
            or set(obj) != {"version", "locale", "theme", "window_size"}
            or not isinstance(obj["window_size"], list)
        ):
            return DesktopPreferences()
        return DesktopPreferences(
            obj["version"], obj["locale"], tuple(obj["window_size"]), obj["theme"]
        )
    except ValueError, OSError, RecursionError:
        return DesktopPreferences()


def save_preferences(value: DesktopPreferences, path: Path) -> None:
    """Flush a new file before replacement. Raise OSError without truncating the previous file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                asdict(
                    DesktopPreferences(value.version, value.locale, value.window_size, value.theme)
                ),
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
