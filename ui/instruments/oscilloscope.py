"""The oscilloscope, with two or four channels."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSlider,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.analysis.csv_export import Block
from core.analysis.scope import COUPLINGS, Array, Trigger, coupled, measure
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

COLUMNS, ROWS = 10, 8
"""Divisions of the screen."""

_SEARCH = 4
"""Sweeps of data that are searched for a trigger."""
_TABLE_INTERVAL = 0.2
_SLIDER_STEPS = 1000
_SLOPES = {"Rising": "rise", "Falling": "fall", "Either": "either"}
_HEADINGS = ("Vpp", "Max", "Min", "Mean", "RMS", "AC RMS", "Freq", "Duty", "Rise", "@ T1", "@ T2", "T2 \u2212 T1")
_POSITIONS = [round(-5 + 0.1 * index, 1) for index in range(101)]


@dataclass
class Capture:
    """The data of one sweep.

    Attributes:
        t: Times of all samples.
        channels: Voltages by channel number, as measured, before coupling.
        origin: The time in the middle of the screen.
        triggered: Whether a trigger was found.
    """

    t: Array = field(default_factory=lambda: np.empty(0))
    channels: dict[int, Array] = field(default_factory=dict)
    origin: float = 0.0
    triggered: bool = False


class Oscilloscope(InstrumentPanel):
    """Shows voltages over time, with triggers, cursors and measurements."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.numbers = [pin.number for pin in self.part.symbol.ordered_pins]
        self._names = {pin.number: pin.name for pin in self.part.symbol.ordered_pins}
        self.capture = Capture()
        self.is_running = True
        self._armed_at: float | None = None  # single sweep: only later triggers count
        self._next_table = 0.0

        self.plot = make_plot(bench.theme)
        self.plot.setMinimumSize(520, 400)
        self.plot.setRange(xRange=(-COLUMNS / 2, COLUMNS / 2), yRange=(-ROWS / 2, ROWS / 2), padding=0)
        self.plot.showGrid(True, True, 0.45)
        for name in ("left", "bottom"):
            axis = self.plot.getAxis(name)
            axis.setTickSpacing(1, 0.2)
            axis.setStyle(showValues=False, tickLength=0)
        self._curves = {number: make_curve(self.plot) for number in self.numbers}
        self._level_line = pg.InfiniteLine(angle=0, movable=True)
        self._level_line.sigDragged.connect(self._on_level_dragged)
        self.plot.addItem(self._level_line)
        self._cursor_lines = [pg.InfiniteLine(angle=90, movable=True, label=f"T{n + 1}",
                                              labelOpts={"position": 0.96}) for n in range(2)]  # fmt: skip
        for index, line in enumerate(self._cursor_lines):
            line.setBounds((-COLUMNS / 2, COLUMNS / 2))
            line.sigDragged.connect(lambda _line: self.update_table())
            line.sigPositionChangeFinished.connect(
                lambda line, index=index: self.store(**{f"cursor{index + 1}": float(line.value())})
            )
            self.plot.addItem(line)
        self.status = TextLine()

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, _SLIDER_STEPS)
        self.slider.setValue(_SLIDER_STEPS)
        self.slider.setToolTip("Which part of a finished recording is shown")
        self.slider.valueChanged.connect(lambda _value: self.acquire())

        self.table = QTableWidget(len(self.numbers), len(_HEADINGS))
        self.table.setHorizontalHeaderLabels(list(_HEADINGS))
        self.table.setVerticalHeaderLabels([self._names[number] for number in self.numbers])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setMaximumHeight(32 + 30 * len(self.numbers))
        self.time_readout = TextLine()

        display = QVBoxLayout()
        display.addWidget(self.status)
        display.addWidget(self.plot, 1)
        display.addWidget(self.slider)
        display.addWidget(self.time_readout)
        display.addWidget(self.table)
        controls = QVBoxLayout()
        controls.addWidget(self._make_time_group())
        controls.addWidget(self._make_channel_group())
        controls.addWidget(self._make_trigger_group())
        controls.addStretch()
        layout = QHBoxLayout(self)
        layout.addLayout(display, 1)
        layout.addLayout(controls)
        self.set_theme(bench.theme)
        self.reload()

    # -- controls ----------------------------------------------------------------------- #

    def _make_time_group(self) -> QGroupBox:
        group = QGroupBox("Time")
        self.timebase = Knob("Time/div", decade_steps(1e-9, 5), "s", 1e-3)
        self.timebase.changed.connect(lambda value: self.store(timebase=value))
        self.position = Knob("Position", _POSITIONS, "div", 0.0)
        self.position.changed.connect(lambda value: self.store(position=value))
        self.run_button = QPushButton("Stop")
        self.run_button.clicked.connect(self.toggle_run)
        self.single_button = QPushButton("Single")
        self.single_button.setToolTip("Wait for the next trigger, show it and stop")
        self.single_button.clicked.connect(self.arm_single)
        self.xy_box = QCheckBox("XY (A, B)")
        self.xy_box.setToolTip("Show channel B against channel A")
        self.xy_box.clicked.connect(lambda on: self.store(xy=int(on)))
        self.cursor_box = QCheckBox("Cursors")
        self.cursor_box.clicked.connect(lambda on: self.store(cursors=int(on)))
        layout = QGridLayout(group)
        layout.addWidget(self.timebase, 0, 0, 2, 1)
        layout.addWidget(self.position, 0, 1, 2, 1)
        layout.addWidget(self.run_button, 0, 2)
        layout.addWidget(self.single_button, 1, 2)
        layout.addWidget(self.xy_box, 0, 3)
        layout.addWidget(self.cursor_box, 1, 3)
        layout.addWidget(self.export_button(), 2, 2, 1, 2)
        return group

    def _make_channel_group(self) -> QGroupBox:
        group = QGroupBox("Channels")
        layout = QGridLayout(group)
        self.channel_boxes: dict[int, QCheckBox] = {}
        self.handles: dict[int, ProbeHandle] = {}
        self.volts: dict[int, Knob] = {}
        self.offsets: dict[int, Knob] = {}
        self.couplings: dict[int, Choice] = {}
        for column, number in enumerate(self.numbers):
            color = self.bench.theme.series[column]
            box = QCheckBox("On")
            box.clicked.connect(lambda on, number=number: self.store(**{f"on{number}": int(on)}))
            handle = ProbeHandle(self._names[number], color, self.component_id, number)
            handle.detached.connect(lambda number=number: self.detach_probe(number))
            volts = Knob("Volts/div", decade_steps(1e-6, 1e3), "V", 1.0)
            volts.changed.connect(lambda value, number=number: self.store(**{f"volts{number}": value}))
            offset = Knob("Position", _POSITIONS, "div", 0.0)
            offset.changed.connect(lambda value, number=number: self.store(**{f"offset{number}": value}))
            coupling = Choice(COUPLINGS, "DC")
            coupling.chosen.connect(lambda value, number=number: self.store(**{f"coupling{number}": value}))
            for row, widget in enumerate((handle, box, volts, offset, coupling)):
                layout.addWidget(widget, row, column, Qt.AlignmentFlag.AlignHCenter)
            self.channel_boxes[number], self.handles[number] = box, handle
            self.volts[number], self.offsets[number], self.couplings[number] = volts, offset, coupling
        return group

    def _make_trigger_group(self) -> QGroupBox:
        group = QGroupBox("Trigger")
        self.source = Choice([self._names[number] for number in self.numbers], self._names[self.numbers[0]])
        self.source.chosen.connect(lambda value: self.store(source=value))
        self.kind = Choice(("Edge", "Pulse"), "Edge")
        self.kind.chosen.connect(lambda value: self.store(trigger=value))
        self.slope = Choice(tuple(_SLOPES), "Rising")
        self.slope.setToolTip("For pulses: rising means positive pulses, falling negative ones")
        self.slope.chosen.connect(lambda value: self.store(slope=value))
        self.mode = Choice(("Auto", "Normal"), "Auto")
        self.mode.setToolTip("Auto also shows signals that give no trigger; Normal waits for one")
        self.mode.chosen.connect(lambda value: self.store(mode=value))
        self.level = QuantityField(0.0, "V")
        self.level.changed.connect(lambda value: self.store(level=value))
        self.compare = Choice(("longer than", "shorter than"), "longer than")
        self.compare.chosen.connect(lambda value: self.store(compare=value))
        self.width_field = QuantityField(1e-3, "s", low=0.0)
        self.width_field.changed.connect(lambda value: self.store(width=value))
        layout = QGridLayout(group)
        rows = (("Source", self.source, "Mode", self.mode), ("Type", self.kind, "Slope", self.slope),
                ("Level", self.level, "", None), ("Pulse", self.compare, "", self.width_field))  # fmt: skip
        for row, (first, left, second, right) in enumerate(rows):
            layout.addWidget(QLabel(first), row, 0)
            layout.addWidget(left, row, 1)
            layout.addWidget(QLabel(second), row, 2)
            if right is not None:
                layout.addWidget(right, row, 3)
        return group

    def reload(self) -> None:
        self.timebase.set_value(self.number("timebase", 1e-3))
        self.position.set_value(self.number("position", 0.0))
        self.xy_box.setChecked(self.text("xy", "0") == "1")
        self.cursor_box.setChecked(self.text("cursors", "0") == "1")
        for number in self.numbers:
            self.channel_boxes[number].setChecked(self.text(f"on{number}", "1") == "1")
            self.volts[number].set_value(max(self.number(f"volts{number}", 1.0), 1e-9))
            self.offsets[number].set_value(self.number(f"offset{number}", 0.0))
            self.couplings[number].set_value(self.text(f"coupling{number}", "DC"))
            place = self.probe_place(number)
            target = ""
            if place is not None:
                part = self.bench.document.project.root_sheet.components[place[0]]
                target = f" \u2192 {part.reference}"
            self.handles[number].setText(f"{self._names[number]}{target}")
        self.source.set_value(self.text("source", self.source.currentText()))
        self.kind.set_value(self.text("trigger", "Edge"))
        self.slope.set_value(self.text("slope", "Rising"))
        self.mode.set_value(self.text("mode", "Auto"))
        self.compare.set_value(self.text("compare", "longer than"))
        self.level.set_value(self.number("level", 0.0))
        self.width_field.set_value(self.number("width", 1e-3))
        is_pulse = self.kind.currentText() == "Pulse"
        self.compare.setEnabled(is_pulse)
        self.width_field.setEnabled(is_pulse)
        for index, (line, default) in enumerate(zip(self._cursor_lines, (-2.0, 2.0)), start=1):
            line.setValue(self.number(f"cursor{index}", default))
            line.setVisible(self.cursor_box.isChecked() and not self.xy_box.isChecked())
        if self.is_running or self.simulation.state is not SimulationState.RUNNING:
            self.acquire()
        else:
            self.draw()

    # -- acquisition ------------------------------------------------------------------------ #

    @property
    def trigger(self) -> Trigger:
        """The trigger as set on the panel."""
        width = self.width_field.value if self.kind.currentText() == "Pulse" else None
        hysteresis = 0.1 * self.volts[self._source_number].value
        slope = _SLOPES[self.slope.currentText()]
        return Trigger(self.level.value, slope, width, self.compare.currentText() == "longer than", hysteresis)

    @property
    def _source_number(self) -> int:
        return self.numbers[max(0, self.source.currentIndex())]

    def toggle_run(self) -> None:
        """Freeze the screen, or let it follow the simulation again."""
        self.is_running = not self.is_running
        self._armed_at = None
        self._show_status()

    def arm_single(self) -> None:
        """Show the next trigger and then stop."""
        span = self.simulation.time_range()
        is_live = self.simulation.state is SimulationState.RUNNING
        self._armed_at = span[1] if span is not None and is_live else -math.inf
        self.is_running = True
        self.capture = Capture()
        self.draw()

    def refresh(self) -> None:
        if self.is_running:
            self.acquire()

    def acquire(self) -> None:
        """Take the latest sweep from the simulation."""
        is_live = self.simulation.state is SimulationState.RUNNING
        self.slider.setEnabled(not is_live)
        nets = {number: net for number in self.numbers
                if self.channel_boxes[number].isChecked() and (net := self.net(number)) is not None}  # fmt: skip
        timebase = self.timebase.value
        before, after = (COLUMNS / 2 + self.position.value) * timebase, (COLUMNS / 2 - self.position.value) * timebase
        end = None
        if not is_live and self.slider.value() < _SLIDER_STEPS and (span := self.simulation.time_range()) is not None:
            start = min(span[0] + before + after, span[1])
            end = start + (span[1] - start) * self.slider.value() / _SLIDER_STEPS
        found = self.simulation.recent(nets.values(), _SEARCH * (before + after), end) if nets else None
        if found is None or len(found[0]) == 0:
            self.capture = Capture()
            self.draw()
            return
        t, values = found
        channels = {number: values[net] for number, net in nets.items() if net in values}
        origin = self._find_origin(t, channels, before, after)
        if origin is not None:
            self.capture = Capture(t, channels, *origin)
            if self._armed_at is not None and origin[1]:
                self.is_running, self._armed_at = False, None
        self.draw()

    def _find_origin(
        self, t: Array, channels: dict[int, Array], before: float, after: float
    ) -> tuple[float, bool] | None:
        """Return the time in the middle of the screen, and whether it is a trigger."""
        source = channels.get(self._source_number)
        middle = self.position.value * self.timebase.value  # the trigger is this far right of the middle
        if source is not None:
            y = coupled(t, source, self.couplings[self._source_number].currentText())
            if self._armed_at is not None:
                time_found = self.trigger.first(t, y, before, after, self._armed_at)
            else:
                time_found = self.trigger.latest(t, y, before, after)
            if time_found is not None:
                return time_found - middle, True
        if self._armed_at is not None or self.mode.currentText() == "Normal":
            return None  # keep what is on the screen
        half = COLUMNS / 2 * self.timebase.value
        # A recording that does not fill the screen starts at its left edge.
        return (float(t[-1]) - half if t[-1] - t[0] >= 2 * half else float(t[0]) + half), False

    # -- display --------------------------------------------------------------------------------- #

    def visible_part(self) -> tuple[Array, dict[int, Array]]:
        """Return the samples on the screen, with the coupling applied."""
        capture, half = self.capture, COLUMNS / 2 * self.timebase.value
        low = max(0, int(np.searchsorted(capture.t, capture.origin - half)) - 1)
        high = int(np.searchsorted(capture.t, capture.origin + half, side="right")) + 1
        shown = {
            number: coupled(capture.t, y, self.couplings[number].currentText())[low:high]
            for number, y in capture.channels.items()
        }
        return capture.t[low:high], shown

    def draw(self) -> None:
        """Show the captured sweep with the present settings."""
        t, channels = self.visible_part()
        scaled = {number: y / self.volts[number].value + self.offsets[number].value for number, y in channels.items()}
        x = (t - self.capture.origin) / self.timebase.value
        first, second = self.numbers[:2]
        is_xy = self.xy_box.isChecked()
        nothing = np.empty(0)
        for index, number in enumerate(self.numbers):
            color = self.bench.theme.series[index]
            if not is_xy:
                draw_curve(self._curves[number], x if number in scaled else nothing, scaled.get(number, nothing), color)
            elif number == first and first in scaled and second in scaled:
                draw_curve(self._curves[number], scaled[first], scaled[second], color)
            else:
                draw_curve(self._curves[number], nothing, nothing, color)
        # A curve against another voltage goes to and fro, which clipping cannot handle.
        self._curves[first].setClipToView(not is_xy)
        self._curves[first].setDownsampling(ds=1 if is_xy else None, auto=not is_xy, method="peak")
        source = self._source_number
        self._level_line.setVisible(not is_xy)
        if not self._level_line.moving:
            self._level_line.setValue(self.level.value / self.volts[source].value + self.offsets[source].value)
        self._show_status()
        is_live = self.is_running and self.simulation.state is SimulationState.RUNNING
        if (now := time.monotonic()) >= self._next_table or not is_live:
            self._next_table = now + _TABLE_INTERVAL
            self.update_table()

    def _show_status(self) -> None:
        if not self.is_running:
            text = "Stopped"
        elif self._armed_at is not None:
            text = "Waiting for a trigger"
        elif self.simulation.state is not SimulationState.RUNNING:
            text = "Recording" if len(self.capture.t) else "No data: start a simulation"
        else:
            text = "Triggered" if self.capture.triggered else "Auto" if self.mode.currentText() == "Auto" else "Waiting"
        middle = f"    centre {quantity(self.capture.origin, 's')}" if len(self.capture.t) else ""
        self.status.setText(f"{text}{middle}")
        self.run_button.setText("Stop" if self.is_running else "Run")

    def update_table(self) -> None:
        """Measure what is on the screen."""
        t, channels = self.visible_part()
        has_cursors = self.cursor_box.isChecked() and len(t) > 0
        times = [self.capture.origin + float(line.value()) * self.timebase.value for line in self._cursor_lines]
        for row, number in enumerate(self.numbers):
            y = channels.get(number)
            if y is None or len(y) == 0:
                texts = [""] * len(_HEADINGS)
            else:
                m = measure(t, y)
                texts = [quantity(value, unit) for value, unit in (
                    (m.peak_to_peak, "V"), (m.maximum, "V"), (m.minimum, "V"), (m.mean, "V"), (m.rms, "V"),
                    (m.ac_rms, "V"), (m.frequency, "Hz"))]  # fmt: skip
                texts.append("\u2013" if math.isnan(m.duty) else f"{100 * m.duty:.1f} %")
                texts.append(quantity(m.rise_time, "s"))
                at = [float(np.interp(moment, t, y)) for moment in times]
                texts += [quantity(value, "V") for value in (*at, at[1] - at[0])] if has_cursors else [""] * 3
            for column, text in enumerate(texts):
                item = self.table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.table.setItem(row, column, item)
                if item.text() != text:
                    item.setText(text)
        gap = times[1] - times[0]
        rate = f"    1/\u0394T = {quantity(1 / abs(gap), 'Hz')}" if gap else ""
        self.time_readout.setText(
            f"T1 = {quantity(times[0], 's')}    T2 = {quantity(times[1], 's')}    \u0394T = {quantity(gap, 's')}{rate}"
            if has_cursors else ""
        )  # fmt: skip

    def csv_blocks(self) -> list[Block]:
        t, channels = self.visible_part()
        if not channels:
            return []
        table = np.column_stack((t, *channels.values()))
        titles = ("time [s]", *(f"{self._names[number]} [V]" for number in channels))
        return [Block(titles, len(table), lambda start, end: table[start:end])]

    def _on_level_dragged(self) -> None:
        source = self._source_number
        value = (float(self._level_line.value()) - self.offsets[source].value) * self.volts[source].value
        self.store(level=float(f"{value:.4g}"))

    def set_theme(self, theme: Theme) -> None:
        self.plot.setBackground(theme.canvas)
        for name in ("left", "bottom"):
            self.plot.getAxis(name).setPen(pg.mkPen(theme.muted))
        self._level_line.setPen(pg.mkPen(theme.selection, width=1, style=Qt.PenStyle.DashLine))
        self._level_line.setHoverPen(pg.mkPen(theme.selection, width=2))
        for line in self._cursor_lines:
            line.setPen(pg.mkPen(theme.text, width=1, style=Qt.PenStyle.DotLine))
            line.setHoverPen(pg.mkPen(theme.accent, width=2))
            line.label.setColor(theme.text)
        for index, number in enumerate(self.numbers):
            self.handles[number].set_color(theme.series[index])
        self.draw()
