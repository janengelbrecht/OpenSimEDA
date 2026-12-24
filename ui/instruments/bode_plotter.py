"""The Bode plotter, which works even when no simulation is running."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pyqtgraph as pg
from numpy.typing import NDArray
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSpinBox, QVBoxLayout

from core.analysis.bode import Response, bode_deck
from core.analysis.csv_export import Block
from core.analysis.deck import AnalysisError
from core.models import GROUND_NET, ModelError
from ui.instruments.base import Bench, CircuitPanel
from ui.instruments.widgets import ProbeHandle, QuantityField, draw_curve, make_curve, make_plot, quantity, show_frequencies, style_axes
from ui.theme import Theme


class BodePlotter(CircuitPanel):
    """Shows gain and phase from IN to OUT."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.response: Response | None = None
        self.gain_plot, self.phase_plot = make_plot(bench.theme), make_plot(bench.theme)
        for plot, label in ((self.gain_plot, "Gain (dB)"), (self.phase_plot, "Phase (\u00b0)")):
            plot.setMinimumSize(480, 170)
            plot.setLogMode(x=True, y=False)
            plot.showGrid(True, True, 0.25)
            plot.setLabel("left", label)
            plot.getAxis("left").setWidth(58)
            plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.phase_plot.getAxis("left").setTickSpacing(45, 15)
        self.phase_plot.setLabel("bottom", "Frequency (Hz)")
        self.phase_plot.setXLink(self.gain_plot)
        self._curves = make_curve(self.gain_plot), make_curve(self.phase_plot)
        self._cursors = [pg.InfiniteLine(math.log10(1e3), angle=90, movable=True) for _ in range(2)]
        for line, plot in zip(self._cursors, (self.gain_plot, self.phase_plot)):
            line.sigDragged.connect(self._on_cursor_dragged)
            line.sigPositionChangeFinished.connect(lambda line: self.store(cursor=10 ** float(line.value())))
            plot.addItem(line)

        self.start_field = QuantityField(10.0, "Hz", 1e-6, 1e12)
        self.stop_field = QuantityField(1e6, "Hz", 1e-6, 1e12)
        self.start_field.changed.connect(lambda value: self.store(start=value))
        self.stop_field.changed.connect(lambda value: self.store(stop=value))
        self.points_box = QSpinBox()
        self.points_box.setRange(5, 1000)
        self.points_box.setKeyboardTracking(False)
        self.points_box.setValue(50)
        self.points_box.valueChanged.connect(self._on_points)
        self.handles = {
            1: ProbeHandle("IN", bench.theme.series[0], component_id, 1),
            2: ProbeHandle("OUT", bench.theme.series[1], component_id, 2),
        }
        controls = QHBoxLayout()
        for number, handle in self.handles.items():
            handle.detached.connect(lambda number=number: self.detach_probe(number))
            controls.addWidget(handle)
        for title, field in (("From", self.start_field), ("To", self.stop_field), ("Points/decade", self.points_box)):
            controls.addWidget(QLabel(title))
            controls.addWidget(field)
        controls.addStretch()
        controls.addWidget(self.export_button())
        self.readout = QLabel()
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.gain_plot, 1)
        layout.addWidget(self.phase_plot, 1)
        layout.addWidget(self.readout)
        layout.addWidget(self.summary)
        self.set_theme(bench.theme)
        self.reload()

    def _on_points(self, value: int) -> None:
        self.store(points=value)

    def _on_cursor_dragged(self, line: pg.InfiniteLine) -> None:
        for other in self._cursors:
            if other is not line:
                other.setValue(line.value())
        self._show_cursor()

    def reload(self) -> None:
        self.start_field.set_value(self.number("start", 10.0))
        self.stop_field.set_value(self.number("stop", 1e6))
        self.points_box.blockSignals(True)
        self.points_box.setValue(round(self.number("points", 50)))
        self.points_box.blockSignals(False)
        cursor = self.number("cursor", 1e3)
        for line in self._cursors:
            line.setValue(math.log10(cursor) if cursor > 0 else 3.0)
        self._show_cursor()
        self.circuit_changed()

    def analyse(self) -> None:
        """Start an analysis of the circuit as drawn."""
        try:
            netlist = self.netlist()
            source, output = (self.net_in(netlist, number) for number in (1, 2))
            lines = bode_deck(netlist.lines, source, self.start_field.value, self.stop_field.value, self.points_box.value())
        except (ModelError, AnalysisError) as exc:
            self.fail(str(exc))
            return
        wanted = [name for name in (source, output) if name != GROUND_NET]

        def receive(data: dict[str, NDArray[Any]]) -> None:
            silent = np.zeros(len(data["frequency"]))
            self.response = Response.of(data["frequency"], data.get(output, silent), data.get(source, silent))
            self._show()

        self.request(lines, ["frequency", *wanted], receive)

    def clear(self, text: str) -> None:
        self.response = None
        for curve in self._curves:
            draw_curve(curve, np.empty(0), np.empty(0), self.bench.theme.series[0])
        self.readout.setText("")
        self.summary.setText(text)

    def _show(self) -> None:
        response = self.response
        if response is None:
            return
        for index, (curve, y) in enumerate(zip(self._curves, (response.decibels, response.phase))):
            draw_curve(curve, response.frequency, y, self.bench.theme.series[index], 2)
        gain, phase = response.decibels, response.phase
        for plot, y, step in ((self.gain_plot, gain, 20.0), (self.phase_plot, phase, 45.0)):
            low, high = float(np.nanmin(y)), float(np.nanmax(y))
            low, high = step * math.floor(low / step - 0.1), step * math.ceil(high / step + 0.1)
            plot.setYRange(max(low, high - 300) if plot is self.gain_plot else low, high, padding=0)
        for plot in (self.phase_plot, self.gain_plot):
            show_frequencies(plot, *response.frequency[[0, -1]].real)
        cutoffs = ", ".join(quantity(value, "Hz") for value in response.cutoffs()[:4])
        self.summary.setText(f"Maximum {np.nanmax(gain):.2f} dB    \u22123 dB at {cutoffs or 'no frequency in this range'}")
        self._show_cursor()

    def _show_cursor(self) -> None:
        if self.response is None:
            return
        first, last = self.response.frequency[[0, -1]]
        frequency = 10 ** float(self._cursors[0].value())
        if not first <= frequency <= last:
            self.readout.setText("The cursor is outside the range")
            return
        gain, phase = self.response.at(frequency)
        self.readout.setText(f"Cursor {quantity(frequency, 'Hz')}:  {gain:.2f} dB,  {phase:.1f}\u00b0")

    def set_theme(self, theme: Theme) -> None:
        for plot in (self.gain_plot, self.phase_plot):
            plot.setBackground(theme.canvas)
            style_axes(plot.getPlotItem(), theme)
        for line in self._cursors:
            line.setPen(pg.mkPen(theme.text, width=1, style=Qt.PenStyle.DashLine))
            line.setHoverPen(pg.mkPen(theme.accent, width=2))
        for index, handle in enumerate(self.handles.values()):
            handle.set_color(theme.series[index])
        self._show()

    def csv_blocks(self) -> list[Block]:
        if self.response is None:
            return []
        table = np.column_stack((self.response.frequency.real, self.response.decibels, self.response.phase))
        return [Block(("frequency [Hz]", "gain [dB]", "phase [\u00b0]"), len(table), lambda start, end: table[start:end])]
