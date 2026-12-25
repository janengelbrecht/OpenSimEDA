"""The schematic canvas: a zoomable view with OpenGL rendering and probing."""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QLineF, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QOpenGLContext,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
    QSurfaceFormat,
    QWheelEvent,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QGraphicsView, QStyleOptionGraphicsItem, QWidget

from core.completion import Names, TextRole
from core.models import Diagnostic, Net, Point, Severity, SymbolDef, SymbolKind, TextKind
from core.symbols import BUILTIN_SYMBOLS
from ui.items import ComponentItem, LabelItem, make_font
from ui.scene import SchematicScene
from ui.sheet_gl import SheetRenderer, is_plain
from ui.spice_edit import SheetEditor

logger = logging.getLogger(__name__)

SYMBOL_FORMAT = "application/x-opensimeda-symbol"
PROBE_FORMAT = "application/x-opensimeda-probe"
MIN_ZOOM, MAX_ZOOM = 0.05, 20.0
_PROBE_INTERVAL_MS = 33
_SMALLEST_BOX = 5  # pixels; less is a click
_LARGE_SCREEN = 5_000_000  # pixels
_DOT_DISTANCE = 12  # pixels, at least
_MANY_ITEMS = 150  # from here on, the graphics card draws them all at once
_CLOSE_UP = 3.0  # zoom beyond which few items are in view, and texts are sharpest when drawn one by one

ProbeFunction = Callable[[SchematicScene, QPointF], str]
"""Returns the text to show for a place on the sheet, or an empty string."""

AnnotationFunction = Callable[[SchematicScene], list[tuple[QPointF, str]]]
"""Returns values to write on the sheet, and where."""

SymbolFunction = Callable[[str], SymbolDef | None]
"""Returns the symbol for what is dragged from the library."""

_opengl_available: bool | None = None


def opengl_available() -> bool:
    """Return whether OpenGL works here; ``OPENSIMEDA_OPENGL=0`` turns it off."""
    global _opengl_available
    if _opengl_available is None:
        if os.environ.get("OPENSIMEDA_OPENGL") == "0":
            _opengl_available = False
        else:
            _opengl_available = QOpenGLContext().create()
            if not _opengl_available:
                logger.info("OpenGL is not available; the canvas is drawn in software")
    return _opengl_available


def _samples() -> int:
    """Return how finely edges are smoothed. Less on very large screens: their pixels are small, and the memory is
    that of the computer itself where the graphics card is part of the processor."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return 4
    pixels = screen.size().width() * screen.size().height() * screen.devicePixelRatio() ** 2
    return 4 if pixels < _LARGE_SCREEN else 2


def _around(point: Point) -> QRectF:
    return QRectF(point.x - 7, point.y - 7, 14, 14)


class SchematicView(QGraphicsView):
    """Shows a :class:`SchematicScene`.

    Signals:
        cursor_moved: The snapped scene position under the mouse.
        zoom_changed: The zoom factor.
        menu_requested: A context menu is wanted at a global position.
        files_dropped: Files from outside were dropped on the sheet; their paths and the place.
        probe_dropped: The input of an instrument was dropped on the sheet.
    """

    cursor_moved = Signal(int, int)
    zoom_changed = Signal(float)
    menu_requested = Signal(QPoint)
    probe_dropped = Signal(bytes, QPointF)
    files_dropped = Signal(list, QPointF)

    def __init__(self, scene: SchematicScene, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setScene(scene)
        self.schematic = scene
        self.probe: ProbeFunction | None = None
        self.probe_text = ""
        self.find_symbol: SymbolFunction = BUILTIN_SYMBOLS.get
        self.annotate: AnnotationFunction | None = None
        self.annotations: list[tuple[QPointF, str]] = []
        self._marks: list[tuple[Diagnostic, list[QRectF], list[QLineF]]] = []
        self._mouse: QPoint | None = None
        self.editor: SheetEditor | None = None
        self.highlighted = ""  # the net that stays marked
        self._hovered: Net | None = None
        self._is_over_pin = False
        self._pan_from: QPoint | None = None
        self.is_zooming_area = False
        self._area_from: QPoint | None = None  # a corner of the area to zoom to
        self.is_accelerated = opengl_available()
        if self.is_accelerated:
            surface = QOpenGLWidget()
            surface_format = QSurfaceFormat()
            surface_format.setSamples(_samples())
            surface.setFormat(surface_format)
            self.setViewport(surface)
        self._renderer = SheetRenderer()
        self._revision = -1  # of the scene, as the renderer has it
        self._grid: tuple[tuple[float, int, int], QPolygonF] | None = None
        scene.selectionChanged.connect(self._renderer.selection_changed)
        # OpenGL redraws everything anyway, and the probe text overlaps items.
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QGraphicsView.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self._probe_timer = QTimer(self)
        self._probe_timer.setInterval(_PROBE_INTERVAL_MS)
        self._probe_timer.timeout.connect(self.update_probe)
        self.scale(1.5, 1.5)
        self.centerOn(0, 0)
        scene.tool_changed.connect(self._on_tool_changed)
        scene.text_activated.connect(self.edit_text)
        scene.message.connect(lambda _text: self._forget_hover())

    # -- zoom and pan --------------------------------------------------------------- #

    @property
    def zoom(self) -> float:
        """The present zoom factor."""
        return self.transform().m11()

    def zoom_by(self, factor: float, anchor: QPoint | None = None) -> None:
        """Zoom, keeping the point under ``anchor`` (default: the centre) fixed."""
        factor = min(max(self.zoom * factor, MIN_ZOOM), MAX_ZOOM) / self.zoom
        place = anchor if anchor is not None else self.viewport().rect().center()
        before = self.mapToScene(place)
        self.scale(factor, factor)
        shift = self.mapToScene(place) - before
        self.translate(shift.x(), shift.y())
        if self.editor is not None:
            self.editor.finish(takes_over=True)  # it would be left behind
        self.zoom_changed.emit(self.zoom)

    def fit(self) -> None:
        """Show the whole sheet."""
        bounds = QRectF()
        for item in self.schematic.part_items:
            bounds = bounds.united(item.sceneBoundingRect())  # with the texts, which the model cannot measure
        if bounds.isEmpty():
            self.resetTransform()
            self.scale(1.5, 1.5)
            self.centerOn(0, 0)
        else:
            area = bounds.adjusted(-40, -40, 40, 40)
            self.fitInView(area, Qt.AspectRatioMode.KeepAspectRatio)
            if self.zoom > 3:
                self.scale(3 / self.zoom, 3 / self.zoom)
                self.centerOn(area.center())
        self.zoom_changed.emit(self.zoom)

    def start_area_zoom(self) -> None:
        """Let the user drag a box around what to see. The tool in use is kept."""
        self.is_zooming_area = True
        self.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def end_area_zoom(self) -> None:
        """Let the mouse do again what it did."""
        self.is_zooming_area, self._area_from = False, None
        self._on_tool_changed(self.schematic.tool.name)
        self.viewport().update()

    def zoom_to(self, area: QRectF) -> None:
        """Fill the view with a part of the sheet."""
        size = self.viewport().size() / self.zoom
        self.zoom_by(min(size.width() / area.width(), size.height() / area.height()))
        self.centerOn(area.center())

    def _zoom_box(self) -> QRect | None:
        """Return the box that is being dragged, in the window."""
        if self._area_from is None or self._mouse is None:
            return None
        return QRect(self._area_from, self._mouse).normalized()

    def show_position(self, x: int, y: int) -> None:
        """Centre on a place, zoomed in enough to read."""
        if self.zoom < 1:
            self.zoom_by(1.5 / self.zoom)
        self.centerOn(x, y)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta()
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self._pan(QPoint(delta.x() or delta.y(), 0) / 2)
        else:
            self.zoom_by(1.0015 ** delta.y(), event.position().toPoint())
        event.accept()

    def _pan(self, pixels: QPoint) -> None:
        if self.editor is not None:
            self.editor.finish(takes_over=True)
        self.translate(pixels.x() / self.zoom, pixels.y() / self.zoom)

    # -- mouse and keyboard ------------------------------------------------------------ #

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() is Qt.MouseButton.MiddleButton:
            self._pan_from = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() is Qt.MouseButton.RightButton:
            event.accept()  # keeps the selection for the context menu
        elif self.is_zooming_area:
            self._area_from = self._mouse = event.position().toPoint()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._mouse = event.position().toPoint()
        if self._pan_from is not None:
            self._pan(self._mouse - self._pan_from)
            self._pan_from = self._mouse
            return
        if self.is_zooming_area:
            self.viewport().update()
            return
        super().mouseMoveEvent(event)
        self._hover(self.mapToScene(self._mouse), bool(event.buttons()))
        point = self.schematic.snap(self.mapToScene(self._mouse))
        self.cursor_moved.emit(point.x, point.y)
        self.update_probe()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() is Qt.MouseButton.MiddleButton:
            self._pan_from = None
            self._on_tool_changed(self.schematic.tool.name)
            if self.is_zooming_area:
                self.start_area_zoom()
        elif self.is_zooming_area:
            self._mouse = event.position().toPoint()
            box = self._zoom_box()
            self._area_from = None
            if event.button() is Qt.MouseButton.LeftButton and box is not None and min(box.width(), box.height()) >= _SMALLEST_BOX:
                self.end_area_zoom()
                self.zoom_to(self.mapToScene(box).boundingRect())
        else:
            super().mouseReleaseEvent(event)

    def _hover(self, place: QPointF, is_pressed: bool) -> None:
        """Show what a click would do at a place, and what net is there."""
        scene = self.schematic
        selecting = scene.tool.name == "select" and not is_pressed
        over_pin = selecting and not scene.is_live and scene.pin_at(place) is not None
        if over_pin != self._is_over_pin and scene.tool.name == "select":
            self.viewport().setCursor(Qt.CursorShape.CrossCursor if over_pin else Qt.CursorShape.ArrowCursor)
        self._is_over_pin = over_pin
        net = scene.net_at(place) if selecting or scene.tool.name == "probe" else None
        if net is not self._hovered:
            self._hovered = net
            self.viewport().update()

    def _forget_hover(self) -> None:
        self._hovered = None

    def highlight(self, net: Net | None) -> None:
        """Mark a net on the whole sheet until another is chosen; None ends it."""
        self.highlighted = net.name if net is not None else ""
        self.viewport().update()

    # -- editing texts where they stand ------------------------------------------------- #

    def edit_text(self, item_id: str, name: str = "") -> bool:
        """Open a small editor on the text of an item.

        Args:
            name: For parts: ``reference``, ``value`` or the name of a parameter.

        Returns:
            False if there is nothing to edit there.
        """
        scene, sheet = self.schematic, self.schematic.sheet
        role, prefix, is_mono = TextRole.PLAIN, "", False
        if (component := sheet.components.get(item_id)) is not None:
            if name == "value" and component.symbol.kind is SymbolKind.BLOCK:
                return False
            if name in component.params:
                text, role = component.params[name], TextRole.VALUE
            else:
                text = component.reference if name == "reference" else component.value
                role = TextRole.PLAIN if name == "reference" else TextRole.VALUE
            prefix = component.symbol.prefix
        elif (label := sheet.labels.get(item_id)) is not None:
            text, role, name = label.name, TextRole.NET, "name"
        elif (note := sheet.texts.get(item_id)) is not None:
            text, name = note.text, "text"
            is_mono = note.kind is TextKind.DIRECTIVE
            role = TextRole.DIRECTIVE if is_mono else TextRole.PLAIN
        else:
            return False

        def accept(new: str) -> None:
            if not new and name != "value" and name not in (component.params if component is not None else ()):
                scene.message.emit("It cannot be empty. Use Delete to remove it.")
                return

            def change(item: Any) -> None:
                if component is not None and name not in ("reference", "value"):
                    item.params[name] = new
                else:
                    setattr(item, name, new)

            if name == "reference" and (other := sheet.find_component(new)) is not None and other.id != item_id:
                scene.message.emit(f"{new} is used already.")
                return
            scene.update_item(item_id, f"Edit {name}", change)

        if self.editor is not None:
            self.editor.finish(takes_over=True)
        font = QFont(make_font(mono=is_mono))
        font.setPixelSize(min(40, max(12, round(font.pixelSize() * self.zoom))))
        self.editor = editor = SheetEditor(text, scene.theme, Names.of(sheet), role, prefix, font, accept, self.viewport())
        if name == "reference":
            editor.has_lines = False
        place = self.mapFromScene(self._text_place(item_id, name))
        editor.place(place - QPoint(4, 4))
        editor.finished.connect(self._close_editor)
        editor.show()
        editor.setFocus()
        return True

    def _text_place(self, item_id: str, name: str) -> QPointF:
        item = self.schematic.item_for(item_id)
        if isinstance(item, ComponentItem):
            areas = [area for (area, _, _), known in zip(item.texts, item.text_names) if known == name]
            area = areas[0] if areas else item.boundingRect()
        else:
            area = item.text_area if isinstance(item, LabelItem) else QRectF(0, 0, 1, 1)
        return item.pos() + area.topLeft()

    def _close_editor(self) -> None:
        if self.editor is not None:
            editor, self.editor = self.editor, None
            editor.hide()
            editor.deleteLater()
            self.setFocus()

    def leaveEvent(self, event: object) -> None:
        self._mouse = self._hovered = None
        self.update_probe()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if self.is_zooming_area:
            self.end_area_zoom()
            return
        if self.schematic.tool.name != "select":
            self.schematic.cancel()
            return
        item = self.schematic.item_at(self.mapToScene(event.pos()))
        if item is not None and not item.isSelected():
            self.schematic.select([item.item_id])
        self.menu_requested.emit(event.globalPos())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.is_zooming_area and event.key() == Qt.Key.Key_Escape:
            self.end_area_zoom()
            return
        # Straight to the scene: the view would scroll on arrow keys.
        self.schematic.keyPressEvent(event)

    def cursor_position(self) -> QPointF | None:
        """Return the scene position of the mouse, if it is over the view."""
        return None if self._mouse is None else self.mapToScene(self._mouse)

    def _on_tool_changed(self, name: str) -> None:
        self._is_over_pin = False
        selecting = name == "select"
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag if selecting else QGraphicsView.DragMode.NoDrag)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor if selecting else Qt.CursorShape.CrossCursor)

    # -- drag and drop from the library --------------------------------------------------- #

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        data = event.mimeData()
        if data.hasFormat(SYMBOL_FORMAT) or data.hasFormat(PROBE_FORMAT) or data.hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasFormat(SYMBOL_FORMAT):
            self.schematic.tool.move(self.mapToScene(event.position().toPoint()))
            event.acceptProposedAction()
        elif event.mimeData().hasFormat(PROBE_FORMAT) or event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasFormat(PROBE_FORMAT):
            payload = bytes(event.mimeData().data(PROBE_FORMAT).data())
            self.probe_dropped.emit(payload, self.mapToScene(event.position().toPoint()))
            event.acceptProposedAction()
            return
        if event.mimeData().hasUrls() and not event.mimeData().hasFormat(SYMBOL_FORMAT):
            paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                event.acceptProposedAction()
                place = self.mapToScene(event.position().toPoint())
                # Afterwards: a dialog would keep the other program waiting for the end of the drop.
                QTimer.singleShot(0, self, lambda: self.files_dropped.emit(paths, place))
            return
        symbol = self.find_symbol(bytes(event.mimeData().data(SYMBOL_FORMAT).data()).decode())
        if symbol is not None:
            self.schematic.start_component(symbol)
            self.schematic.tool.press(self.mapToScene(event.position().toPoint()))
            self.schematic.set_tool()
            event.acceptProposedAction()

    # -- probing ---------------------------------------------------------------------------- #

    def set_live(self, live: bool) -> None:
        """Keep the probe text up to date while a simulation runs."""
        if live:
            self._probe_timer.start()
        else:
            self._probe_timer.stop()
            self.update_probe()

    def update_probe(self) -> None:
        """Read the value under the mouse, and those on the sheet, again."""
        annotations = [] if self.annotate is None else self.annotate(self.schematic)
        if annotations != self.annotations:
            self.annotations = annotations
            self.viewport().update()
        text = ""
        if self.probe is not None and self._mouse is not None and self.schematic.tool.name in ("select", "probe"):
            place = self.mapToScene(self._mouse)
            text = "\n".join(filter(None, [*(item.message for item in self.marks_at(place)), self.probe(self.schematic, place)]))
        if text or self.probe_text:
            self.probe_text = text
            self.viewport().update()

    # -- mistakes ----------------------------------------------------------------------------- #

    def set_marks(self, findings: Iterable[Diagnostic]) -> None:
        """Mark what is wrong on this sheet: parts, pins and whole nets."""
        sheet, connectivity = self.schematic.sheet, self.schematic.connectivity
        self._marks = []
        for item in findings:
            areas: list[QRectF] = []
            lines: list[QLineF] = []
            component = sheet.components.get(item.component_id or "")
            if item.component_id is not None and component is None:
                continue  # on another sheet, or gone
            if item.position is not None and (component is None or item.position != component.position):
                areas.append(_around(item.position))
            elif component is not None:
                bounds = component.bounds()
                areas.append(QRectF(bounds.left, bounds.top, bounds.width, bounds.height).adjusted(-5, -5, 5, 5))
            for name in item.nets:
                if (net := connectivity.net_named(name)) is not None and not net.is_ground:
                    wires = [sheet.wires[key] for key in net.wire_ids]
                    lines += [QLineF(wire.start.x, wire.start.y, wire.end.x, wire.end.y) for wire in wires]
                    if not wires:
                        areas += [_around(sheet.components[key].pin_position(number)) for key, number in net.pins]
            if areas or lines:
                self._marks.append((item, areas, lines))
        self.viewport().update()

    @property
    def marked(self) -> list[Diagnostic]:
        """What is marked on the sheet."""
        return [item for item, _, _ in self._marks]

    def marks_at(self, place: QPointF) -> list[Diagnostic]:
        """Return the mistakes marked at a place."""
        near = QRectF(place.x() - 5, place.y() - 5, 10, 10)
        return [
            item for item, areas, lines in self._marks
            if any(area.contains(place) for area in areas)
            or any(near.intersects(QRectF(line.p1(), line.p2()).normalized().adjusted(-1, -1, 1, 1)) for line in lines)
        ]  # fmt: skip

    def _draw_marks(self, painter: QPainter) -> None:
        theme = self.schematic.theme
        for item, areas, lines in self._marks:
            color = QColor(theme.color("error" if item.severity is Severity.ERROR else "selection"))  # the theme shares its own
            pen = QPen(color, 2)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for area in areas:
                painter.drawRoundedRect(area, 5, 5)
            color.setAlpha(110)
            painter.setPen(QPen(color, 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLines(lines)

    # -- drawing ------------------------------------------------------------------------------ #

    def drawBackground(self, painter: QPainter, rect: QRectF | QRect) -> None:
        theme = self.schematic.theme
        area = QRectF(rect)
        painter.fillRect(area, theme.color("canvas"))
        step = self._dot_distance()
        left, top = math.floor(area.left() / step) * step, math.floor(area.top() / step) * step
        key = step, int(area.width() / step) + 2, int(area.height() / step) + 2
        if self._grid is None or self._grid[0] != key:
            self._grid = key, QPolygonF([QPointF(i * step, j * step) for i in range(key[1]) for j in range(key[2])])
        pen = QPen(theme.color("grid"), 1.6)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.translate(left, top)
        painter.drawPoints(self._grid[1])
        painter.translate(-left, -top)

    def _dot_distance(self) -> int:
        """Return the distance between the dots of the grid; further apart than the grid itself when zoomed out."""
        step = self.schematic.grid
        while step * self.zoom < _DOT_DISTANCE:
            step *= 5 if step == self.schematic.grid else 2
        return step

    @property
    def draws_at_once(self) -> bool:
        """Whether the graphics card draws the whole sheet in a few calls."""
        scene = self.schematic
        many = len(scene.sheet.components) + len(scene.sheet.wires) >= _MANY_ITEMS
        return self.is_accelerated and many and self.zoom < _CLOSE_UP and not self._renderer.has_failed

    def paintEvent(self, event: QPaintEvent) -> None:
        if not self.draws_at_once:
            super().paintEvent(event)
            return
        painter = QPainter(self.viewport())
        self.paint_at_once(painter)
        painter.end()
        if self._renderer.has_failed:
            self.viewport().update()  # once more, the slow way

    def paint_at_once(self, painter: QPainter) -> None:
        """Draw everything with the graphics card; its context must be current."""
        scene, window = self.schematic, QRectF(self.viewport().rect())
        self._renderer.attach(QOpenGLContext.currentContext())
        if self._revision != scene.revision:
            self._renderer.update(scene.part_items, scene.junction_items, scene.open_pins)
            self._revision = scene.revision
        self._renderer.hide(scene.hidden_wires)
        to_window = self.viewportTransform()
        area = self.mapToScene(self.viewport().rect()).boundingRect()
        painter.setRenderHints(self.renderHints())
        painter.setWorldTransform(to_window)
        painter.fillRect(area, scene.theme.color("canvas"))
        offset = scene.drag_offset
        self._renderer.draw(painter, to_window, window, scene.theme, QPointF(offset.x, offset.y), self._dot_distance())
        option = QStyleOptionGraphicsItem()
        for item in [*(item for item in scene.part_items if not is_plain(item)), *scene.passing_items]:
            if item.isVisible() and item.sceneBoundingRect().intersects(area):
                painter.save()
                painter.setWorldTransform(item.sceneTransform() * to_window)
                painter.setOpacity(item.effectiveOpacity())
                item.paint(painter, option, self.viewport())
                painter.restore()
        self.drawForeground(painter, area)
        if not (frame := self.rubberBandRect()).isEmpty():
            painter.resetTransform()
            fill = QColor(scene.theme.color("accent"))
            painter.setPen(fill)
            fill.setAlpha(40)
            painter.setBrush(fill)
            painter.drawRect(frame)

    def release_graphics(self) -> None:
        """Give back the memory of the graphics card. Call it before the view is deleted."""
        surface = self.viewport()
        if isinstance(surface, QOpenGLWidget) and surface.isValid():
            surface.makeCurrent()
            self._renderer.release()
            surface.doneCurrent()

    def drawForeground(self, painter: QPainter, rect: QRectF | QRect) -> None:
        theme = self.schematic.theme
        self._draw_nets(painter)
        self._draw_marks(painter)
        if self.annotations and self.zoom > 0.35:
            self._draw_annotations(painter)
        if (area := self._zoom_box()) is not None:
            painter.save()
            painter.resetTransform()
            fill = QColor(theme.color("accent"))
            painter.setPen(QPen(fill, 1, Qt.PenStyle.DashLine))
            fill.setAlpha(40)
            painter.setBrush(fill)
            painter.drawRect(area)
            painter.restore()
        if not self.probe_text or self._mouse is None:
            return
        painter.save()
        painter.resetTransform()
        font = make_font(9, mono=True)
        size = QFontMetrics(font).size(0, self.probe_text)
        box = QRect(self._mouse + QPoint(16, 16), size).adjusted(0, 0, 16, 10)
        limits = self.viewport().rect()
        if box.right() > limits.right():
            box.moveRight(self._mouse.x() - 8)
        if box.bottom() > limits.bottom():
            box.moveBottom(self._mouse.y() - 8)
        painter.setPen(theme.color("accent"))
        painter.setBrush(theme.color("raised"))
        painter.drawRoundedRect(box, 4, 4)
        painter.setPen(theme.color("text"))
        painter.setFont(font)
        painter.drawText(box.adjusted(8, 5, 0, 0), 0, self.probe_text)
        painter.restore()

    def _draw_nets(self, painter: QPainter) -> None:
        """Mark the net under the mouse, and the one that was chosen."""
        scene = self.schematic
        chosen = scene.connectivity.net_named(self.highlighted) if self.highlighted else None
        chosen = chosen or next((bus for bus in scene.connectivity.buses if bus.name == self.highlighted), None)
        sheet = scene.sheet
        for net, strength in ((self._hovered, 70), (chosen, 130)):
            if net is None or net is self._hovered and net is chosen and strength == 70:
                continue
            color = QColor(scene.theme.color("accent"))
            color.setAlpha(strength)
            painter.setPen(QPen(color, 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            wires = [sheet.wires[key] for key in net.wire_ids if key in sheet.wires]
            painter.drawLines([QLineF(wire.start.x, wire.start.y, wire.end.x, wire.end.y) for wire in wires])
            painter.setPen(QPen(color, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for key, number in net.pins:
                if key in sheet.components:
                    painter.drawEllipse(_around(sheet.components[key].pin_position(number)))
            for key in net.label_ids:
                if key in sheet.labels:
                    painter.drawEllipse(_around(sheet.labels[key].position))

    def _draw_annotations(self, painter: QPainter) -> None:
        theme = self.schematic.theme
        font = make_font(6.5, mono=True)
        metrics = QFontMetrics(font)
        painter.setFont(font)
        for position, text in self.annotations:
            box = QRectF(position.x(), position.y() - 6, metrics.horizontalAdvance(text) + 6, 12)
            painter.setPen(QPen(theme.color("accent"), 0.6))
            painter.setBrush(theme.color("raised"))
            painter.drawRoundedRect(box, 2, 2)
            painter.setPen(theme.color("text"))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
