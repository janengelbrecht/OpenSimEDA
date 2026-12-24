"""What all instrument panels have in common."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QPushButton, QWidget

from core.analysis.csv_export import Block
from core.analysis.deck import AnalysisError
from core.models import Component, Netlist, NetlistGenerator, PinRef, Severity
from ui.background import BackgroundAnalysis, Data
from ui.document import Document
from ui.simulation import SimulationController
from ui.theme import Theme

_DELAY_MS = 30


@dataclass
class Bench:
    """What the instruments are connected to."""

    document: Document
    simulation: SimulationController
    background: BackgroundAnalysis
    theme: Theme
    restart: Callable[[], bool]
    export: Callable[[str, list[Block]], bool]
    """Asks for a file and writes a table with a title to it."""


def sentence(text: str) -> str:
    """Return a message with a capital letter."""
    return text[:1].upper() + text[1:]


class InstrumentPanel(QWidget):
    """The front panel of an instrument on the top-level sheet.

    Settings that change the circuit are parameters of the component; all
    others are attributes. Both are saved with the project and can be undone.

    Signals:
        message: A hint for the status bar.
    """

    message = Signal(str)
    interval = 1
    """Number of screen refreshes per update of this instrument."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__()
        self.bench = bench
        self.component_id = component_id

    @property
    def part(self) -> Component:
        """The component on the sheet."""
        return self.bench.document.project.root_sheet.components[self.component_id]

    @property
    def simulation(self) -> SimulationController:
        """The source of all signals."""
        return self.bench.simulation

    # -- settings ------------------------------------------------------------------ #

    def text(self, name: str, default: str) -> str:
        """Return a setting of the panel."""
        return self.part.attributes.get(name, default)

    def number(self, name: str, default: float) -> float:
        """Return a setting as a number; the default if it is not one."""
        try:
            return float(self.part.attributes.get(name, default))
        except ValueError:
            return default

    def store(self, **settings: object) -> None:
        """Change settings of the panel."""
        attributes = dict(self.part.attributes)
        attributes.update({name: f"{value:.9g}" if isinstance(value, float) else str(value) for name, value in settings.items()})
        self._tune(attributes=attributes)

    def adjust(self, **params: str) -> None:
        """Change settings that are part of the circuit."""
        self._tune(params={**self.part.params, **params})

    def _tune(self, params: dict[str, str] | None = None, attributes: dict[str, str] | None = None) -> None:
        self.bench.document.tune(self.bench.document.project.root, self.component_id, params=params, attributes=attributes)

    # -- signals ----------------------------------------------------------------------- #

    def net(self, pin_number: int) -> str | None:
        """Return the net that an input measures: at its probe, or else its pin."""
        place = self.probe_place(pin_number)
        found = self.simulation.pin_net(*place) if place is not None else None
        return found if found is not None else self.simulation.pin_net(self.component_id, pin_number)

    def probe_place(self, pin_number: int) -> tuple[str, int] | None:
        """Return the component and pin that a probe was attached to."""
        component_id, _, number = self.part.attributes.get(f"probe{pin_number}", "").partition(":")
        known = component_id in self.bench.document.project.root_sheet.components and number.isdigit()
        return (component_id, int(number)) if known else None

    def attach_probe(self, pin_number: int, component_id: str, target_pin: int) -> None:
        """Measure at the pin of another part instead of the own pin."""
        self.store(**{f"probe{pin_number}": f"{component_id}:{target_pin}"})

    def detach_probe(self, pin_number: int) -> None:
        """Measure at the own pin again."""
        if f"probe{pin_number}" in self.part.attributes:
            self._tune(attributes={key: v for key, v in self.part.attributes.items() if key != f"probe{pin_number}"})

    # -- export ------------------------------------------------------------------------- #

    def csv_blocks(self) -> list[Block]:
        """Return what is on the display as columns of numbers."""
        return []

    def export_button(self) -> QPushButton:
        """Return a button that saves what is on the display."""
        button = QPushButton("Save CSV\u2026")
        button.setToolTip("Save the values on the display for a spreadsheet")
        button.clicked.connect(lambda _on: self.export())
        return button

    def export(self) -> bool:
        """Save what is on the display."""
        blocks = self.csv_blocks()
        if not any(block.rows for block in blocks):
            self.message.emit(f"{self.part.reference} has nothing to save yet.")
            return False
        return self.bench.export(self.part.reference, blocks)

    # -- to be filled in ------------------------------------------------------------------ #

    def reload(self) -> None:
        """Bring the controls in line with the settings of the component."""

    def refresh(self) -> None:
        """Show the latest data. Called up to 60 times a second."""

    def circuit_changed(self) -> None:
        """The drawing has changed in a way that may matter."""

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""

    def release(self) -> None:
        """The panel is about to be closed."""


class CircuitPanel(InstrumentPanel):
    """An instrument that runs an analysis of its own in the background.

    Every change of the circuit starts a new one, so the display follows a
    potentiometer while it is being turned.
    """

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(_DELAY_MS)
        self._timer.timeout.connect(self.analyse)

    def circuit_changed(self) -> None:
        if not self._timer.isActive():  # not restarted, or a turning knob would keep it waiting
            self._timer.start()

    def netlist(self) -> Netlist:
        """Return the circuit as drawn.

        Raises:
            ModelError: if it cannot be simulated.
            AnalysisError: for the first error in it.
        """
        netlist = NetlistGenerator(self.bench.document.project).generate()
        for item in netlist.diagnostics:
            if item.severity is Severity.ERROR:
                raise AnalysisError(item.message)
        return netlist

    def net_in(self, netlist: Netlist, number: int) -> str:
        """Return the net at an input, or at its probe.

        Raises:
            AnalysisError: if the instrument is not part of the netlist.
        """
        place = self.probe_place(number)
        found = netlist.pin_nets.get(PinRef(*(place if place is not None else (self.component_id, number))))
        if found is None:
            raise AnalysisError("the instrument is not simulated")
        return found

    def request(self, lines: list[str], vectors: list[str], receive: Callable[[Data], None]) -> None:
        """Run a deck; ``receive`` gets the vectors, and may raise an AnalysisError."""

        def take(data: Data, error: str) -> None:
            if error:
                self.fail(error)
                return
            try:
                receive(data)
            except AnalysisError as exc:
                self.fail(str(exc))

        self.bench.background.request(self.component_id, lines, vectors, take)

    def fail(self, text: str) -> None:
        """Show why there is no result."""
        self.clear(sentence(text))

    def release(self) -> None:
        self._timer.stop()
        self.bench.background.cancel(self.component_id)

    # -- to be filled in ------------------------------------------------------------------ #

    def analyse(self) -> None:
        """Start an analysis of the circuit as drawn."""

    def clear(self, text: str) -> None:
        """Remove the result, and show a message."""
