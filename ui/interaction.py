"""Lets parts on the sheet show what happens to them in the simulation."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from PySide6.QtCore import QObject, QTimer, Signal

from core.engine.session import SimulationState
from core.interactive import FULL_BRIGHTNESS, SEGMENTS
from core.models import Component
from core.probing import evaluate, format_quantity
from ui.document import Document
from ui.items import ComponentItem
from ui.scene import SchematicScene
from ui.simulation import SimulationController

_INTERVAL_MS = 33
_EYE = 0.02
"""Seconds of simulated time that a brightness is averaged over, like the eye does."""
_GAMMA = 0.6
_SHADES = 64
"""Steps of brightness; smaller changes cannot be seen, and are not drawn."""


class LiveDisplay(QObject):
    """Lights LEDs and displays, and shows blown fuses, on the top-level sheet.

    Signals:
        message: Something the user should know, such as that a fuse has blown.
    """

    message = Signal(str)

    def __init__(
        self,
        document: Document,
        simulation: SimulationController,
        scenes: Callable[[], Iterable[SchematicScene]],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._document = document
        self._simulation = simulation
        self._scenes = scenes
        self._blown: set[str] = set()
        self._timer = QTimer(self)
        self._timer.setInterval(_INTERVAL_MS)
        self._timer.timeout.connect(self.update)
        simulation.state_changed.connect(self._on_state)
        simulation.results_changed.connect(self.update)

    def _on_state(self, state: SimulationState) -> None:
        if state is SimulationState.RUNNING:
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def close(self) -> None:
        """Stop updating."""
        self._timer.stop()

    def update(self) -> None:
        """Bring all parts in line with the latest data."""
        project = self._document.project
        parts = [part for part in project.root_sheet.components.values() if part.symbol.behavior in _MAKERS]
        if not parts:
            return
        for scene in self._scenes():
            if scene.sheet_name == project.root:
                for part in parts:
                    item = scene.item_for(part.id)
                    if isinstance(item, ComponentItem):
                        item.set_levels(self.levels(part))
        self._report_fuses(parts)

    def levels(self, part: Component) -> dict[str, float]:
        """Return what a part shows; empty if nothing is known."""
        return _MAKERS[part.symbol.behavior](self, part)

    def _brightness(self, part: Component, pin: int) -> float:
        terms = self._simulation.pin_terms(part.id, pin)
        recent = self._simulation.recent([name for name, _ in terms], _EYE) if terms else None
        if terms is None or recent is None or any(name not in recent[1] for name, _ in terms):
            return 0.0
        t, vectors = recent
        if len(t) == 0:
            return 0.0

        def average(name: str) -> float:
            y = vectors[name]
            return float(((y[1:] + y[:-1]) / 2 * (t[1:] - t[:-1])).sum() / (t[-1] - t[0])) if t[-1] > t[0] else float(y[-1])

        light = min(abs(evaluate(terms, average)) / FULL_BRIGHTNESS, 1.0) ** _GAMMA
        return round(float(light) * _SHADES) / _SHADES

    def _led(self, part: Component) -> dict[str, float]:
        return {"light": self._brightness(part, 1)}

    def _segments(self, part: Component) -> dict[str, float]:
        return {segment: self._brightness(part, number) for number, segment in enumerate(SEGMENTS, start=1)}

    def _fuse(self, part: Component) -> dict[str, float]:
        element = self._simulation.element_name(part.id)
        heat = f"{element}_heat".casefold()
        recent = self._simulation.recent([heat], 0.0) if element else None
        if recent is None or heat not in recent[1] or len(recent[1][heat]) == 0:
            return {}
        return {"blown": float(recent[1][heat][-1] > 0.5)}

    def _report_fuses(self, parts: Iterable[Component]) -> None:
        for part in parts:
            if part.symbol.behavior != "fuse":
                continue
            is_blown = bool(self.levels(part).get("blown"))
            if is_blown and part.id not in self._blown:
                self._blown.add(part.id)
                span = self._simulation.time_range()
                when = f" before t = {format_quantity(span[1], 's')}" if span else ""
                self.message.emit(f"{part.reference} has blown{when}. It is whole again when the simulation is restarted.")
            elif not is_blown:
                self._blown.discard(part.id)


_MAKERS: dict[str, Callable[[LiveDisplay, Component], dict[str, float]]] = {
    "led": LiveDisplay._led,
    "seven_segment": LiveDisplay._segments,
    "fuse": LiveDisplay._fuse,
}
