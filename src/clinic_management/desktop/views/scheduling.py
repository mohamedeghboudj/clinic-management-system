"""Desktop schedule view interface and headless/Tkinter view adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from clinic_management.desktop.presenters.scheduling import ScheduleViewState


class ScheduleViewProtocol(Protocol):
    """UI view interface receiving immutable ``ScheduleViewState`` snapshots."""

    def render(self, state: ScheduleViewState) -> None:
        """Render the latest day schedule, resource selectors and conflict banner."""
        ...


@dataclass
class ScheduleView(ScheduleViewProtocol):
    """Lightweight view state holder for desktop integration and unit testing."""

    rendered_states: list[ScheduleViewState] = field(default_factory=list)

    def render(self, state: ScheduleViewState) -> None:
        """Record and format the rendered schedule state."""
        self.rendered_states.append(state)

    @property
    def current(self) -> ScheduleViewState | None:
        """Return the most recently rendered state, if any."""
        return self.rendered_states[-1] if self.rendered_states else None

    def summary_lines(self) -> tuple[str, ...]:
        """Return human-readable lines for the current day schedule."""
        state = self.current
        if state is None:
            return ()
        return tuple(
            f"{item.slot.start.isoformat()}..{item.slot.end.isoformat()} | "
            f"{item.status.value} (v{item.version})"
            for item in state.appointments
        )
