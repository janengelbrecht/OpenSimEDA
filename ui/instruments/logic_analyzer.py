"""The logic analyser."""

from __future__ import annotations

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout

from core.analysis.csv_export import Block
from core.analysis.scope import LOGIC_FAMILIES, Array, Trigger, logic_levels, word_at
from core.engine.session import SimulationState
from ui.instruments.base import Bench, InstrumentPanel
from ui.instruments.widgets import (
    Choice,
    Knob,
    ProbeHandle,
    QuantityField,
    TextLine,
    decade_steps,
    draw_curve,
    make_curve,
    make_plot,
    quantity,
)
from ui.theme import Theme

_COLUMNS = 10
_SEARCH = 4
_SLIDER_STEPS = 1000
_HEIGHT = 0.7
_CUSTOM = "One level"
_SLOPES = {"Rising": "rise", "Falling": "fall", "Either": "either"}


class LogicAnalyzer(InstrumentPanel):
    """Shows the levels of 8 or 16 lines, and the number they form."""

    interval = 3

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        pins = self.part.symbol.ordered_pins
        self.numbers = [pin.number for pin in pins]
        self.is_running = True
        self.t: Array = np.empty(0)
        self.lines: dict[int, Array] = {}
        self.origin = 0.0
        self.plot = make_plot(bench.theme)
        self.plot.setMinimumSize(520, 320)
        self.plot.setRange(xRange=(0, _COLUMNS), yRange=(-len(pins), 0.2), padding=0)
        self.plot.showGrid(True, False, 0.35)
        self.plot.hideAxis("left")
        axis = self.plot.getAxis("bottom")
        axis.setTickSpacing(1, 0.5)
        axis.setStyle(showValues=False)
        self._curves = {number: make_curve(self.plot) for number in self.numbers}
        self._cursors = [pg.InfiniteLine(place, angle=90, movable=True, label=f"T{index + 1}", labelOpts={"position": 0.97},
                                         bounds=(0, _COLUMNS)) for index, place in enumerate((3.0, 7.0))]  # fmt: skip
        for index, line in enumerate(self._cursors, start=1):
            line.sigDragged.connect(lambda _line: self._show_values())
            line.sigPositionChangeFinished.connect(lambda line, index=index: self.store(**{f"cursor{index}": float(line.value())}))
            self.plot.addItem(line)

        self.timebase = Knob("Time/div", decade_steps(1e-9, 5), "s", 1e-3)
        self.timebase.changed.connect(lambda value: self.store(timebase=value))
        self.threshold = QuantityField(1.5, "V")
        self.threshold.setToolTip("Voltage above which a line counts as high")
        self.threshold.changed.connect(lambda value: self.store(threshold=value))
        self.family = Choice((_CUSTOM, *LOGIC_FAMILIES), _CUSTOM)
        self.family.setToolTip("What counts as low and high. Between the two levels a line is neither, and is drawn halfway.")
        self.family.chosen.connect(lambda value: self.store(family=value))
        self.source = Choice(("None", *(pin.name for pin in pins)), "None")
        self.source.chosen.connect(lambda value: self.store(source=value))
        self.slope = Choice(tuple(_SLOPES), "Rising")
        self.slope.chosen.connect(lambda value: self.store(slope=value))
        self.run_button = QPushButton("Stop")
        self.run_button.clicked.connect(self.toggle_run)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, _SLIDER_STEPS)
        self.slider.setValue(_SLIDER_STEPS)
        self.slider.valueChanged.connect(lambda _value: self.acquire())
        self.values = TextLine()

        controls = QHBoxLayout()
        controls.addWidget(self.timebase)
        fields = QGridLayout()
        for row, (title, widget) in enumerate((("Logic", self.family), ("Threshold", self.threshold), ("Trigger", self.source), ("Slope", self.slope))):
            fields.addWidget(QLabel(title), row % 2, 2 * (row // 2))
            fields.addWidget(widget, row % 2, 2 * (row // 2) + 1)
        fields.addWidget(self.run_button, 0, 4)
        fields.addWidget(self.export_button(), 1, 4)
        controls.addLayout(fields)
        controls.addStretch()
        names = QVBoxLayout()
        names.setContentsMargins(0, 4, 0, 6)
        self.handles: dict[int, ProbeHandle] = {}
        for index, pin in enumerate(pins):
            handle = ProbeHandle(pin.name, self._color(index), component_id, pin.number)
            handle.detached.connect(lambda number=pin.number: self.detach_probe(number))
            self.handles[pin.number] = handle
            names.addWidget(handle)
        middle = QHBoxLayout()
        middle.addLayout(names)
        middle.addWidget(self.plot, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(middle, 1)
        layout.addWidget(self.slider)
        layout.addWidget(self.values)
        self.set_theme(bench.theme)
        self.reload()

    def _color(self, index: int) -> str:
        return self.bench.theme.series[index % len(self.bench.theme.series)]

    @property
    def limits(self) -> tuple[float, float]:
        """The highest voltage of a zero, and the lowest one of a one."""
        level = self.threshold.value
        return LOGIC_FAMILIES.get(self.family.currentText(), (level, level))

    def reload(self) -> None:
        self.family.set_value(self.text("family", _CUSTOM))
        self.threshold.setEnabled(self.family.currentText() == _CUSTOM)
        self.timebase.set_value(self.number("timebase", 1e-3))
        self.threshold.set_value(self.number("threshold", 1.5))
        self.source.set_value(self.text("source", "None"))
        self.slope.set_value(self.text("slope", "Rising"))
        for index, line in enumerate(self._cursors, start=1):
            line.setValue(self.number(f"cursor{index}", 3.0 if index == 1 else 7.0))
        if self.is_running or self.simulation.state is not SimulationState.RUNNING:
            self.acquire()
        else:
            self.draw()

    def toggle_run(self) -> None:
        """Freeze the display, or let it follow the simulation again."""
        self.is_running = not self.is_running
        self.run_button.setText("Stop" if self.is_running else "Run")

    def refresh(self) -> None:
        if self.is_running:
            self.acquire()

    def acquire(self) -> None:
        """Take the latest levels from the simulation."""
        is_live = self.simulation.state is SimulationState.RUNNING
        self.slider.setEnabled(not is_live)
        span = _COLUMNS * self.timebase.value
        nets = {number: net for number in self.numbers if (net := self.net(number)) is not None}
        end = None
        if not is_live and self.slider.value() < _SLIDER_STEPS and (whole := self.simulation.time_range()) is not None:
            start = min(whole[0] + span, whole[1])
            end = start + (whole[1] - start) * self.slider.value() / _SLIDER_STEPS
        found = self.simulation.recent(nets.values(), _SEARCH * span, end)
        if found is None or len(found[0]) == 0:
            self.t, self.lines = np.empty(0), {}
        else:
            self.t = found[0]
            self.lines = {number: found[1][net] for number, net in nets.items() if net in found[1]}
            self.origin = self._find_origin(span)
        self.draw()

    def _find_origin(self, span: float) -> float:
        """Return the time at the left edge."""
        source = self.lines.get(self.source.currentIndex())
        if source is not None:
            low, high = self.limits
            trigger = Trigger((low + high) / 2, _SLOPES[self.slope.currentText()], hysteresis=high - low)
            before = span / _COLUMNS
            found = trigger.latest(self.t, source, before, span - before)
            if found is not None:
                return found - before
        return float(max(self.t[-1] - span, self.t[0]))

    def draw(self) -> None:
        """Show the captured levels."""
        span = _COLUMNS * self.timebase.value
        low = max(0, int(np.searchsorted(self.t, self.origin)) - 1)
        high = int(np.searchsorted(self.t, self.origin + span, side="right")) + 1
        for index, number in enumerate(self.numbers):
            y = self.lines.get(number)
            x, levels = np.empty(0), np.empty(0)
            if y is not None:
                x, levels = logic_levels(self.t[low:high], y[low:high], *self.limits)
            draw_curve(self._curves[number], (x - self.origin) / self.timebase.value, levels * _HEIGHT - index - 1 + 0.1,
                       self._color(index), 1.8)  # fmt: skip
        self._show_values()

    def value_at(self, cursor: int) -> int:
        """Return the number on the lines at a cursor; D0 counts one."""
        moment = self.origin + float(self._cursors[cursor].value()) * self.timebase.value
        return word_at(self.t, self._signals(), self.limits[1], moment)

    def _signals(self) -> list[Array]:
        silent = np.zeros(len(self.t))
        return [self.lines.get(number, silent) for number in self.numbers]

    def text_at(self, cursor: int) -> str:
        """Return the number at a cursor in several ways; a line that is neither low nor high is an x."""
        word, bits = self.value_at(cursor), len(self.numbers)
        moment = self.origin + float(self._cursors[cursor].value()) * self.timebase.value
        unknown = word_at(self.t, self._signals(), self.limits[0], moment) & ~word
        if unknown:
            return "".join("x" if unknown >> bit & 1 else "01"[word >> bit & 1] for bit in reversed(range(bits)))
        return f"{word:0{bits // 4}X} hex  {word:0{bits}b}  {word}"

    def csv_blocks(self) -> list[Block]:
        """The levels at each change on the display; empty cells are neither low nor high."""
        span = _COLUMNS * self.timebase.value
        low, high = int(np.searchsorted(self.t, self.origin)), int(np.searchsorted(self.t, self.origin + span, side="right"))
        if not self.lines or high <= low:
            return []
        t = self.t[low:high]
        limits = self.limits
        levels = np.column_stack([np.where(y[low:high] >= limits[1], 1.0, np.where(y[low:high] < limits[0], 0.0, 0.5))
                                  for y in self.lines.values()])  # fmt: skip
        changes = np.concatenate(([0], np.flatnonzero((levels[1:] != levels[:-1]).any(axis=1)) + 1))
        table = np.column_stack((t[changes], np.where(levels[changes] == 0.5, np.nan, levels[changes])))
        names = {pin.number: pin.name for pin in self.part.symbol.pins}
        return [Block(("time [s]", *(names[number] for number in self.lines)), len(table), lambda start, end: table[start:end])]

    def _show_values(self) -> None:
        if len(self.t) == 0:
            self.values.setText("No data: start a simulation")
            return
        texts = []
        for index, line in enumerate(self._cursors):
            moment = self.origin + float(line.value()) * self.timebase.value
            texts.append(f"T{index + 1} = {quantity(moment, 's')}:  {self.text_at(index)}")
        gap = (float(self._cursors[1].value()) - float(self._cursors[0].value())) * self.timebase.value
        self.values.setText("      ".join((*texts, f"\u0394T = {quantity(gap, 's')}")))

    def set_theme(self, theme: Theme) -> None:
        self.plot.setBackground(theme.canvas)
        self.plot.getAxis("bottom").setPen(pg.mkPen(theme.muted))
        for line in self._cursors:
            line.setPen(pg.mkPen(theme.text, width=1, style=Qt.PenStyle.DotLine))
            line.setHoverPen(pg.mkPen(theme.accent, width=2))
            line.label.setColor(theme.text)
        for index, handle in enumerate(self.handles.values()):
            handle.set_color(self._color(index))
        self.draw()
