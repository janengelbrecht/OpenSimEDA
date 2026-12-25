"""Graphics items that draw the parts of a schematic."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from functools import lru_cache
from typing import Any, Protocol, cast

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QIcon,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QGraphicsItem, QStyleOptionGraphicsItem, QWidget

from core.interactive import LED_COLORS, SEGMENTS, appearance
from core.models import (
    Component,
    Graphic,
    GraphicKind,
    NetLabel,
    Orientation,
    Point,
    PortDirection,
    SymbolDef,
    TextItem,
    TextKind,
    Wire,
)
from core.texts import places, texts
from ui.theme import Theme

LINE_WIDTH = 1.6
BUS_WIDTH = 4.8
_PIN_RADIUS = 2.6
_JUNCTION_RADIUS = 3.2
MIN_TEXT_DETAIL = 0.35
"""Zoom below which text is not drawn, as it would be unreadable."""


class Canvas(Protocol):
    """What the items need from their scene."""

    theme: Theme
    hidden_wires: set[str]

    def snapped_drag(self, origin: Point, position: QPointF) -> QPointF:
        """Return where an item may go while it is dragged."""

    def is_open_pin(self, component_id: str, pin_number: int) -> bool:
        """Return whether a pin is unconnected."""


@lru_cache(maxsize=None)
def make_font(points: float = 8.0, bold: bool = False, mono: bool = False) -> QFont:
    """Return a canvas font. Pixel sizes, so that it scales with the drawing."""
    font = QFont("Consolas" if mono else "Segoe UI")
    font.setPixelSize(max(1, round(points * 1.35)))
    font.setBold(bold)
    return font


# --------------------------------------------------------------------------- #
# Symbol geometry
# --------------------------------------------------------------------------- #


class SymbolShape:
    """Painter paths for a symbol in one orientation."""

    def __init__(self, symbol: SymbolDef, orientation: Orientation) -> None:
        self.outline = QPainterPath()
        self.solid = QPainterPath()
        self.boxes = QPainterPath()
        self.texts: list[tuple[QPointF, str]] = []
        for graphic in symbol.graphics:
            self._add(graphic, orientation)
        points = [orientation.apply(corner) for corner in symbol.bounds().corners()]
        self.bounds = QRectF(_qpoint(points[0]), _qpoint(points[1])).normalized()

    def _add(self, graphic: Graphic, orientation: Orientation) -> None:
        points = [_qpoint(orientation.apply(point)) for point in graphic.points]
        if graphic.kind is GraphicKind.TEXT:
            self.texts.append((points[0], graphic.text))
            return
        path = QPainterPath()
        if graphic.kind is GraphicKind.POLYLINE:
            path.moveTo(points[0])
            for point in points[1:]:
                path.lineTo(point)
        elif graphic.kind is GraphicKind.RECTANGLE:
            path.addRect(QRectF(points[0], points[1]).normalized())
        elif graphic.kind is GraphicKind.ELLIPSE:
            path.addEllipse(QRectF(points[0], points[1]).normalized())
        else:
            start, end = (points[3], points[2]) if orientation.mirrored else (points[2], points[3])
            _add_arc(path, QRectF(points[0], points[1]).normalized(), start, end)
        if graphic.filled:
            self.solid.addPath(path)
        elif graphic.kind in (GraphicKind.RECTANGLE, GraphicKind.ELLIPSE):
            self.boxes.addPath(path)
        else:
            self.outline.addPath(path)

    def paint(self, painter: QPainter, pen: QPen, theme: Theme, with_text: bool = True) -> None:
        """Draw the symbol at the origin."""
        painter.setPen(pen)
        if not self.boxes.isEmpty():
            painter.setBrush(theme.color("symbol_fill"))
            painter.drawPath(self.boxes)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self.outline)
        if not self.solid.isEmpty():
            painter.setBrush(pen.color())
            painter.drawPath(self.solid)
        if with_text and self.texts:
            painter.setFont(make_font(7))
            for position, text in self.texts:
                _draw_centred(painter, position, text)


def _qpoint(point: Point) -> QPointF:
    return QPointF(point.x, point.y)


def _add_arc(path: QPainterPath, box: QRectF, start: QPointF, end: QPointF) -> None:
    """Add an elliptic arc running counter-clockwise on screen."""

    def angle(point: QPointF) -> float:
        dx = (point.x() - box.center().x()) / (box.width() or 1)
        dy = (point.y() - box.center().y()) / (box.height() or 1)
        return math.degrees(math.atan2(-dy, dx))

    first = angle(start)
    span = (angle(end) - first) % 360 or 360
    path.arcMoveTo(box, first)
    path.arcTo(box, first, span)


def _draw_centred(painter: QPainter, position: QPointF, text: str) -> None:
    area = QRectF(position.x() - 200, position.y() - 20, 400, 40)
    painter.drawText(area, Qt.AlignmentFlag.AlignCenter, text)


_shapes: dict[tuple[int, Orientation], tuple[SymbolDef, SymbolShape]] = {}


def symbol_shape(symbol: SymbolDef, orientation: Orientation) -> SymbolShape:
    """Return the cached shape. Holding on to the symbol keeps its id unique."""
    key = (id(symbol), orientation)
    if key not in _shapes:
        if len(_shapes) > 4096:
            _shapes.clear()
        _shapes[key] = (symbol, SymbolShape(symbol, orientation))
    return _shapes[key][1]


def symbol_icon(symbol: SymbolDef, theme: Theme, size: int = 40) -> QIcon:
    """Render a symbol for lists."""
    shape = symbol_shape(symbol, Orientation())
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    scale = (size - 6) / max(shape.bounds.width(), shape.bounds.height(), 40)
    painter.translate(size / 2, size / 2)
    painter.scale(scale, scale)
    painter.translate(-shape.bounds.center())
    shape.paint(painter, QPen(theme.color("symbol"), LINE_WIDTH / scale), theme, with_text=False)
    painter.end()
    return QIcon(pixmap)


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=256)
def _pen(color: str, width: float) -> QPen:
    return QPen(QColor(color), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)


class SchematicItem(QGraphicsItem):
    """Base of the items that stand for something in the model.

    ``origin`` is the model position. The Qt position equals it, except while
    the item is dragged.
    """

    def __init__(self, item_id: str, origin: Point) -> None:
        super().__init__()
        self.item_id = item_id
        self.origin = origin
        self.setPos(_qpoint(origin))
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )

    @property
    def canvas(self) -> Canvas:
        return cast(Canvas, self.scene())

    def drag_offset(self) -> Point:
        """Return how far the item has been dragged."""
        return Point(round(self.pos().x()), round(self.pos().y())) - self.origin

    def itemChange(self, change: QGraphicsItem.GraphicsItemChange, value: Any) -> Any:
        if change is QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene() is not None:
            return self.canvas.snapped_drag(self.origin, value)
        return super().itemChange(change, value)

    def _pen(self, role: str, width: float = LINE_WIDTH) -> QPen:
        return _pen(getattr(self.canvas.theme, "selection" if self.isSelected() else role), width)


_SEGMENT_LINES = {
    "a": (-8, -46, 22, -46), "b": (25, -43, 25, -3), "c": (25, 3, 25, 43), "d": (-8, 46, 22, 46),
    "e": (-11, 3, -11, 43), "f": (-11, -43, -11, -3), "g": (-8, 0, 22, 0), "dp": (33, 46, 33, 46),
}  # fmt: skip


def _paint_led(painter: QPainter, component: Component, brightness: float) -> None:
    color = QColor(LED_COLORS.get(component.value.split()[0].upper() if component.value.split() else "", "#ff3b30"))
    if brightness <= 0.01:
        return
    glow = QRadialGradient(QPointF(0, 0), 14 + 14 * brightness)
    for place, strength in ((0.0, 1.0), (0.35, 0.75), (1.0, 0.0)):
        shade = QColor(color)
        shade.setAlphaF(strength * min(1.0, 0.15 + brightness))
        glow.setColorAt(place, shade)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(glow)
    painter.drawEllipse(QPointF(0, 0), 28, 28)


def _paint_segments(painter: QPainter, levels: Mapping[str, float]) -> None:
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#1a0c0c"))
    painter.drawRect(QRectF(-17, -58, 55, 116))
    for segment in SEGMENTS:
        level = levels.get(segment, 0.0)
        color = QColor.fromRgbF(0.22 + 0.78 * level, 0.09 + 0.14 * level, 0.09 + 0.1 * level)
        painter.setPen(QPen(color, 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QLineF(*_SEGMENT_LINES[segment]))


def _paint_blown_fuse(painter: QPainter, theme: Theme) -> None:
    painter.setPen(_pen(theme.error, LINE_WIDTH))
    painter.setBrush(theme.color("canvas"))
    painter.drawRect(QRectF(-6, -16, 12, 32))
    painter.drawPolyline([QPointF(0, -16), QPointF(0, -7), QPointF(3, -4)])
    painter.drawPolyline([QPointF(0, 16), QPointF(0, 7), QPointF(-3, 4)])
    for angle in range(0, 360, 60):
        x, y = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        painter.drawLine(QPointF(12 * x, 20 * y), QPointF(16 * x, 25 * y))


class ComponentItem(SchematicItem):
    """A placed component with its reference and value."""

    def __init__(self, component: Component) -> None:
        super().__init__(component.id, component.position)
        self.component = component
        self.setZValue(1)
        self.levels: dict[str, float] = {}
        self.drawn_shape = symbol_shape(appearance(component), component.orientation)
        # Not the present shape, or the texts would move when a switch is operated.
        self._body = symbol_shape(component.symbol, component.orientation).bounds
        self._pins = [
            (pin.number, _qpoint(component.orientation.apply(pin.position))) for pin in component.symbol.ordered_pins
        ]
        self._layout_texts()

    def _layout_texts(self) -> None:
        """Measure the texts and find their places."""
        component, body = self.component, self._body
        metrics = QFontMetricsF(make_font())
        found = texts(component)
        sizes = [(metrics.horizontalAdvance(text) + 4, metrics.height()) for _, text in found]
        self.texts: list[tuple[QRectF, str, str]] = []
        self.text_names: list[str] = [name for name, _ in found]
        """What each text is: ``reference``, ``value``, or the name of a parameter."""
        for (name, text), at, size in zip(found, places(component, sizes), sizes):
            self.texts.append((QRectF(*at, *size), "reference" if name == "reference" else "value", text))
        margin = 20 if component.symbol.behavior in ("led", "fuse") else 5
        self._bounds = body.adjusted(-margin, -margin, margin, margin)
        for area, _, _ in self.texts:
            self._bounds = self._bounds.united(area)

    def text_at(self, position: QPointF) -> str:
        """Return the name of the text at a place on the sheet, or an empty string."""
        local = position - self.pos()
        return next((name for (area, _, _), name in zip(self.texts, self.text_names) if area.contains(local)), "")

    def set_levels(self, levels: dict[str, float]) -> None:
        """Show what the simulation says, such as how brightly a LED shines."""
        if levels != self.levels:
            self.levels = levels
            self.update()

    def _paint_levels(self, painter: QPainter, theme: Theme) -> None:
        painter.save()
        painter.rotate(self.component.orientation.rotation.degrees)
        if self.component.orientation.mirrored:
            painter.scale(-1, 1)
        behavior = self.component.symbol.behavior
        if behavior == "led":
            _paint_led(painter, self.component, self.levels.get("light", 0.0))
        elif behavior == "seven_segment":
            _paint_segments(painter, self.levels)
        elif behavior == "fuse" and self.levels.get("blown"):
            _paint_blown_fuse(painter, theme)
        painter.restore()

    def boundingRect(self) -> QRectF:
        return self._bounds

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addRect(self._body.adjusted(-2, -2, 2, 2))
        return path

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        theme = self.canvas.theme
        detailed = option.levelOfDetailFromTransform(painter.worldTransform()) >= MIN_TEXT_DETAIL
        if not self.component.enabled:
            painter.setOpacity(0.35)
        pen = self._pen("symbol")
        self.drawn_shape.paint(painter, pen, theme, detailed)
        if self.component.symbol.behavior:
            self._paint_levels(painter, theme)
        if not detailed:
            return
        for number, position in self._pins:
            if self.canvas.is_open_pin(self.item_id, number):
                painter.setPen(_pen(theme.open_pin, 1.2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(position, _PIN_RADIUS, _PIN_RADIUS)
        painter.setFont(make_font())
        for area, role, text in self.texts:
            painter.setPen(theme.color(role))
            painter.drawText(area, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class WireItem(SchematicItem):
    """One wire segment.

    It draws itself only while selected. The rest are drawn together by the
    :class:`WireLayer`, which is many times faster.
    """

    def __init__(self, wire: Wire) -> None:
        super().__init__(wire.id, Point(0, 0))
        self.wire = wire
        self._start, self._end = _qpoint(wire.start), _qpoint(wire.end)
        path = QPainterPath(self._start)
        path.lineTo(self._end)
        stroker = QPainterPathStroker()
        stroker.setWidth(9)
        self._hit = stroker.createStroke(path)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemHasNoContents)

    @property
    def line(self) -> QLineF:
        """The wire as a line on the sheet."""
        return QLineF(self._start, self._end)

    @property
    def is_bus(self) -> bool:
        """Whether it is a bus, which is drawn thick."""
        return self.wire.is_bus

    def itemChange(self, change: QGraphicsItem.GraphicsItemChange, value: Any) -> Any:
        if change is QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemHasNoContents, not self.isSelected())
        return super().itemChange(change, value)

    def boundingRect(self) -> QRectF:
        return self._hit.boundingRect()

    def shape(self) -> QPainterPath:
        return self._hit

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        if self.item_id in self.canvas.hidden_wires:
            return
        painter.setPen(self._pen("wire", BUS_WIDTH + 1 if self.is_bus else 2.6))
        painter.drawLine(self._start, self._end)


class WireLayer(QGraphicsItem):
    """Draws all wires that are not selected."""

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._wires: list[WireItem] = []
        self._lines: list[QLineF] | None = None
        self._buses: list[QLineF] = []
        self._bounds = QRectF()

    def set_wires(self, wires: list[WireItem]) -> None:
        self.prepareGeometryChange()
        self._wires = wires
        self._bounds = QRectF()
        for wire in wires:
            self._bounds = self._bounds.united(wire.boundingRect())
        self.selection_changed()

    def selection_changed(self) -> None:
        """Have the lines collected again for the next drawing."""
        self._lines = None

    def boundingRect(self) -> QRectF:
        return self._bounds

    def shape(self) -> QPainterPath:
        return QPainterPath()  # the wire items take the clicks

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        if self._lines is None:
            hidden = cast(Canvas, self.scene()).hidden_wires
            shown = [wire for wire in self._wires if not wire.isSelected() and wire.item_id not in hidden]
            self._lines = [wire.line for wire in shown if not wire.is_bus]
            self._buses = [wire.line for wire in shown if wire.is_bus]
        color = cast(Canvas, self.scene()).theme.wire
        painter.setPen(_pen(color, LINE_WIDTH))
        painter.drawLines(self._lines)
        if self._buses:
            painter.setPen(_pen(color, BUS_WIDTH))
            painter.drawLines(self._buses)


class LabelItem(SchematicItem):
    """A net name; ports are drawn as flags, and names that hold on all sheets as boxes."""

    def __init__(self, label: NetLabel) -> None:
        super().__init__(label.id, label.position)
        self.label = label
        is_global = label.name[:3].casefold() == "$g_"
        self.caption = label.name[3:] if is_global else label.name
        self.setZValue(2)
        metrics = QFontMetricsF(make_font(bold=True))
        width, height = metrics.horizontalAdvance(self.caption) + 6, metrics.height()
        self.flag = QPainterPath()
        if label.port is None and is_global:
            self.text_area = QRectF(8, -height / 2, width, height)
            self.flag.moveTo(0, 0)
            self.flag.lineTo(5, 0)
            self.flag.addRect(QRectF(5, -height / 2 - 1, width + 2, height + 2))
        elif label.port is None:
            self.text_area = QRectF(1, -height - 1, width, height)
        else:
            half, tip = height / 2 + 1, height / 2
            self.text_area = QRectF(tip + 2, -height / 2, width, height)
            right = tip + width + 2
            into = label.port is not PortDirection.OUTPUT
            self.flag.moveTo(0, 0)
            for x, y in ((tip, -half), (right, -half), (right + (0 if into else tip), 0), (right, half), (tip, half)):
                self.flag.lineTo(x, y)
            self.flag.closeSubpath()
        self._bounds = self.text_area.united(self.flag.boundingRect()).united(QRectF(-3, -3, 6, 6)).adjusted(-1, -1, 1, 1)

    def boundingRect(self) -> QRectF:
        return self._bounds

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        painter.setPen(self._pen("label", 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if self.label.port is None:
            painter.drawLine(QPointF(-2.5, 0), QPointF(2.5, 0))
            painter.drawLine(QPointF(0, -2.5), QPointF(0, 2.5))
        painter.drawPath(self.flag)
        if option.levelOfDetailFromTransform(painter.worldTransform()) >= MIN_TEXT_DETAIL:
            painter.setFont(make_font(bold=True))
            painter.drawText(self.text_area, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.caption)


class NoteItem(SchematicItem):
    """A SPICE directive or a comment."""

    def __init__(self, text: TextItem) -> None:
        super().__init__(text.id, text.position)
        self.text = text
        self._font = make_font(mono=text.kind is TextKind.DIRECTIVE)
        area = QFontMetricsF(self._font).boundingRect(QRectF(0, 0, 4000, 4000), 0, text.text or " ")
        self._bounds = area.adjusted(-2, -2, 6, 2)

    def boundingRect(self) -> QRectF:
        return self._bounds

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        if option.levelOfDetailFromTransform(painter.worldTransform()) < MIN_TEXT_DETAIL:
            return
        painter.setPen(self._pen("directive" if self.text.kind is TextKind.DIRECTIVE else "comment"))
        painter.setFont(self._font)
        painter.drawText(self._bounds.adjusted(2, 2, 0, 0), 0, self.text.text)


class JunctionLayer(QGraphicsItem):
    """All junction dots of the sheet."""

    def __init__(self) -> None:
        super().__init__()
        self.setZValue(3)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._points: list[QPointF] = []
        self._bounds = QRectF()

    @property
    def points(self) -> list[QPointF]:
        return self._points

    def set_points(self, points: Iterable[Point]) -> None:
        self.prepareGeometryChange()
        self._points = [_qpoint(point) for point in points]
        self._bounds = QRectF()
        for point in self._points:
            self._bounds = self._bounds.united(QRectF(point.x() - 5, point.y() - 5, 10, 10))

    def boundingRect(self) -> QRectF:
        return self._bounds

    def shape(self) -> QPainterPath:
        return QPainterPath()  # never in the way of a click

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        color = cast(Canvas, self.scene()).theme.color("wire")
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        for point in self._points:
            painter.drawEllipse(point, _JUNCTION_RADIUS, _JUNCTION_RADIUS)
