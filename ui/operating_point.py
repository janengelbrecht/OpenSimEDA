"""Keeps the voltages and currents on the sheet up to date while the circuit is being changed."""

from __future__ import annotations

from PySide6.QtCore import QObject, QTimer, Signal

from core.analysis.bode import bare_circuit
from core.models import ModelError, NetlistGenerator, Severity
from core.probing import ProbeMap
from ui.background import BackgroundAnalysis, Data
from ui.document import Document
from ui.simulation import SimulationController

_DELAY_MS = 150
_KEY = "operating point"


class OperatingPointFollower(QObject):
    """Calculates an operating point in the background when the results no longer hold.

    It says nothing when that is impossible, as a circuit that is being drawn
    is seldom complete; the messages come when the user runs it.

    Signals:
        changed: There are other numbers to show.
    """

    changed = Signal()

    def __init__(self, document: Document, simulation: SimulationController, background: BackgroundAnalysis, parent: QObject) -> None:
        super().__init__(parent)
        self._document = document
        self._simulation = simulation
        self._background = background
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(_DELAY_MS)
        self._timer.timeout.connect(self._calculate)
        document.sheet_changed.connect(self.update)
        document.sheets_changed.connect(self.update)
        document.replaced.connect(self.update)
        simulation.results_changed.connect(self.update)
        simulation.state_changed.connect(self._on_state)

    def update(self, *_reason: object) -> None:
        """Start again if the numbers are shown and the results do not match the drawing."""
        self._background.cancel(_KEY)
        self._simulation.estimate = None
        if self._simulation.shows_operating_point and not self._simulation.has_valid_results and not self._simulation.is_active:
            self._timer.start()
        else:
            self._timer.stop()

    def _on_state(self, _state: object) -> None:
        # The circuit may have been changed just before the simulation ended.
        if self._simulation.estimate is None and not self._timer.isActive() and not self._background.is_busy:
            self.update()

    def _calculate(self) -> None:
        project = self._document.project
        try:
            netlist = NetlistGenerator(project).generate()
        except ModelError:
            return
        if any(item.severity is Severity.ERROR for item in netlist.diagnostics):
            return
        probe = ProbeMap(project.root_sheet, netlist)
        lines = [*bare_circuit(netlist.lines), " ".join((".save all", *probe.saved_vectors)), ".op", ".end"]

        def take(data: Data, error: str) -> None:
            if not error:
                self._simulation.estimate = probe, {name.casefold(): float(values[-1].real) for name, values in data.items() if len(values)}
                self.changed.emit()

        self._background.request(_KEY, lines, (), take)
