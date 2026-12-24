"""Controls for the front panels of the instruments."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pyqtgraph as pg
from numpy.typing import NDArray
from PySide6.QtCore import QMimeData, QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QKeyEvent, QMouseEvent, QPainter, QPaintEvent, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QLineEdit, QSizePolicy, QWidget

from core.models import parse_spice_value
from core.probing import format_quantity
from ui.items import make_font
from ui.theme import Theme
from ui.view import PROBE_FORMAT

_MAX_SMOOTH = 1500


def decade_steps(low: float, high: float, per_decade: Sequence[float] = (1, 2, 5)) -> list[float]:
    """Return round values such as 1, 2, 5, 10 between two limits."""
    exponents = range(math.floor(math.log10(low)), math.ceil(math.log10(high)) + 1)
    values = [float(f"{digit * 10.0**exponent:.6g}") for exponent in exponents for digit in per_decade]
    return [value for value in values if low * 0.999 <= value <= high * 1.001]


FINE = (1, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2, 2.2, 2.4, 2.7, 3, 3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1)


class Knob(QWidget):
    """A rotary knob with fixed positions.

    Turn it with the wheel, by dragging up and down, or with the arrow keys.
    Double-click returns it to where it was at first.

    Signals:
        changed: The new value, when the user has turned the knob.
    """

    changed = Signal(float)

    def __init__(self, title: str, values: Sequence[float], unit: str, value: float, size: int = 46) -> None:
        super().__init__()
        self.title, self.unit = title, unit
        self._values = list(values)
        self._index = self._nearest(value)
        self._initial = self._index
        self._shown = value
        self._grip: tuple[float, int] | None = None
        self._size = size
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setToolTip(f"{title}: turn with the wheel, by dragging up or down, or with the arrow keys")

    def sizeHint(self) -> QSize:
        return QSize(max(self._size + 22, 68), self._size + 36)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def _nearest(self, value: float) -> int:
        return min(range(len(self._values)), key=lambda index: abs(self._values[index] - value))

    @property
    def value(self) -> float:
        """The present value; it may lie between two positions if set from outside."""
        return self._shown

    def set_value(self, value: float) -> None:
        """Set the knob without a signal."""
        if value != self._shown:
            self._shown, self._index = value, self._nearest(value)
            self.update()

    def turn(self, steps: int) -> None:
        """Turn the knob as the user would."""
        self._go_to(self._index + steps)

    def _go_to(self, index: int) -> None:
        index = min(max(index, 0), len(self._values) - 1)
        if self._values[index] != self._shown:
            self._index, self._shown = index, self._values[index]
            self.update()
            self.changed.emit(self._shown)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta:
            self.turn((1 if delta > 0 else -1) * max(1, abs(delta) // 120))
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._grip = event.globalPosition().y(), self._index
        self.setFocus()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._grip is not None:
            pixels = max(2.0, min(8.0, 300 / len(self._values)))
            self._go_to(self._grip[1] + round((self._grip[0] - event.globalPosition().y()) / pixels))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._grip = None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self._go_to(self._initial)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        steps = {Qt.Key.Key_Up: 1, Qt.Key.Key_Right: 1, Qt.Key.Key_Down: -1, Qt.Key.Key_Left: -1,
                 Qt.Key.Key_PageUp: 10, Qt.Key.Key_PageDown: -10}.get(Qt.Key(event.key()), 0)  # fmt: skip
        if steps:
            self.turn(steps)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.palette()
        text, muted = colors.text().color(), colors.placeholderText().color()
        accent = colors.highlight().color()
        painter.setFont(make_font(7.5))
        painter.setPen(muted)
        painter.drawText(QRectF(0, 0, self.width(), 14), Qt.AlignmentFlag.AlignCenter, self.title)
        middle, radius = QPointF(self.width() / 2, 16 + self._size / 2), self._size / 2 - 5
        painter.setPen(QPen(muted, 1))
        for tick in range(11):
            angle = math.radians(225 - 27 * tick)
            direction = QPointF(math.cos(angle), -math.sin(angle))
            painter.drawLine(middle + direction * (radius + 2), middle + direction * (radius + 5))
        painter.setPen(QPen(accent if self.hasFocus() else colors.mid().color(), 1.5))
        painter.setBrush(colors.button().color().lighter(112))
        painter.drawEllipse(middle, radius, radius)
        painter.setBrush(colors.button())
        painter.drawEllipse(middle, radius * 0.72, radius * 0.72)
        turned = self._index / max(1, len(self._values) - 1)
        angle = math.radians(225 - 270 * turned)
        direction = QPointF(math.cos(angle), -math.sin(angle))
        painter.setPen(QPen(text, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(middle + direction * (radius * 0.35), middle + direction * (radius * 0.9))
        painter.setFont(make_font(8, bold=True))
        value = format_quantity(self._shown, self.unit) if self.unit != "div" else f"{self._shown:+.1f} div"
        painter.drawText(QRectF(0, self.height() - 18, self.width(), 16), Qt.AlignmentFlag.AlignCenter, value)


class QuantityField(QLineEdit):
    """A field for a number with a SPICE suffix, such as ``4.7k``.

    Signals:
        changed: The new value, when the user has entered a valid one.
    """

    changed = Signal(float)

    def __init__(self, value: float, unit: str = "", low: float = -math.inf, high: float = math.inf) -> None:
        super().__init__()
        self._value, self._unit, self._low, self._high = value, unit, low, high
        self.setMaximumWidth(96)
        self._show()
        self.editingFinished.connect(self._commit)

    @property
    def value(self) -> float:
        """The present value."""
        return self._value

    def set_value(self, value: float) -> None:
        """Set the value without a signal, unless the user is typing."""
        self._value = value
        if not self.isModified():
            self._show()

    def _show(self) -> None:
        self.setText(format_quantity(self._value, self._unit))
        self.setModified(False)

    def _commit(self) -> None:
        if not self.isModified():
            return
        text = self.text().replace("\u00b5", "u").replace("\u03bc", "u").replace(" ", "")
        text = text.removesuffix(self._unit) if self._unit and self._unit not in ("M", "m") else text
        text = text[:-1] + "Meg" if text.endswith("M") else text  # as shown, and not SPICE's "milli"
        try:
            value = min(max(parse_spice_value(text), self._low), self._high)
        except ValueError:
            value = self._value
        is_new = value != self._value
        self._value = value
        self._show()
        if is_new:
            self.changed.emit(value)


class Choice(QComboBox):
    """A drop-down list of fixed texts.

    Signals:
        chosen: The text that the user picked.
    """

    chosen = Signal(str)

    def __init__(self, choices: Sequence[str], value: str) -> None:
        super().__init__()
        self.addItems(list(choices))
        self.set_value(value)
        self.activated.connect(lambda _index: self.chosen.emit(self.currentText()))

    def set_value(self, value: str) -> None:
        """Select a text without a signal; unknown ones are ignored."""
        if (index := self.findText(value)) >= 0:
            self.setCurrentIndex(index)

    def choose(self, value: str) -> None:
        """Select a text as the user would."""
        self.set_value(value)
        self.chosen.emit(self.currentText())


class ProbeHandle(QLabel):
    """The input of a channel; drag it to a wire to measure there.

    Signals:
        detached: The handle was double-clicked, to return to the drawn wire.
    """

    detached = Signal()

    def __init__(self, text: str, color: str, component_id: str, pin_number: int) -> None:
        super().__init__(text)
        self._payload = json.dumps({"component": component_id, "pin": pin_number}).encode()
        self._color = color
        self._start: QPoint | None = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Drag this to a wire or pin on the sheet to measure there.\nDouble-click to use the drawn wire again.")
        self.set_color(color)

    def set_color(self, color: str) -> None:
        """Change the colour of the frame."""
        self._color = color
        self.setStyleSheet(f"border: 2px solid {color}; border-radius: 6px; padding: 2px 6px; font-weight: 600;")

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._start = event.position().toPoint()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._start is None:
            return
        if (event.position().toPoint() - self._start).manhattanLength() < QApplication.startDragDistance():
            return
        self._start = None
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(PROBE_FORMAT, self._payload)
        drag.setMimeData(mime)
        picture = QPixmap(26, 26)
        picture.fill(Qt.GlobalColor.transparent)
        painter = QPainter(picture)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(self._color), 3))
        painter.drawLine(1, 25, 16, 10)
        painter.setBrush(QColor(self._color))
        painter.drawEllipse(QPointF(19, 7), 5, 5)
        painter.end()
        drag.setPixmap(picture)
        drag.setHotSpot(QPoint(1, 25))
        drag.exec(Qt.DropAction.CopyAction)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._start = None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self.detached.emit()


class TextLine(QWidget):
    """A line of text that changes all the time.

    A QLabel lets the whole window be laid out again for every new text. This
    only does so when it needs more room than ever before.
    """

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self._text = ""
        self._width = 0
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def text(self) -> str:
        """Return the text."""
        return self._text

    def setText(self, text: str) -> None:
        """Change the text."""
        if text == self._text:
            return
        self._text = text
        width = self.fontMetrics().horizontalAdvance(text) + 4
        if width > self._width:
            self._width = width + 12
            self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(self._width, self.fontMetrics().height() + 4)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.sizeHint().height())

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setPen(self.palette().text().color())
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._text)


class Readout(QLabel):
    """A display with large digits."""

    def __init__(self, text: str = "", points: float = 22) -> None:
        super().__init__(text)
        self._points = points
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self.setStyleSheet(
            f"background: {theme.canvas}; color: {theme.wire}; border: 1px solid {theme.border}; border-radius: 6px;"
            f"padding: 6px 12px; font-family: Consolas; font-size: {self._points}pt; font-weight: 600;"
        )


# --------------------------------------------------------------------------- #
# Screens
# --------------------------------------------------------------------------- #


def make_plot(theme: Theme) -> pg.PlotWidget:
    """Return a plot for live curves.

    It is drawn without OpenGL on purpose. The curves are short, and putting
    an OpenGL surface into a window of its own takes longer than drawing them:
    with seven open instruments that gives 25 instead of 46 frames a second.
    """
    plot = pg.PlotWidget(background=theme.canvas)
    plot.setFrameShape(pg.PlotWidget.Shape.NoFrame)
    plot.setMenuEnabled(False)
    plot.hideButtons()
    plot.setMouseEnabled(False, False)
    return plot


def make_curve(plot: pg.PlotWidget | pg.PlotItem) -> pg.PlotDataItem:
    """Add a curve that stays fast however many points it has."""
    curve = pg.PlotDataItem()
    curve.setDownsampling(auto=True, method="peak")
    curve.setClipToView(True)
    curve.curve.setSegmentedLineMode("on")  # twice as fast for smooth lines
    plot.addItem(curve)
    return curve


def draw_curve(curve: pg.PlotDataItem, x: NDArray[Any], y: NDArray[Any], color: str, width: float = 1.6) -> None:
    """Show data; dense curves get thin lines, which are much faster."""
    is_plain = len(x) > _MAX_SMOOTH
    if len(x) == 0:
        x = y = np.empty(0)
    curve.setData(x, y, pen=pg.mkPen(color, width=1 if is_plain else width), antialias=not is_plain, skipFiniteCheck=True)


def style_axes(item: pg.PlotItem, theme: Theme) -> None:
    """Colour the axes and the grid."""
    for name in ("left", "bottom", "right", "top"):
        axis = item.getAxis(name)
        axis.setPen(pg.mkPen(theme.border))
        axis.setTextPen(pg.mkPen(theme.muted))
        axis.setStyle(tickFont=make_font(8))


def show_frequencies(plot: pg.PlotWidget, first: float, last: float) -> None:
    """Set a logarithmic frequency axis. Over several decades only those get a number, as others would overlap."""
    low, high = math.log10(first), math.log10(last)
    plot.setXRange(low, high, padding=0)
    plot.getAxis("bottom").setStyle(maxTextLevel=0 if high - low > 1.5 else 2)


def quantity(value: float, unit: str) -> str:
    """Format a measurement; a dash stands for "unknown"."""
    if math.isnan(value):
        return "\u2013"
    if math.isinf(value):
        return "\u2212\u221e" if value < 0 else "\u221e"
    return format_quantity(value, unit)
