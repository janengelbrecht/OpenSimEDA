"""The function generator and the word generator."""

from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPaintEvent, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.interactive import SHAPES, WORD_FORMATS, format_words, parse_words, word_bits
from core.models import parse_spice_value
from core.probing import format_quantity
from ui.instruments.base import Bench, InstrumentPanel
from ui.instruments.widgets import FINE, Choice, Knob, QuantityField, Readout, decade_steps
from ui.items import make_font
from ui.theme import Theme

_VOLTAGES = [0.0, *decade_steps(1e-3, 1e3, FINE)]
_OFFSETS = [round(-10 + 0.1 * index, 1) for index in range(201)]


def _shape_points(shape: str, duty: float) -> list[tuple[float, float]]:
    """Return one period and a half, in a box from 0 to 1.5 and -1 to 1."""
    x = np.linspace(0, 1.5, 181)
    phase = x % 1
    if shape == "sine":
        y = np.sin(2 * np.pi * x)
    elif shape == "square":
        y = np.where(phase < duty, 1.0, -1.0)
    elif shape == "triangle":
        y = np.where(phase < duty, -1 + 2 * phase / duty, 1 - 2 * (phase - duty) / (1 - duty))
    else:
        y = 2 * phase - 1
    return list(zip(x.tolist(), y.tolist()))


class _Preview(QWidget):
    """Draws the shape that is set."""

    def __init__(self, theme: Theme) -> None:
        super().__init__()
        self.theme = theme
        self.shape_name, self.duty = "sine", 0.5
        self.setMinimumSize(240, 90)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter.setPen(self.theme.color("border"))
        painter.setBrush(self.theme.color("canvas"))
        painter.drawRoundedRect(area, 6, 6)
        inside = area.adjusted(14, 14, -14, -14)
        painter.setPen(QPen(self.theme.color("grid"), 1))
        painter.drawLine(QPointF(inside.left(), inside.center().y()), QPointF(inside.right(), inside.center().y()))
        painter.setPen(QPen(self.theme.color("wire"), 2))
        painter.drawPolyline(QPolygonF([
            QPointF(inside.left() + x / 1.5 * inside.width(), inside.center().y() - y * inside.height() / 2)
            for x, y in _shape_points(self.shape_name, self.duty)
        ]))  # fmt: skip


class FunctionGenerator(InstrumentPanel):
    """Sets the waveform of a source. All controls work while simulating."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.display = Readout(points=20)
        self.preview = _Preview(bench.theme)
        self.shapes: dict[str, QToolButton] = {}
        group = QButtonGroup(self)
        shape_row = QHBoxLayout()
        for shape in SHAPES:
            button = QToolButton()
            button.setText(shape.title())
            button.setCheckable(True)
            button.setIconSize(QSize(36, 20))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.clicked.connect(lambda _on, shape=shape: self.adjust(shape=shape))
            group.addButton(button)
            shape_row.addWidget(button)
            self.shapes[shape] = button
        self.knobs = {
            "frequency": Knob("Frequency", decade_steps(0.01, 1e8, FINE), "Hz", 1e3, 58),
            "amplitude": Knob("Amplitude", _VOLTAGES, "V", 1.0, 58),
            "offset": Knob("Offset", _OFFSETS, "V", 0.0, 58),
            "duty": Knob("Duty cycle", [float(value) for value in range(1, 100)], "%", 50.0, 58),
        }
        self.fields = {
            "frequency": QuantityField(1e3, "Hz", 1e-3, 1e10),
            "amplitude": QuantityField(1.0, "V", 0.0),
            "offset": QuantityField(0.0, "V"),
            "duty": QuantityField(50.0, "%", 1.0, 99.0),
        }
        self.knobs["amplitude"].setToolTip("Peak value: the signal swings this far above and below the offset")
        grid = QGridLayout()
        for column, name in enumerate(self.knobs):
            knob, field = self.knobs[name], self.fields[name]
            for changed in (knob.changed, field.changed):
                changed.connect(lambda value, name=name: self.adjust(**{name: f"{value:.9g}"}))
            grid.addWidget(knob, 0, column, Qt.AlignmentFlag.AlignHCenter)
            grid.addWidget(field, 1, column, Qt.AlignmentFlag.AlignHCenter)
        layout = QVBoxLayout(self)
        layout.addWidget(self.display)
        layout.addWidget(self.preview)
        layout.addLayout(shape_row)
        layout.addLayout(grid)
        layout.addStretch()
        self.set_theme(bench.theme)
        self.reload()

    def reload(self) -> None:
        params = {**self.part.symbol.default_params, **self.part.params}
        values = {}
        for name in self.knobs:
            try:
                values[name] = parse_spice_value(params[name])
            except ValueError:
                values[name] = parse_spice_value(self.part.symbol.default_params[name])
            self.knobs[name].set_value(values[name])
            self.fields[name].set_value(values[name])
        shape = params["shape"].casefold()
        if shape in self.shapes:
            self.shapes[shape].setChecked(True)
            self.preview.shape_name = shape
        has_duty = shape in ("square", "triangle")
        self.knobs["duty"].setEnabled(has_duty)
        self.fields["duty"].setEnabled(has_duty)
        self.preview.duty = min(max(values["duty"] / 100, 0.01), 0.99)
        self.preview.update()
        offset = f" {format_quantity(values['offset'], 'V')}" if values["offset"] else ""
        self.display.setText(f"{format_quantity(values['frequency'], 'Hz')}   {format_quantity(values['amplitude'], 'V')}{offset}")

    def set_theme(self, theme: Theme) -> None:
        self.display.set_theme(theme)
        self.preview.theme = theme
        for shape, button in self.shapes.items():
            pixmap = QPixmap(72, 40)
            pixmap.setDevicePixelRatio(2)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(theme.color("text"), 1.6))
            painter.drawPolyline(QPolygonF([QPointF(2 + 32 * x / 1.5, 10 - 7 * y) for x, y in _shape_points(shape, 0.5)]))
            painter.end()
            button.setIcon(QIcon(pixmap))
        self.preview.update()


def _patterns(bits: int) -> dict[str, list[int]]:
    """Return the patterns that have a button."""
    full = (1 << bits) - 1
    return {
        "Count up": list(range(16)),
        "Count to FF": list(range(256)),
        "Walking 1": [1 << bit for bit in range(bits)],
        "Walking 0": [full ^ 1 << bit for bit in range(bits)],
        "Alternate": [full // 3, full // 3 * 2],
    }


class WordGenerator(InstrumentPanel):
    """Sets the digital pattern of the word generator."""

    def __init__(self, bench: Bench, component_id: str) -> None:
        super().__init__(bench, component_id)
        self.width_in_bits = word_bits({**self.part.symbol.default_params, **self.part.params})
        self.form = Choice(WORD_FORMATS, WORD_FORMATS[0])
        self.form.setToolTip("How the words are written: numbers separated by spaces, or a text of which each character is a word")
        self.form.chosen.connect(lambda value: self.store(form=value))
        self.words = QPlainTextEdit()
        self.words.setFont(make_font(11, mono=True))
        self.words.setMinimumSize(300, 110)
        self.words.setToolTip("The words are repeated for ever. In ASCII, \\n, \\r, \\t and \\0 stand for the special characters.")
        self.rate = QuantityField(1e3, "Hz", 1e-3, 1e9)
        self.rate.setToolTip("Words per second")
        self.level = QuantityField(5.0, "V")
        self.level.setToolTip("Voltage of a logical one")
        self.rate.changed.connect(lambda value: self._set(rate=f"{value:.9g}"))
        self.level.changed.connect(lambda value: self._set(level=f"{value:.9g}"))
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.bits = QLabel()
        self.bits.setFont(make_font(9, mono=True))
        apply_button = QPushButton("Apply")
        apply_button.clicked.connect(self.apply)
        self.restart_button = QPushButton("Restart simulation")
        self.restart_button.setToolTip("Unlike other instruments, a new pattern takes effect at the next start")
        self.restart_button.clicked.connect(lambda _on: bench.restart())
        patterns = QHBoxLayout()
        self.pattern_buttons: dict[str, QPushButton] = {}
        for name, values in _patterns(self.width_in_bits).items():
            button = QPushButton(name)
            button.clicked.connect(lambda _on, values=values: self._set(words=format_words(values, self.width_in_bits)))
            patterns.addWidget(button)
            self.pattern_buttons[name] = button
        settings = QHBoxLayout()
        for title, field in (("Rate", self.rate), ("High level", self.level)):
            settings.addWidget(QLabel(title))
            settings.addWidget(field)
        settings.addStretch()
        settings.addWidget(apply_button)
        settings.addWidget(self.restart_button)
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("Pattern"))
        heading.addWidget(self.form)
        heading.addStretch()
        layout.addLayout(heading)
        layout.addWidget(self.words, 1)
        layout.addLayout(patterns)
        layout.addLayout(settings)
        layout.addWidget(self.bits)
        layout.addWidget(self.note)
        self.reload()

    def _set(self, **params: str) -> None:
        self.adjust(**params)
        self.note.setText("The new pattern takes effect when the simulation is started again."
                          if self.simulation.is_active else "")  # fmt: skip

    def apply(self) -> None:
        """Use the words as typed."""
        try:
            words = parse_words(self.words.toPlainText(), self.width_in_bits, self.form.currentText())
        except ValueError as exc:
            self.note.setText(f"{str(exc)[:1].upper()}{str(exc)[1:]}.")
            return
        self._set(words=format_words(words, self.width_in_bits))

    def reload(self) -> None:
        params = {**self.part.symbol.default_params, **self.part.params}
        self.form.set_value(self.text("form", WORD_FORMATS[0]))
        for field, name in ((self.rate, "rate"), (self.level, "level")):
            try:
                field.set_value(parse_spice_value(params[name]))
            except ValueError:
                field.set_value(math.nan)
        try:
            words = parse_words(params["words"], self.width_in_bits)
        except ValueError as exc:
            self.words.setPlainText(params["words"])
            self.bits.setText(str(exc))
            return
        text = format_words(words, self.width_in_bits, self.form.currentText())
        if self.words.toPlainText() != text:
            self.words.setPlainText(text)
        shown = words[:32]
        more = " \u2026" if len(words) > len(shown) else ""
        self.bits.setText("\n".join(
            f"{f'D{bit}':<4}" + "".join("\u2587" if word >> bit & 1 else "\u2581" for word in shown) + more
            for bit in reversed(range(self.width_in_bits))
        ))  # fmt: skip
