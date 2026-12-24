"""Instruments that test a circuit on their own, without a running simulation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pyqtgraph as pg
from numpy.typing import NDArray
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.analysis.bench import (
    DEVICES,
    Network,
    Sweep,
    curve_deck,
    device_kind,
    impedance_of,
    polar_grid,
    port_deck,
    read_table,
    smith_grid,
    split_curves,
    standing_wave_ratio,
    table_deck,
)
from core.analysis.csv_export import Block
from core.analysis.deck import AnalysisError
from core.logic import INPUTS, MAX_INPUTS, LogicError, gates_of, parse_logic, rows, simplified, table_of
from core.models import GROUND_NET, ModelError, Netlist
from io_parsers.logic import draw_gates
from ui.instruments.base import Bench, CircuitPanel, sentence
from ui.instruments.widgets import (
    Choice,
    ProbeHandle,
    QuantityField,
    draw_curve,
    make_curve,
    make_plot,
    quantity,
    show_frequencies,
    style_axes,
)
from ui.items import make_font
from ui.theme import Theme

Data = dict[str, NDArray[Any]]

# --------------------------------------------------------------------------- #
# IV analyser
# --------------------------------------------------------------------------- #

_PIN_NAMES = {"Diode": "1 anode, 2 cathode", "NPN": "1 collector, 2 base, 3 emitter", "NMOS": "1 drain, 2 gate, 3 source"}
_PIN_NAMES |= {"PNP": _PIN_NAMES["NPN"], "PMOS": _PIN_NAMES["NMOS"]}
_MAIN = {"": Sweep(0.0, 1.0, 201), "I": Sweep(0.0, 10.0, 201), "V": Sweep(0.0, 10.0, 201)}
_CONTROL = {"": Sweep(0.0, 0.0, 1), "I": Sweep(10e-6, 50e-6, 5), "V": Sweep(1.0, 5.0, 5)}
_MOST_CURVES = 30
_AUTO = "Automatic"


class IVAnalyzer(CircuitPanel):
    """Draws the characteristic curves of a diode or a transistor."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.kind = "Diode"
        self.curves: list[tuple[NDArray[Any], NDArray[Any]]] = []
        self.labels: list[str] = []
        self.plot = make_plot(bench.theme)
        self.plot.setMinimumSize(480, 320)
        self.plot.showGrid(True, True, 0.25)
        self.plot.getAxis("left").setWidth(64)
        self._lines: list[pg.PlotDataItem] = []
        self._texts: list[pg.TextItem] = []
        self._cursor = pg.InfiniteLine(0.5, angle=90, movable=True)
        self._cursor.sigDragged.connect(lambda _line: self._show_cursor())
        self._cursor.sigPositionChangeFinished.connect(lambda line: self.store(cursor=float(line.value())))
        self.plot.addItem(self._cursor)
        self.kind_box = Choice((_AUTO, *DEVICES), _AUTO)
        self.kind_box.setToolTip("Automatic finds out what is connected")
        self.kind_box.chosen.connect(lambda value: self.store(kind=value, **dict.fromkeys(self._fields, "")))
        self.pins_label = QLabel()
        self._fields: dict[str, QuantityField] = {}
        self.main_title, self.control_title = QLabel(), QLabel()
        grid = QGridLayout()
        grid.addWidget(QLabel("Part"), 0, 0)
        grid.addWidget(self.kind_box, 0, 1)
        grid.addWidget(self.pins_label, 0, 2, 1, 5)
        self.counts: dict[str, QSpinBox] = {}
        for row, (name, title, low, high) in enumerate((("main", self.main_title, 2, 2001), ("control", self.control_title, 1, _MOST_CURVES)), start=1):
            grid.addWidget(title, row, 0)
            for column, (end, text) in enumerate((("start", "from"), ("stop", "to"))):
                field = QuantityField(0.0, "V")
                field.changed.connect(lambda value, key=f"{name}_{end}": self.store(**{key: value}))
                self._fields[f"{name}_{end}"] = field
                grid.addWidget(QLabel(text), row, 1 + 2 * column, Qt.AlignmentFlag.AlignRight)
                grid.addWidget(field, row, 2 + 2 * column)
            box = QSpinBox()
            box.setRange(low, high)
            box.setKeyboardTracking(False)
            box.valueChanged.connect(lambda value, key=f"{name}_count": self.store(**{key: value}))
            self.counts[f"{name}_count"] = box
            grid.addWidget(QLabel("points" if name == "main" else "curves"), row, 5, Qt.AlignmentFlag.AlignRight)
            grid.addWidget(box, row, 6)
        grid.setColumnStretch(7, 1)
        self.readout = QLabel()
        self.readout.setWordWrap(True)
        self.readout.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bottom = QHBoxLayout()
        bottom.addWidget(self.readout, 1)
        bottom.addWidget(self.export_button())
        layout = QVBoxLayout(self)
        layout.addLayout(grid)
        layout.addWidget(self.plot, 1)
        layout.addLayout(bottom)
        self.set_theme(bench.theme)
        self.reload()

    def sweeps(self) -> tuple[Sweep, Sweep]:
        """Return the settings for the main voltage and for the control pin."""
        drive = DEVICES[self.kind][0]
        found = []
        for name, usual in (("main", _MAIN[drive]), ("control", _CONTROL[drive])):
            start, stop = (self.number(f"{name}_{end}", getattr(usual, end)) for end in ("start", "stop"))
            found.append(Sweep(start, stop, max(1, round(self.number(f"{name}_count", usual.count)))))
        return found[0], found[1]

    def reload(self) -> None:
        self.kind_box.set_value(self.text("kind", _AUTO))
        if (kind := self.kind_box.currentText()) in DEVICES:
            self.kind = kind
        self._cursor.setValue(self.number("cursor", 0.5))
        self._show_settings()
        self.circuit_changed()

    def _show_settings(self) -> None:
        drive = DEVICES[self.kind][0]
        names = {"": ("V", ""), "I": ("VCE", "IB"), "V": ("VDS", "VGS")}[drive]
        self.pins_label.setText(f"{self.kind}:  {_PIN_NAMES[self.kind]}")
        self.main_title.setText(names[0])
        self.control_title.setText(names[1])
        for name, sweep, unit in zip(("main", "control"), self.sweeps(), ("V", "A" if drive == "I" else "V")):
            for end in ("start", "stop"):
                field = self._fields[f"{name}_{end}"]
                field._unit = unit
                field.set_value(getattr(sweep, end))
                field.setEnabled(name == "main" or bool(drive))
            box = self.counts[f"{name}_count"]
            box.blockSignals(True)
            box.setValue(sweep.count)
            box.blockSignals(False)
            box.setEnabled(name == "main" or bool(drive))
        sign = "\u2212" if DEVICES[self.kind][1] < 0 else ""
        self.plot.setLabel("bottom", f"{names[0]} (V){'' if not sign else ', negative for this type'}")
        self.plot.setLabel("left", {"": "I", "I": "IC", "V": "ID"}[drive], units="A")

    def _find_kind(self, netlist: Netlist, nets: Sequence[str]) -> str:
        """Return what is connected: from its model, or else from its symbol."""
        if (chosen := self.kind_box.currentText()) in DEVICES:
            return chosen
        if found := device_kind(netlist.lines, nets):
            return found
        used = set(nets) - {GROUND_NET}
        for part in self.bench.document.project.root_sheet.components.values():
            if part.id != self.component_id and any(ref.component_id == part.id and net in used for ref, net in netlist.pin_nets.items()):
                for kind in DEVICES:
                    if part.symbol.name.casefold().startswith(kind.casefold()):
                        return kind
        raise AnalysisError("connect a diode or a transistor, or choose what kind of part it is")

    def analyse(self) -> None:
        """Start an analysis of the part that is connected."""
        try:
            netlist = self.netlist()
            nets = [self.net_in(netlist, number) for number in (1, 2, 3)]
            kind = self._find_kind(netlist, nets)
            if kind != self.kind:
                self.kind = kind
                self._show_settings()
            main, control = self.sweeps()
            if control.count > 1 and control.start == control.stop:
                raise AnalysisError("the curves need two different values at the control pin")
            own = self.part.reference
            deck = curve_deck(netlist.lines, nets, netlist.pin_nets.values(), own, kind, main, control)
        except (ModelError, AnalysisError) as exc:
            self.fail(str(exc))
            return
        drive, sign = DEVICES[kind]
        count = control.count if drive else 1

        def receive(data: Data) -> None:
            self.curves = split_curves(data["v-sweep"].real, data[current].real, count)
            unit = "A" if drive == "I" else "V"
            self.labels = [f"{'IB' if drive == 'I' else 'VGS'} = {quantity(sign * float(value), unit)}" for value in control.values] if drive else [""]
            self._show()

        current = f"v_{own.lower()}_m#branch"
        self.request(deck, ["v-sweep", current], receive)

    def clear(self, text: str) -> None:
        self.curves = []
        self._show()
        self.readout.setText(text)

    def _show(self) -> None:
        for item in (*self._lines, *self._texts):
            self.plot.removeItem(item)
        self._lines, self._texts = [], []
        for index, ((x, y), label) in enumerate(zip(self.curves, self.labels)):
            color = self.bench.theme.series[index % len(self.bench.theme.series)]
            line = pg.PlotDataItem(x, y, pen=pg.mkPen(color, width=2), antialias=True)
            self.plot.addItem(line)
            self._lines.append(line)
            if label:
                text = pg.TextItem(label, color=color, anchor=(1, 1) if x[-1] >= x[0] else (0, 1))
                text.setPos(float(x[-1]), float(y[-1]))
                self.plot.addItem(text, ignoreBounds=True)
                self._texts.append(text)
        if self.curves:
            everything = np.concatenate([y for _, y in self.curves])
            low, high = min(float(everything.min()), 0.0), max(float(everything.max()), 0.0)
            room = 0.08 * (high - low) or 1e-12
            self.plot.setYRange(low - room, high + room, padding=0)
            x = self.curves[0][0]
            self.plot.setXRange(float(x.min()), float(x.max()), padding=0.01)
            self._show_cursor()

    def _show_cursor(self) -> None:
        if not self.curves:
            return
        place = float(self._cursor.value())
        x = self.curves[0][0]
        if not x.min() <= place <= x.max():
            self.readout.setText("Drag the cursor into the picture to read values")
            return
        texts = []
        for (x, y), label in zip(self.curves, self.labels):
            order = 1 if x[-1] >= x[0] else -1
            current = float(np.interp(place, x[::order], y[::order]))
            texts.append(f"{label}: {quantity(current, 'A')}" if label else quantity(current, "A"))
        self.readout.setText(f"At {quantity(place, 'V')}:   " + ",   ".join(texts))

    def csv_blocks(self) -> list[Block]:
        if not self.curves:
            return []
        table = np.column_stack([self.curves[0][0], *(y for _, y in self.curves)])
        titles = ("voltage [V]", *(f"current [A] {label}".strip() for label in self.labels))
        return [Block(titles, len(table), lambda start, end: table[start:end])]

    def set_theme(self, theme: Theme) -> None:
        self.plot.setBackground(theme.canvas)
        style_axes(self.plot.getPlotItem(), theme)
        self._cursor.setPen(pg.mkPen(theme.text, width=1, style=Qt.PenStyle.DashLine))
        self._cursor.setHoverPen(pg.mkPen(theme.accent, width=2))
        self._show()


# --------------------------------------------------------------------------- #
# Network analyser
# --------------------------------------------------------------------------- #

_PARAMETERS = ("S11", "S21", "S12", "S22")


class NetworkAnalyzer(CircuitPanel):
    """Shows the scattering parameters between two ports."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.network: Network | None = None
        self.chart, self.levels = make_plot(bench.theme), make_plot(bench.theme)
        self.chart.setMinimumSize(340, 340)
        self.chart.setAspectLocked(True)
        self.chart.hideAxis("left")
        self.chart.hideAxis("bottom")
        self.levels.setMinimumSize(380, 260)
        self.levels.setLogMode(x=True, y=False)
        self.levels.showGrid(True, True, 0.25)
        self.levels.setLabel("left", "Magnitude (dB)")
        self.levels.setLabel("bottom", "Frequency (Hz)")
        self.levels.getAxis("bottom").enableAutoSIPrefix(False)
        self._grid: list[pg.PlotDataItem] = []
        self._traces = {name: pg.PlotDataItem() for name in _PARAMETERS}
        self._curves = {name: make_curve(self.levels) for name in _PARAMETERS}
        self._marks = pg.ScatterPlotItem(size=10)
        for trace in self._traces.values():
            self.chart.addItem(trace)
        self.chart.addItem(self._marks)
        self._cursor = pg.InfiniteLine(6, angle=90, movable=True)
        self._cursor.sigDragged.connect(lambda _line: self._show_cursor())
        self._cursor.sigPositionChangeFinished.connect(lambda line: self.store(cursor=10 ** float(line.value())))
        self.levels.addItem(self._cursor)

        self.view_box = Choice(("Smith", "Polar"), "Smith")
        self.view_box.setToolTip("The Smith chart shows the reflections S11 and S22; the polar plot all parameters")
        self.view_box.chosen.connect(lambda value: self.store(view=value))
        self.boxes: dict[str, QCheckBox] = {}
        self.fields = {
            "start": QuantityField(1e3, "Hz", 1e-6, 1e12), "stop": QuantityField(1e9, "Hz", 1e-6, 1e12),
            "impedance": QuantityField(50.0, "\u03a9", 1e-3, 1e9),
        }  # fmt: skip
        self.points_box = QSpinBox()
        self.points_box.setRange(2, 1000)
        self.points_box.setKeyboardTracking(False)
        self.points_box.valueChanged.connect(lambda value: self.store(points=value))
        controls = QHBoxLayout()
        self.handles = {number: ProbeHandle(f"P{number}", bench.theme.series[0], component_id, number) for number in (1, 2)}
        for number, handle in self.handles.items():
            handle.detached.connect(lambda number=number: self.detach_probe(number))
            controls.addWidget(handle)
        for title, name in (("From", "start"), ("To", "stop"), ("Z0", "impedance")):
            controls.addWidget(QLabel(title))
            controls.addWidget(self.fields[name])
            self.fields[name].changed.connect(lambda value, name=name: self.store(**{name: value}))
        controls.addWidget(QLabel("Points/decade"))
        controls.addWidget(self.points_box)
        controls.addStretch()
        shown = QHBoxLayout()
        shown.addWidget(self.view_box)
        for name in _PARAMETERS:
            box = QCheckBox(name)
            box.clicked.connect(lambda on, name=name: self.store(**{name: int(on)}))
            shown.addWidget(box)
            self.boxes[name] = box
        shown.addStretch()
        shown.addWidget(self.export_button())
        self.readout = QLabel()
        self.readout.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.readout.setMinimumHeight(5 * self.fontMetrics().height())
        self.readout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.readout.setWordWrap(True)
        plots = QHBoxLayout()
        plots.addWidget(self.chart, 1)
        plots.addWidget(self.levels, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(shown)
        layout.addLayout(plots, 1)
        layout.addWidget(self.readout)
        self.set_theme(bench.theme)
        self.reload()

    def reload(self) -> None:
        for name, usual in (("start", 1e3), ("stop", 1e9), ("impedance", 50.0)):
            self.fields[name].set_value(self.number(name, usual))
        self.points_box.blockSignals(True)
        self.points_box.setValue(round(self.number("points", 50)))
        self.points_box.blockSignals(False)
        self.view_box.set_value(self.text("view", "Smith"))
        for name, box in self.boxes.items():
            box.setChecked(self.text(name, "1") == "1")
        cursor = self.number("cursor", 1e6)
        self._cursor.setValue(math.log10(cursor) if cursor > 0 else 6.0)
        self._show()
        self.circuit_changed()

    def analyse(self) -> None:
        """Start an analysis of the circuit as drawn."""
        impedance = self.fields["impedance"].value
        try:
            netlist = self.netlist()
            nets = [self.net_in(netlist, number) for number in (1, 2)]
            limits = self.fields["start"].value, self.fields["stop"].value
            deck = port_deck(netlist.lines, nets, self.part.reference, impedance, *limits, self.points_box.value())
        except (ModelError, AnalysisError) as exc:
            self.fail(str(exc))
            return
        names = {name: f"s_{name[1]}_{name[2]}" for name in _PARAMETERS}

        def receive(data: Data) -> None:
            self.network = Network(data["frequency"].real, {name: data[vector] for name, vector in names.items()}, impedance)
            self._show()

        self.request(deck, ["frequency", *names.values()], receive)

    def clear(self, text: str) -> None:
        self.network = None
        self._show()
        self.readout.setText(text)

    def _shown(self, name: str) -> bool:
        return self.network is not None and self.boxes[name].isChecked()

    def _charted(self, name: str) -> bool:
        return self._shown(name) and (self.view_box.currentText() == "Polar" or name in ("S11", "S22"))

    def _show(self) -> None:
        theme, network = self.bench.theme, self.network
        is_smith = self.view_box.currentText() == "Smith"
        nothing = np.empty(0)
        reach = 1.0
        for name in _PARAMETERS:
            y = network.values[name] if network is not None and self._charted(name) else nothing
            reach = max(reach, float(np.abs(y).max())) if len(y) else reach
            self._traces[name].setData(y.real, y.imag, pen=pg.mkPen(self._color(name), width=2), antialias=True)
            level, x = nothing, nothing
            if network is not None and self._shown(name):
                x, level = network.frequency, 20 * np.log10(np.maximum(np.abs(network.values[name]), 1e-15))
            draw_curve(self._curves[name], x, level, self._color(name), 2)
        for item in self._grid:
            self.chart.removeItem(item)
        radius = 1.0 if is_smith else float(f"{reach * 1.02:.1g}") if reach > 1 else 1.0
        radius = radius if radius >= reach or is_smith else radius * 1.5
        self._grid = []
        for line in smith_grid() if is_smith else polar_grid(radius):
            item = pg.PlotDataItem(line.real, line.imag, pen=pg.mkPen(theme.border, width=1), antialias=True)
            item.setZValue(-5)
            self.chart.addItem(item)
            self._grid.append(item)
        size = 1.05 * max(radius, reach)
        self.chart.setRange(xRange=(-size, size), yRange=(-size, size), padding=0)
        if network is not None:
            show_frequencies(self.levels, *network.frequency[[0, -1]])
            shown = [20 * np.log10(np.maximum(np.abs(network.values[name]), 1e-15)) for name in _PARAMETERS if self._shown(name)]
            if shown:
                high = 10 * math.ceil(max(float(y.max()) for y in shown) / 10 + 0.1)
                low = 10 * math.floor(min(float(y.min()) for y in shown) / 10 - 0.1)
                self.levels.setYRange(max(low, high - 120), high, padding=0)
        self._show_cursor()

    def _color(self, name: str) -> str:
        return self.bench.theme.series[_PARAMETERS.index(name)]

    def _show_cursor(self) -> None:
        network = self.network
        if network is None:
            self._marks.setData([], [])
            return
        frequency = 10 ** float(self._cursor.value())
        if not network.frequency[0] * (1 - 1e-9) <= frequency <= network.frequency[-1] * (1 + 1e-9):
            self._marks.setData([], [])
            self.readout.setText("The cursor is outside the range")
            return
        values = network.at(frequency)
        spots = [name for name in _PARAMETERS if self._charted(name)]
        self._marks.setData([values[name].real for name in spots], [values[name].imag for name in spots],
                            brush=[pg.mkBrush(self._color(name)) for name in spots])  # fmt: skip
        lines = [f"At {quantity(frequency, 'Hz')}, {quantity(network.impedance, '\u03a9')}:"]
        for name in _PARAMETERS:
            value = values[name]
            level = 20 * math.log10(max(abs(value), 1e-15))
            text = f"{name} = {level:.2f} dB \u2220 {math.degrees(math.atan2(value.imag, value.real)):.1f}\u00b0"
            if name in ("S11", "S22"):
                z = impedance_of(value, network.impedance)
                ratio = standing_wave_ratio(value)
                text += (f"    Z = {quantity(z.real, '\u03a9')} {'\u2212' if z.imag < 0 else '+'} j{quantity(abs(z.imag), '\u03a9')}"
                         f"    VSWR {'\u221e' if ratio > 1e4 else f'{ratio:.2f}'}")  # fmt: skip
            lines.append(text)
        self.readout.setText("\n".join(lines))

    def csv_blocks(self) -> list[Block]:
        if self.network is None:
            return []
        columns, titles = [self.network.frequency], ["frequency [Hz]"]
        for name in _PARAMETERS:
            value = self.network.values[name]
            columns += [value.real, value.imag]
            titles += [f"{name} [real]", f"{name} [imaginary]"]
        table = np.column_stack(columns)
        return [Block(tuple(titles), len(table), lambda start, end: table[start:end])]

    def set_theme(self, theme: Theme) -> None:
        for plot in (self.chart, self.levels):
            plot.setBackground(theme.canvas)
        style_axes(self.levels.getPlotItem(), theme)
        self._cursor.setPen(pg.mkPen(theme.text, width=1, style=Qt.PenStyle.DashLine))
        self._cursor.setHoverPen(pg.mkPen(theme.accent, width=2))
        self._marks.setPen(pg.mkPen(theme.text))
        for name, box in self.boxes.items():
            box.setStyleSheet(f"QCheckBox {{ color: {self._color(name)}; font-weight: 600; }}")
        for index, handle in enumerate(self.handles.values()):
            handle.set_color(theme.series[index])
        self._show()


# --------------------------------------------------------------------------- #
# Logic converter
# --------------------------------------------------------------------------- #

_MARKS = {"0": False, "1": True, "X": None}


class LogicConverter(CircuitPanel):
    """Converts between a circuit, a truth table and an expression.

    Nothing happens until a button is pressed, since each conversion replaces
    what was there.
    """

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.table = QTableWidget()
        self.table.setMinimumSize(300, 300)
        self.table.setFont(make_font(10, mono=True))
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setToolTip("Click OUT to change it: 0, 1, or X if it does not matter")
        self.table.cellClicked.connect(self._on_clicked)
        self.inputs_box = QSpinBox()
        self.inputs_box.setRange(1, MAX_INPUTS)
        self.inputs_box.setKeyboardTracking(False)
        self.inputs_box.setToolTip("Begins a new, empty table")
        self.inputs_box.valueChanged.connect(lambda count: self._keep(INPUTS[:count], "0" * (1 << count)))
        self.expression = QLineEdit()
        self.expression.setFont(make_font(11, mono=True))
        self.expression.setPlaceholderText("A'B + C(D ^ E)")
        self.expression.setToolTip("' or ! for NOT, nothing or * for AND, + for OR, ^ for XOR; the words not, and, or, xor, nand, nor and xnor work too")
        self.expression.editingFinished.connect(self._on_edited)
        self.level = QuantityField(5.0, "V", 1e-3)
        self.level.setToolTip("Voltage of a logical one at the inputs. The output counts as one above half of it.")
        self.level.changed.connect(lambda value: self.store(level=value))
        self.slot = QuantityField(1e-6, "s", 1e-12)
        self.slot.setToolTip("How long each row is applied. The output is read at the end of it.")
        self.slot.changed.connect(lambda value: self.store(slot=value))
        self.buttons: dict[str, QPushButton] = {}
        column = QVBoxLayout()
        for name, text, tip, action in (
            ("table", "Circuit \u2192 Table", "Apply all combinations to the circuit at the pins of this instrument", self.analyse),
            ("simplify", "Table \u2192 Expression", "Find the shortest expression", self.simplify),
            ("fill", "Expression \u2192 Table", "Work out the table of the expression", self.fill_table),
            ("gates", "Expression \u2192 Circuit", "Draw the gates on the sheet", lambda: self.build(False)),
            ("nand", "Expression \u2192 NAND", "Draw the circuit with nothing but NAND gates", lambda: self.build(True)),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(lambda _on, action=action: action())
            column.addWidget(button)
            self.buttons[name] = button
        settings = QGridLayout()
        fields: tuple[tuple[str, QWidget], ...] = (("Inputs", self.inputs_box), ("High level", self.level), ("Time per row", self.slot))
        for row, (title, field) in enumerate(fields):
            settings.addWidget(QLabel(title), row, 0)
            settings.addWidget(field, row, 1)
        column.addLayout(settings)
        column.addStretch()
        column.addWidget(self.export_button())
        top = QHBoxLayout()
        top.addWidget(self.table, 1)
        top.addLayout(column)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addLayout(top, 1)
        layout.addWidget(QLabel("OUT ="))
        layout.addWidget(self.expression)
        layout.addWidget(self.note)
        self.reload()

    def circuit_changed(self) -> None:
        """The table is only made when the user asks for it."""

    # -- settings ------------------------------------------------------------------ #

    @property
    def names(self) -> str:
        """The inputs of the table, the one that changes slowest first."""
        found = self.text("inputs", "AB")
        return found if found and set(found) <= set(INPUTS) and len(set(found)) == len(found) else "AB"

    @property
    def outputs(self) -> str:
        """The column OUT, a character for each row."""
        found = self.text("table", "")
        return found if len(found) == 1 << len(self.names) and set(found) <= set(_MARKS) else "0" * (1 << len(self.names))

    def _keep(self, names: str, outputs: str, **others: str) -> None:
        self.store(inputs=names, table=outputs, **others)

    def reload(self) -> None:
        names, outputs = self.names, self.outputs
        self.inputs_box.blockSignals(True)
        self.inputs_box.setValue(len(names))
        self.inputs_box.blockSignals(False)
        self.level.set_value(self.number("level", 5.0))
        self.slot.set_value(self.number("slot", 1e-6))
        self.expression.setText(self.text("expression", ""))
        self.table.setRowCount(len(outputs))
        self.table.setColumnCount(len(names) + 1)
        self.table.setHorizontalHeaderLabels([*names, "OUT"])
        for row, bits in enumerate(rows(len(names))):
            for column, text in enumerate((*("01"[bit] for bit in bits), outputs[row])):
                item = self.table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.table.setItem(row, column, item)
                if item.text() != text:
                    item.setText(text)

    def _on_clicked(self, row: int, column: int) -> None:
        if column == len(self.names):
            outputs = self.outputs
            following = {"0": "1", "1": "X", "X": "0"}[outputs[row]]
            self._keep(self.names, outputs[:row] + following + outputs[row + 1 :])

    def _on_edited(self) -> None:
        if (text := self.expression.text().strip()) != self.text("expression", ""):
            self.store(expression=text)

    # -- conversions ----------------------------------------------------------------- #

    def analyse(self) -> None:
        """Find the table of the circuit, and its expression."""
        level, slot = self.level.value, self.slot.value
        try:
            netlist = self.netlist()
            used = {net for ref, net in netlist.pin_nets.items() if ref.component_id != self.component_id}
            nets = {name: self.net_in(netlist, number) for number, name in enumerate((*INPUTS, "OUT"), start=1)}
            output = nets.pop("OUT")
            wired = {name: net for name, net in nets.items() if net in used}
            if output not in used:
                raise AnalysisError("connect OUT to the output of the circuit")
            if output in wired.values():
                raise AnalysisError("OUT is connected to an input")
            deck = table_deck(netlist.lines, list(wired.values()), output, self.part.reference, level, slot)
        except (ModelError, AnalysisError) as exc:
            self.fail(str(exc))
            return
        names = "".join(wired)

        def receive(data: Data) -> None:
            table = read_table(data["time"].real, data[output].real, len(names), slot, level / 2)
            self._keep(names, "".join("01"[value] for value in table), expression=simplified(table, names))
            self.note.setText("This holds for circuits without memory: with flip-flops the order of the rows matters.")

        self.note.setText("Working\u2026")
        self.request(deck, ["time", output], receive)

    def clear(self, text: str) -> None:
        self.note.setText(text)

    def simplify(self) -> None:
        """Find the expression of the table."""
        self.store(expression=simplified([_MARKS[mark] for mark in self.outputs], self.names))
        self.note.setText("")

    def fill_table(self) -> None:
        """Work out the table of the expression."""
        self._on_edited()
        try:
            term = parse_logic(self.expression.text())
        except LogicError as exc:
            self.note.setText(sentence(str(exc)))
            return
        names = "".join(sorted(term.inputs())) or "A"
        self._keep(names, "".join("01"[value] for value in table_of(term, names)))
        self.note.setText("")

    def build(self, uses_nand: bool) -> None:
        """Draw the gates below what is on the sheet."""
        self._on_edited()
        try:
            gates = gates_of(parse_logic(self.expression.text()), uses_nand)
        except LogicError as exc:
            self.note.setText(sentence(str(exc)))
            return
        document = self.bench.document
        with document.edit(document.project.root, "Draw gates") as sheet:
            names = draw_gates(sheet, gates)
        document.sheet_changed.emit(document.project.root)
        renamed = ", ".join(f"{old} is called {new}" for old, new in names.items() if old != new)
        self.note.setText(f"{len(gates)} gate{'s' if len(gates) > 1 else ''} drawn below the circuit. {renamed}".strip())

    def csv_blocks(self) -> list[Block]:
        table = np.array([[*bits, math.nan if mark == "X" else int(mark)] for bits, mark in zip(rows(len(self.names)), self.outputs)], float)
        return [Block((*self.names, "OUT"), len(table), lambda start, end: table[start:end])]
