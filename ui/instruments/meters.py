"""The multimeter, wattmeter and frequency counter, and the spectrum and distortion analyser."""

from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QButtonGroup, QCheckBox, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from core.analysis.csv_export import Block
from core.analysis.deck import AnalysisError
from core.analysis.scope import Array, Count, Power, count, coupled, decibels, measure, power
from core.analysis.spectrum import WINDOWS, Distortion, distortion, spectrum
from core.interactive import METER_MODES, meter_reading
from ui.instruments.base import Bench, InstrumentPanel
from ui.instruments.widgets import (
    Choice,
    ProbeHandle,
    QuantityField,
    Readout,
    draw_curve,
    make_curve,
    make_plot,
    quantity,
    style_axes,
)
from ui.theme import Theme

_METER_WINDOW = 0.1
_NO_READING = "- - -"
_UNITS = {"V": "V", "A": "A", "Ohm": "\u03a9", "dB": "dB"}
_NAMES = {"V": "V", "A": "A", "Ohm": "\u03a9", "dB": "dB"}


class Multimeter(InstrumentPanel):
    """Measures voltage, current, resistance and level."""

    interval = 12

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.display = Readout(_NO_READING, 30)
        self.display.setMinimumWidth(280)
        self.modes: dict[str, QPushButton] = {}
        self.couplings: dict[str, QPushButton] = {}
        grid = QGridLayout()
        for row, (names, table) in enumerate(((METER_MODES, self.modes), (("DC", "AC"), self.couplings))):
            group = QButtonGroup(self)
            for column, name in enumerate(names):
                button = QPushButton(_NAMES.get(name, name))
                button.setCheckable(True)
                group.addButton(button)
                grid.addWidget(button, row, column)
                table[name] = button
                if table is self.modes:
                    button.clicked.connect(lambda _on, name=name: self.adjust(mode=name))
                else:
                    button.clicked.connect(lambda _on, name=name: self.store(coupling=name))
        self.couplings["DC"].setToolTip("Average value")
        self.couplings["AC"].setToolTip("RMS value without the average")
        self.reference = QuantityField(1.0, "V", 1e-12)
        self.reference.setToolTip("Voltage that is 0 dB; use 774.6m for dBm in 600 \u03a9")
        self.reference.changed.connect(lambda value: self.store(reference=value))
        grid.addWidget(QLabel("0 dB ="), 1, 2)
        grid.addWidget(self.reference, 1, 3)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(self.display)
        layout.addLayout(grid)
        layout.addWidget(self.hint)
        layout.addStretch()
        self.set_theme(bench.theme)
        self.reload()

    @property
    def mode(self) -> str:
        """What is measured."""
        mode = self.part.params.get("mode", "V")
        return mode if mode in METER_MODES else "V"

    def reload(self) -> None:
        self.modes[self.mode].setChecked(True)
        self.couplings["AC" if self.text("coupling", "DC") == "AC" else "DC"].setChecked(True)
        self.reference.set_value(self.number("reference", 1.0))
        self.reference.setEnabled(self.mode == "dB")
        for button in self.couplings.values():
            button.setEnabled(self.mode != "Ohm")
        self.hint.setText({
            "A": "In this mode the meter is nearly a short circuit: connect it in series.",
            "Ohm": "Resistance is only correct when nothing else drives the circuit.",
        }.get(self.mode, ""))  # fmt: skip
        self.refresh()

    def refresh(self) -> None:
        self.display.setText(self.read())

    def read(self) -> str:
        """Return the text on the display."""
        nets = [self.simulation.pin_net(self.component_id, number) for number in (1, 2)]
        found = self.simulation.recent([net for net in nets if net is not None], _METER_WINDOW)
        if found is None or len(found[0]) == 0 or not all(net in found[1] for net in nets):
            return _NO_READING
        t, values = found
        # Of a short recording, only the end: the beginning is often settling.
        start = t[-1] - max((t[-1] - t[0]) / 2, 0.0) if t[-1] - t[0] < _METER_WINDOW * 0.9 else t[0]
        low = int(np.searchsorted(t, start))
        voltage = (values[nets[0] or ""] - values[nets[1] or ""])[low:]
        reading = measure(t[low:], voltage)
        is_ac = self.couplings["AC"].isChecked()
        value = reading.ac_rms if is_ac and self.mode != "Ohm" else reading.mean
        if self.mode == "Ohm":
            ohms = meter_reading("Ohm", reading.mean)
            return "OL" if math.isinf(ohms) else quantity(ohms, "\u03a9")
        if self.mode == "dB":
            level = decibels(value, self.reference.value)
            return "\u2212\u221e dB" if level < -300 else f"{level:.2f} dB"
        value = meter_reading(self.mode, value)
        return quantity(0.0 if abs(value) < 1e-12 else value, _UNITS[self.mode])

    def set_theme(self, theme: Theme) -> None:
        self.display.set_theme(theme)


def _settled(t: Array, window: float) -> int:
    """Return where to begin: of a short recording, only the end counts, as the beginning is often settling."""
    span = float(t[-1] - t[0])
    return int(np.searchsorted(t, t[-1] - span / 2)) if span < 0.9 * window else 0


class Wattmeter(InstrumentPanel):
    """Measures active power and power factor, from the products of all samples."""

    interval = 12

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.display = Readout(_NO_READING, 30)
        self.display.setMinimumWidth(300)
        self.factor = Readout(_NO_READING, 18)
        self.values = QLabel()
        self.values.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        hint = QLabel("Connect V+ and V\u2212 across the load, and I+ to I\u2212 in series with it.")
        hint.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(QLabel("Power factor"))
        row.addWidget(self.factor, 1)
        layout = QVBoxLayout(self)
        layout.addWidget(self.display)
        layout.addLayout(row)
        layout.addWidget(self.values)
        layout.addWidget(hint)
        layout.addStretch()
        self.set_theme(bench.theme)
        self.reload()

    def reload(self) -> None:
        self.refresh()

    def read(self) -> Power | None:
        """Measure the latest data; None if there is none."""
        nets = [self.simulation.pin_net(self.component_id, number) for number in (1, 2)]
        terms = self.simulation.pin_terms(self.component_id, 3)
        if terms is None or None in nets:
            return None
        found = self.simulation.recent([*(net for net in nets if net is not None), *(name for name, _ in terms)], _METER_WINDOW)
        if found is None or len(found[0]) == 0:
            return None
        t, values = found
        if any(net not in values for net in nets) or any(name not in values for name, _ in terms):
            return None
        current = np.zeros(len(t))
        for name, sign in terms:
            current = current + sign * values[name]
        voltage = values[nets[0] or ""] - values[nets[1] or ""]
        low = _settled(t, _METER_WINDOW)
        if len(t) == 1:  # an operating point
            return Power(float(voltage[0] * current[0]), abs(float(voltage[0])), abs(float(current[0])))
        return power(t[low:], voltage[low:], current[low:])

    def refresh(self) -> None:
        found = self.read()
        if found is None or math.isnan(found.active):
            self.display.setText(_NO_READING)
            self.factor.setText(_NO_READING)
            self.values.setText("No data: start a simulation")
            return
        self.display.setText(quantity(0.0 if abs(found.active) < 1e-15 else found.active, "W"))
        kind = "" if math.isnan(found.frequency) or abs(found.factor) > 0.9995 else " leading" if found.is_leading else " lagging"
        self.factor.setText("\u2013" if math.isnan(found.factor) else f"{found.factor:.3f}{kind}")
        self.values.setText(
            f"Apparent {quantity(found.apparent, 'VA')}    Reactive {quantity(found.reactive, 'var')}\n"
            f"Voltage {quantity(found.voltage, 'V')} RMS    Current {quantity(found.current, 'A')} RMS    "
            f"Frequency {quantity(found.frequency, 'Hz')}"
        )

    def set_theme(self, theme: Theme) -> None:
        self.display.set_theme(theme)
        self.factor.set_theme(theme)


_GATES = {"10 ms": 0.01, "100 ms": 0.1, "1 s": 1.0, "10 s": 10.0}


class FrequencyCounter(InstrumentPanel):
    """Counts the periods of a signal. The hysteresis keeps noise from being counted."""

    interval = 12

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.result = Count()
        self.display = Readout(_NO_READING, 30)
        self.display.setMinimumWidth(320)
        self.values = QLabel()
        self.values.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.automatic = QCheckBox("Automatic level")
        self.automatic.setToolTip("Trigger halfway between the extremes, with a fifth of the swing as hysteresis")
        self.automatic.clicked.connect(lambda on: self.store(auto=int(on)))
        self.level = QuantityField(0.0, "V")
        self.level.changed.connect(lambda value: self.store(level=value))
        self.hysteresis = QuantityField(0.1, "V", 0.0)
        self.hysteresis.setToolTip("The signal must go half of this past the level on both sides. Make it larger than the noise.")
        self.hysteresis.changed.connect(lambda value: self.store(hysteresis=value))
        self.coupling = Choice(("DC", "AC"), "DC")
        self.coupling.chosen.connect(lambda value: self.store(coupling=value))
        self.gate = Choice(tuple(_GATES), "100 ms")
        self.gate.setToolTip("How much of the signal is counted. A longer time gives a steadier average.")
        self.gate.chosen.connect(lambda value: self.store(gate=value))
        self.handle = ProbeHandle("IN", bench.theme.series[0], component_id, 1)
        self.handle.detached.connect(lambda: self.detach_probe(1))
        grid = QGridLayout()
        grid.addWidget(self.handle, 0, 0)
        grid.addWidget(self.automatic, 0, 1, 1, 3)
        for index, (title, widget) in enumerate((("Level", self.level), ("Hysteresis", self.hysteresis), ("Coupling", self.coupling), ("Gate", self.gate))):
            grid.addWidget(QLabel(title), 1 + index // 2, 2 * (index % 2))
            grid.addWidget(widget, 1 + index // 2, 2 * (index % 2) + 1)
        layout = QVBoxLayout(self)
        layout.addWidget(self.display)
        layout.addWidget(self.values)
        layout.addLayout(grid)
        layout.addStretch()
        self.set_theme(bench.theme)
        self.reload()

    def reload(self) -> None:
        is_automatic = self.text("auto", "1") == "1"
        self.automatic.setChecked(is_automatic)
        self.level.setEnabled(not is_automatic)
        self.hysteresis.setEnabled(not is_automatic)
        self.level.set_value(self.number("level", 0.0))
        self.hysteresis.set_value(self.number("hysteresis", 0.1))
        self.coupling.set_value(self.text("coupling", "DC"))
        self.gate.set_value(self.text("gate", "100 ms"))
        self.refresh()

    def refresh(self) -> None:
        net, window = self.net(1), _GATES[self.gate.currentText()]
        found = self.simulation.recent([net], window) if net is not None else None
        self.result = Count()
        if found is None or net is None or net not in found[1] or len(found[0]) < 2:
            self.display.setText(_NO_READING)
            self.values.setText("No data: start a simulation\n")
            return
        low = _settled(found[0], window)
        t, y = found[0][low:], coupled(found[0], found[1][net], self.coupling.currentText())[low:]
        level, hysteresis = self.level.value, self.hysteresis.value
        if self.automatic.isChecked():
            level, hysteresis = float(y.max() + y.min()) / 2, float(y.max() - y.min()) / 5
        self.result = result = count(t, y, level, hysteresis)
        if not result.periods:
            self.display.setText(_NO_READING)
            self.values.setText(f"The signal does not pass {quantity(level, 'V')} often enough:\nchange the level or the gate")
            return
        self.display.setText(f"{quantity(result.frequency, 'Hz')}")
        self.values.setText(
            f"Period {quantity(result.period, 's')}    Pulse width {quantity(result.width, 's')}    Duty cycle {100 * result.duty:.1f} %\n"
            f"Average of {result.periods} period{'s' if result.periods > 1 else ''}    Jitter {quantity(result.jitter, 's')} RMS"
        )

    def set_theme(self, theme: Theme) -> None:
        self.display.set_theme(theme)
        self.handle.set_color(theme.series[0])


_SPANS = {"Auto": 0.0, "32 periods": 32.0, "64 periods": 64.0, "128 periods": 128.0}
_LONGEST = 0.5
_FLOOR = 1e-12


class DistortionAnalyzer(InstrumentPanel):
    """Shows the spectrum of a signal, its distortion and its noise floor."""

    interval = 12

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.result: Distortion | None = None
        self._levels: tuple[Array, Array] = np.empty(0), np.empty(0)
        self.plot = make_plot(bench.theme)
        self.plot.setMinimumSize(480, 280)
        self.plot.setLabel("left", "Level (dBV)")
        self.plot.setLabel("bottom", "Frequency (Hz)")
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.plot.showGrid(True, True, 0.25)
        self._curve = make_curve(self.plot)
        self._marks = pg.ScatterPlotItem(size=9, symbol="t")
        self._floor_line = pg.InfiniteLine(angle=0, label="noise floor", labelOpts={"position": 0.9})
        self.plot.addItem(self._marks)
        self.plot.addItem(self._floor_line)

        self.window_box = Choice(tuple(WINDOWS), "Hann")
        self.window_box.chosen.connect(lambda value: self.store(window=value))
        self.span_box = Choice(tuple(_SPANS), "Auto")
        self.span_box.setToolTip("Length of signal that is analysed. A longer one shows finer details.")
        self.span_box.chosen.connect(lambda value: self.store(span=value))
        self.scale_box = Choice(("Logarithmic", "Linear"), "Logarithmic")
        self.scale_box.chosen.connect(lambda value: self.store(scale=value))
        self.handle = ProbeHandle("IN", bench.theme.series[0], component_id, 1)
        self.handle.detached.connect(lambda: self.detach_probe(1))
        self.thd = Readout(_NO_READING, 20)
        self.thd.setMinimumWidth(170)
        self.values = QLabel()
        self.values.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        controls = QHBoxLayout()
        for title, widget in (("Input", self.handle), ("Window", self.window_box), ("Length", self.span_box),
                              ("Frequency axis", self.scale_box)):  # fmt: skip
            controls.addWidget(QLabel(title))
            controls.addWidget(widget)
        controls.addStretch()
        controls.addWidget(self.export_button())
        results = QHBoxLayout()
        results.addWidget(QLabel("THD"))
        results.addWidget(self.thd)
        results.addWidget(self.values, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.plot, 1)
        layout.addLayout(results)
        self.set_theme(bench.theme)
        self.reload()

    def reload(self) -> None:
        self.window_box.set_value(self.text("window", "Hann"))
        self.span_box.set_value(self.text("span", "Auto"))
        self.scale_box.set_value(self.text("scale", "Logarithmic"))
        self.plot.setLogMode(x=self.scale_box.currentText() == "Logarithmic", y=False)
        self.refresh()

    def refresh(self) -> None:
        self.result = None
        net = self.net(1)
        found = self.simulation.recent([net], _LONGEST) if net is not None else None
        if found is None or net not in found[1] or len(found[0]) < 16:
            self._show_nothing("No signal")
            return
        t, y = found[0], found[1][net]
        window = self.window_box.currentText()
        try:
            t, y = self._last_periods(t, y)
            frequencies, amplitudes = spectrum(t, y, window)
            self._show_spectrum(frequencies, amplitudes)
            self.result = distortion(frequencies, amplitudes, window)
        except AnalysisError as exc:
            self._show_nothing(f"{str(exc)[:1].upper()}{str(exc)[1:]}")
            return
        self._show_result(self.result)

    def _last_periods(self, t: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        frequency = measure(t, y).frequency
        if math.isnan(frequency):
            return t, y
        periods = _SPANS[self.span_box.currentText()] or max(32.0, 4096 / max(1.0, len(t) / ((t[-1] - t[0]) * frequency)))
        # Whole periods: the ends then fit together, which even a rectangular window needs.
        available = math.floor((t[-1] - t[0]) * frequency * (1 + 1e-9))
        periods = min(math.ceil(periods), max(available, 1))
        start = t[-1] - periods / frequency
        low = max(0, int(np.searchsorted(t, start, side="right")) - 1)
        inside_t, inside_y = t[low:].copy(), y[low:].copy()
        if inside_t[0] < start:
            inside_y[0] = np.interp(start, t, y)
            inside_t[0] = start
        return inside_t, inside_y

    def _show_nothing(self, text: str) -> None:
        self.thd.setText(_NO_READING)
        self.values.setText(text)
        self._marks.setData([], [])
        self._floor_line.hide()
        if text == "No signal":
            self._levels = np.empty(0), np.empty(0)
            draw_curve(self._curve, np.empty(0), np.empty(0), self.bench.theme.series[0])

    def _show_spectrum(self, frequencies: np.ndarray, amplitudes: np.ndarray) -> None:
        # Levels are RMS values, as is usual for dBV.
        levels = 20 * np.log10(np.maximum(amplitudes[1:] / math.sqrt(2), _FLOOR))
        self._levels = frequencies[1:], levels
        draw_curve(self._curve, *self._levels, self.bench.theme.series[0], 1.4)
        top = 10 * math.ceil(float(levels.max()) / 10 + 0.5)
        bottom = max(-240.0, min(10 * math.floor(float(np.median(levels)) / 10 - 1), top - 60))
        self.plot.setYRange(bottom, top, padding=0)
        low, high = float(frequencies[1]), float(frequencies[-1])
        is_log = self.scale_box.currentText() == "Logarithmic"
        self.plot.setXRange(*((math.log10(low), math.log10(high)) if is_log else (0, high)), padding=0)

    def _show_result(self, result: Distortion) -> None:
        percent = 100 * result.thd
        self.thd.setText(f"{percent:.3g} %")
        ratio = decibels(result.thd)
        self.values.setText(
            f"THD {'\u2212\u221e' if math.isinf(ratio) else f'{ratio:.1f}'} dB    "
            f"THD+N {100 * result.thd_noise:.3g} %    SINAD {result.sinad:.1f} dB\n"
            f"Fundamental {quantity(result.frequency, 'Hz')}, {quantity(result.harmonics[0], 'V')} RMS    "
            f"Noise floor {decibels(max(result.noise_floor, _FLOOR)):.0f} dBV"
        )
        is_log = self.scale_box.currentText() == "Logarithmic"
        places = np.arange(1, len(result.harmonics) + 1) * result.frequency
        levels = [decibels(max(level, _FLOOR)) for level in result.harmonics]
        self._marks.setData(np.log10(places) if is_log else places, levels)
        self._floor_line.setValue(decibels(max(result.noise_floor, _FLOOR)))
        self._floor_line.show()

    def csv_blocks(self) -> list[Block]:
        table = np.column_stack(self._levels)
        return [Block(("frequency [Hz]", "level [dBV]"), len(table), lambda start, end: table[start:end])]

    def set_theme(self, theme: Theme) -> None:
        self.plot.setBackground(theme.canvas)
        style_axes(self.plot.getPlotItem(), theme)
        self.thd.set_theme(theme)
        self.handle.set_color(theme.series[0])
        self._marks.setBrush(pg.mkBrush(theme.series[1]))
        self._marks.setPen(pg.mkPen(theme.canvas))
        self._floor_line.setPen(pg.mkPen(theme.muted, width=1, style=Qt.PenStyle.DashLine))
        self._floor_line.label.setColor(theme.muted)
