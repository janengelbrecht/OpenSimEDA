"""Opens instrument panels in dock windows and keeps them up to date."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtWidgets import QDockWidget, QMainWindow, QScrollArea, QWidget

from core.analysis.csv_export import Block
from core.engine.session import SimulationState
from core.models import Component, Net
from ui.background import BackgroundAnalysis
from ui.document import Document
from ui.instruments.base import Bench, InstrumentPanel
from ui.instruments.bode_plotter import BodePlotter
from ui.instruments.generators import FunctionGenerator, WordGenerator
from ui.instruments.logic_analyzer import LogicAnalyzer
from ui.instruments.meters import DistortionAnalyzer, FrequencyCounter, Multimeter, Wattmeter
from ui.instruments.oscilloscope import Oscilloscope
from ui.instruments.testers import IVAnalyzer, LogicConverter, NetworkAnalyzer
from ui.items import ComponentItem, LabelItem, WireItem
from ui.scene import SchematicScene
from ui.simulation import SimulationController
from ui.theme import Theme

logger = logging.getLogger(__name__)

PANELS: dict[str, Callable[[Bench, str], InstrumentPanel]] = {
    "oscilloscope": Oscilloscope,
    "function_generator": FunctionGenerator,
    "multimeter": Multimeter,
    "bode_plotter": BodePlotter,
    "distortion_analyzer": DistortionAnalyzer,
    "logic_analyzer": LogicAnalyzer,
    "word_generator": WordGenerator,
    "wattmeter": Wattmeter,
    "frequency_counter": FrequencyCounter,
    "iv_analyzer": IVAnalyzer,
    "network_analyzer": NetworkAnalyzer,
    "logic_converter": LogicConverter,
}
_FRAME_MS = 16
_CASCADE = 28
_PIN_REACH = 7.0


class InstrumentManager(QObject):
    """Owns the open instruments of a main window.

    Each is a dock window, which can float on another screen or be docked.

    Signals:
        message: A hint for the status bar.
    """

    message = Signal(str)

    def __init__(
        self,
        window: QMainWindow,
        document: Document,
        simulation: SimulationController,
        theme: Theme,
        restart: Callable[[], bool],
        export: Callable[[str, list[Block]], bool],
    ) -> None:
        super().__init__(window)
        self._window = window
        self.background = BackgroundAnalysis(self)
        self.bench = Bench(document, simulation, self.background, theme, restart, export)
        self.panels: dict[str, InstrumentPanel] = {}
        self._docks: dict[str, QDockWidget] = {}
        self._frame = 0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(_FRAME_MS)
        self._timer.timeout.connect(self._on_frame)
        simulation.state_changed.connect(self._on_state)
        simulation.results_changed.connect(self._refresh_all)
        document.component_tuned.connect(self._on_tuned)
        document.sheet_changed.connect(self._on_edit)
        document.sheets_changed.connect(self._on_edit)
        document.replaced.connect(self.close_all)

    # -- windows ------------------------------------------------------------------------ #

    @staticmethod
    def is_instrument(component: Component) -> bool:
        """Return whether a component has a front panel."""
        return component.symbol.behavior in PANELS

    def open(self, sheet_name: str, component_id: str) -> InstrumentPanel | None:
        """Show the front panel of an instrument."""
        if sheet_name != self.bench.document.project.root:
            self.message.emit("Instruments can only be used on the top-level sheet.")
            return None
        if component_id in self.panels:
            self._docks[component_id].show()
            self._docks[component_id].raise_()
            return self.panels[component_id]
        part = self.bench.document.project.root_sheet.components[component_id]
        panel = PANELS[part.symbol.behavior](self.bench, component_id)
        panel.message.connect(self.message)
        dock = QDockWidget(self._title(part), self._window)
        dock.setObjectName(f"instrument {component_id}")
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        area.setWidget(panel)
        dock.setWidget(area)
        dock.installEventFilter(self)
        self._window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.setFloating(True)
        size = panel.sizeHint()
        screen = self._window.screen().availableGeometry()
        dock.resize(min(size.width() + 24, screen.width() - 80), min(size.height() + 48, screen.height() - 80))
        corner = self._window.geometry().topLeft()
        step = 80 + _CASCADE * (len(self.panels) % 10)
        dock.move(max(screen.left(), min(corner.x() + step + 200, screen.right() - dock.width())),
                  max(screen.top() + 30, min(corner.y() + step, screen.bottom() - dock.height())))  # fmt: skip
        self.panels[component_id], self._docks[component_id] = panel, dock
        dock.show()
        self._on_state(self.bench.simulation.state)
        return panel

    @staticmethod
    def _title(part: Component) -> str:
        return f"{part.reference} \u2013 {part.symbol.description or part.symbol.name}"

    def owner_of(self, widget: QWidget) -> str:
        """Return the id of the instrument whose panel a widget is in, or an empty text."""
        return next((key for key, dock in self._docks.items() if dock is widget or dock.isAncestorOf(widget)), "")

    def dock(self, component_id: str) -> QDockWidget:
        """Return the window of an open instrument."""
        return self._docks[component_id]

    def close_panel(self, component_id: str) -> None:
        """Close an instrument. Its settings are kept in the component."""
        panel, dock = self.panels.pop(component_id, None), self._docks.pop(component_id, None)
        if panel is not None and dock is not None:
            panel.release()
            dock.removeEventFilter(self)
            self._window.removeDockWidget(dock)
            dock.deleteLater()

    def close_all(self) -> None:
        """Close all instruments."""
        for component_id in list(self.panels):
            self.close_panel(component_id)

    def shut_down(self) -> None:
        """Close everything for good."""
        self._timer.stop()
        self.close_all()
        self.background.close()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() is QEvent.Type.Close:
            for component_id, dock in list(self._docks.items()):
                if dock is watched:
                    self.close_panel(component_id)
        return super().eventFilter(watched, event)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self.bench.theme = theme
        for panel in self.panels.values():
            panel.set_theme(theme)

    # -- updates ----------------------------------------------------------------------------- #

    def _on_state(self, state: SimulationState) -> None:
        if state is SimulationState.RUNNING and self.panels:
            self._timer.start()
        else:
            self._timer.stop()
        self._refresh_all()

    def _on_frame(self) -> None:
        self._frame += 1
        if not self.panels:
            self._timer.stop()
        for index, panel in enumerate(self._present()):
            if (self._frame + index) % panel.interval == 0 and panel.isVisible():
                self._refresh(panel)

    def _refresh_all(self) -> None:
        for panel in self._present():
            self._refresh(panel)

    def _present(self) -> list[InstrumentPanel]:
        """Return the panels whose instrument exists; while another project is being opened, there may be others."""
        parts = self.bench.document.project.root_sheet.components
        return [panel for component_id, panel in self.panels.items() if component_id in parts]

    @staticmethod
    def _refresh(panel: InstrumentPanel) -> None:
        try:
            panel.refresh()
        except Exception:
            # An error here would otherwise come back sixty times a second.
            logger.exception("an instrument failed and is no longer updated")
            panel.refresh = lambda: None  # type: ignore[method-assign]

    def _on_tuned(self, _sheet: str, component_id: str, is_electrical: bool) -> None:
        for key, panel in self.panels.items():
            if key == component_id:
                panel.reload()
            elif is_electrical:
                panel.circuit_changed()

    def _on_edit(self, _sheet: str = "") -> None:
        parts = self.bench.document.project.root_sheet.components
        for component_id, panel in list(self.panels.items()):
            if component_id not in parts:
                self.close_panel(component_id)
            else:
                self._docks[component_id].setWindowTitle(self._title(parts[component_id]))
                panel.reload()
                panel.circuit_changed()

    # -- probes ---------------------------------------------------------------------------------- #

    def attach_probe(self, scene: SchematicScene, payload: bytes, position: QPointF) -> bool:
        """Connect the input that was dropped at a place on the sheet."""
        data = json.loads(payload)
        panel = self.panels.get(data["component"])
        if panel is None or scene.sheet_name != self.bench.document.project.root:
            self.message.emit("Probes can only be attached on the top-level sheet.")
            return False
        net = self._net_at(scene, position)
        targets = [ref for ref in net.pins if ref.component_id != data["component"]] if net is not None else []
        if net is None or not (targets or net.pins):
            self.message.emit("Drop the probe on a wire or pin that is connected to a component.")
            return False
        # A pin is remembered rather than the net, whose name may change with the drawing.
        target = (targets or net.pins)[0]
        panel.attach_probe(int(data["pin"]), target.component_id, target.pin_number)
        self.message.emit(f"{panel.part.reference} now measures {'ground' if net.is_ground else net.name}.")
        return True

    @staticmethod
    def _net_at(scene: SchematicScene, position: QPointF) -> Net | None:
        item = scene.item_at(position)
        if isinstance(item, WireItem):
            return scene.connectivity.net_of_wire(item.item_id)
        if isinstance(item, LabelItem):
            return scene.connectivity.net_of_label(item.item_id)
        if isinstance(item, ComponentItem):
            for pin, at in item.component.pin_positions():
                if max(abs(at.x - position.x()), abs(at.y - position.y())) <= _PIN_REACH:
                    return scene.connectivity.net_of_pin(item.item_id, pin.number)
        return None

    def probe_marks(self, scene: SchematicScene) -> list[tuple[QPointF, str]]:
        """Return where probes are attached, to be written on the sheet."""
        if scene.sheet_name != self.bench.document.project.root:
            return []
        marks = []
        for panel in self._present():
            for pin in panel.part.symbol.ordered_pins:
                if (place := panel.probe_place(pin.number)) is not None:
                    part = scene.sheet.components[place[0]]
                    if any(place[1] == other.number for other in part.symbol.pins):
                        at = part.pin_position(place[1])
                        marks.append((QPointF(at.x + 6, at.y - 10), f"\u25c4 {panel.part.reference} {pin.name}"))
        return marks
