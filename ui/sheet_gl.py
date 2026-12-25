"""Draws a whole sheet with the graphics card, for sheets with many parts.

``QGraphicsView`` calls Python for every item it draws, which is too slow for
thousands of parts. Here the sheet lies ready in the memory of the graphics
card, so a frame costs a few calls no matter how much is on it. Zooming,
panning and dragging only change numbers that the shaders use.
"""

from __future__ import annotations

import logging
import math
import weakref
from collections.abc import Iterable, Sequence
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QMatrix4x4,
    QOpenGLContext,
    QPainter,
    QPainterPath,
    QTransform,
    QVector2D,
    QVector4D,
)
from PySide6.QtOpenGL import QOpenGLBuffer, QOpenGLShader, QOpenGLShaderProgram, QOpenGLTexture

from shiboken6 import getCppPointer

from core.models import Point, SymbolKind, TextKind
from ui.items import (
    BUS_WIDTH,
    LINE_WIDTH,
    MIN_TEXT_DETAIL,
    ComponentItem,
    LabelItem,
    NoteItem,
    SchematicItem,
    SymbolShape,
    WireItem,
    make_font,
)
from ui.theme import Theme

logger = logging.getLogger(__name__)

Floats = NDArray[np.float32]

ROLES = ("wire", "symbol", "symbol_fill", "reference", "value", "label", "directive", "comment", "open_pin", "selection")
_ROLE = {name: index for index, name in enumerate(ROLES)}
_SELECTED = _ROLE["selection"]

# A corner of a line: start, end, which corner (along, across), width, role, whether it is selected.
_LINE_FLOATS = 9
# A corner of a triangle: place, place in the atlas, role, whether it is selected.
_FACE_FLOATS = 6
_LARGEST_TEXTURE = 8192  # what practically all graphics cards can do
_GAP = 24  # pixels between characters in the atlas, or they show in each other's reductions
_CORNERS = np.array([(0, -1), (1, -1), (1, 1), (0, -1), (1, 1), (0, 1)], dtype=np.float32)

_GL_FLOAT, _GL_TRIANGLES, _GL_BLEND = 0x1406, 0x0004, 0x0BE2
_GL_SRC_ALPHA, _GL_ONE_MINUS_SRC_ALPHA, _GL_ONE = 0x0302, 0x0303, 1
_GL_DEPTH_TEST, _GL_STENCIL_TEST, _GL_SCISSOR_TEST = 0x0B71, 0x0B90, 0x0C11

_LINE_VERTEX = """
attribute highp vec2 start; attribute highp vec2 end; attribute mediump vec2 corner;
attribute mediump float width; attribute mediump vec2 look;
uniform highp mat4 matrix; uniform highp float zoom; uniform highp vec2 offset; uniform mediump vec4 colors[10];
varying mediump vec4 color;
void main() {
    highp vec2 along = end - start;
    highp float size = length(along);
    along = size > 0.0 ? along / size : vec2(1.0, 0.0);
    highp float half_width = max(width, 1.0 / zoom) * 0.5;
    highp vec2 place = mix(start, end, corner.x) + along * half_width * (corner.x * 2.0 - 1.0)
        + vec2(-along.y, along.x) * half_width * corner.y + offset * look.y;
    color = colors[int((look.y > 0.5 ? float(SELECTED) : look.x) + 0.5)];
    gl_Position = matrix * vec4(place, 0.0, 1.0);
}
""".replace("SELECTED", str(_SELECTED))
_LINE_FRAGMENT = "varying mediump vec4 color; void main() { gl_FragColor = color; }"
_FACE_VERTEX = """
attribute highp vec2 place; attribute highp vec2 atlas; attribute mediump vec2 look;
uniform highp mat4 matrix; uniform highp vec2 offset; uniform mediump vec4 colors[10];
varying mediump vec4 color; varying highp vec2 spot;
void main() {
    spot = atlas;
    color = colors[int((look.y > 0.5 && (look.x < 1.5 || look.x > 4.5) ? float(SELECTED) : look.x) + 0.5)];
    gl_Position = matrix * vec4(place + offset * look.y, 0.0, 1.0);
}
""".replace("SELECTED", str(_SELECTED))
_FACE_FRAGMENT = """
varying mediump vec4 color; varying highp vec2 spot; uniform sampler2D glyphs;
void main() { gl_FragColor = vec4(color.rgb, spot.x < 0.0 ? color.a : color.a * texture2D(glyphs, spot).a); }
"""
_GRID_VERTEX = """
attribute highp vec2 place; uniform highp mat4 matrix; uniform highp vec2 origin; uniform highp float distance_;
varying highp vec2 cell;
void main() { cell = (place - origin) / distance_; gl_Position = matrix * vec4(place, 0.0, 1.0); }
"""
_GRID_FRAGMENT = """
varying highp vec2 cell; uniform mediump vec4 dot_color; uniform highp float pixels;
void main() {
    highp vec2 away = (fract(cell + 0.5) - 0.5) * pixels;
    gl_FragColor = vec4(dot_color.rgb, 1.0 - smoothstep(0.55, 1.25, length(away)));
}
"""


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #


def _polygons(path: QPainterPath) -> list[NDArray[np.float64]]:
    """Return the curves of a path as polygons, fine enough for a close look."""
    fine = QTransform.fromScale(4, 4)
    found = []
    for polygon in path.toSubpathPolygons(fine):
        points = np.array([(point.x() / 4, point.y() / 4) for point in polygon.toList()], dtype=np.float64)
        if len(points) > 1:
            found.append(points)
    return found


def triangulate(points: NDArray[np.float64]) -> list[int]:
    """Cut a simple polygon into triangles, given as indices of its corners."""
    order = list(range(len(points)))
    if len(order) > 1 and np.allclose(points[0], points[-1]):
        order.pop()
    x, y = points[order, 0], points[order, 1]
    if float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y)) < 0:
        order.reverse()

    def turn(a: int, b: int, c: int) -> float:
        (ax, ay), (bx, by), (cx, cy) = points[a], points[b], points[c]
        return float((bx - ax) * (cy - ay) - (by - ay) * (cx - ax))

    result: list[int] = []
    while len(order) > 3:
        for index in range(len(order)):
            a, b, c = order[index - 1], order[index], order[(index + 1) % len(order)]
            if turn(a, b, c) > 0 and not any(
                turn(a, b, p) > 0 and turn(b, c, p) > 0 and turn(c, a, p) > 0 for p in order if p not in (a, b, c)
            ):
                break
        else:
            index, (a, b, c) = 1, (order[0], order[1], order[2])  # crosses itself; anything goes
        result += [a, b, c]
        order.pop(index)
    return result + order if len(order) == 3 else result


def _line_rows(segments: NDArray[np.float32], width: float, role: str) -> Floats:
    """Return six corners for each ``x1 y1 x2 y2``."""
    rows = np.empty((len(segments) * 6, _LINE_FLOATS), dtype=np.float32)
    rows[:, :4] = np.repeat(segments, 6, axis=0)
    rows[:, 4:6] = np.tile(_CORNERS, (len(segments), 1))
    rows[:, 6] = width
    rows[:, 7] = _ROLE[role]
    rows[:, 8] = 0
    return rows


def _face_rows(points: NDArray[np.float64], role: str) -> Floats:
    rows = np.full((len(points), _FACE_FLOATS), -1, dtype=np.float32)
    rows[:, :2] = points
    rows[:, 4] = _ROLE[role]
    rows[:, 5] = 0
    return rows


_NO_LINES = np.empty((0, _LINE_FLOATS), dtype=np.float32)
_NO_FACES = np.empty((0, _FACE_FLOATS), dtype=np.float32)


def _joined(parts: Sequence[Floats], empty: Floats) -> Floats:
    return np.concatenate(parts) if parts else empty


class Atlas:
    """A picture with the characters in use, from which texts are put together."""

    SCALE = 4  # sharp up to this zoom
    WIDTH = 2048

    def __init__(self) -> None:
        self.image = QImage(self.WIDTH, 1024, QImage.Format.Format_RGBA8888)
        self.image.fill(Qt.GlobalColor.transparent)
        self.is_changed = True
        self.generation = 0
        """Counts how often the picture has grown, which moves all characters in it."""
        self._places: dict[tuple[str, str], tuple[float, float, float, float, float]] = {}
        self._metrics: dict[str, QFontMetricsF] = {}
        self._x = self._y = _GAP  # off the edge: smooth edges are sampled a little outside
        self._row = 0

    def _glyph(self, font: QFont, character: str) -> tuple[float, float, float, float, float]:
        """Return the box of a character in the picture in pixels, and how far it advances."""
        key = font.key(), character
        if key not in self._places:
            metrics = self._metrics.setdefault(font.key(), QFontMetricsF(font))
            large = QFont(font)
            large.setPixelSize(font.pixelSize() * self.SCALE)
            advance = metrics.horizontalAdvance(character)
            width, height = round((advance + 4) * self.SCALE), round((metrics.height() + 2) * self.SCALE)
            if self._x + width > self.WIDTH:
                self._x, self._y, self._row = _GAP, self._y + self._row, 0
            if self._y + height > self.image.height():
                self.image = self.image.copy(0, 0, self.WIDTH, self.image.height() * 2)
                self.generation += 1
            painter = QPainter(self.image)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setFont(large)
            painter.setPen(QColor("white"))
            painter.drawText(QPointF(self._x + 2 * self.SCALE, self._y + (metrics.ascent() + 1) * self.SCALE), character)
            painter.end()
            self._places[key] = self._x, self._y, width, height, advance
            self._x += width + _GAP
            self._row = max(self._row, height + _GAP)
            self.is_changed = True
        return self._places[key]

    def text(self, font: QFont, text: str, left: float, top: float, role: str, line_height: float) -> Floats:
        """Return the triangles of a text; ``top`` is the top of its first line. The atlas is in pixels."""
        boxes = []
        for row, line in enumerate(text.split("\n")):
            x, y = left, top + row * line_height
            for character in line:
                u, v, width, height, advance = self._glyph(font, character)
                if not character.isspace():
                    boxes.append((x - 2, y - 1, width / self.SCALE, height / self.SCALE, u, v, width, height))
                x += advance
        if not boxes:
            return _NO_FACES
        box = np.repeat(np.array(boxes, dtype=np.float32), 6, axis=0)
        corner = np.tile((_CORNERS + np.array([0, 1], dtype=np.float32)) * np.array([1, 0.5], dtype=np.float32), (len(boxes), 1))
        rows = np.empty((len(box), _FACE_FLOATS), dtype=np.float32)
        rows[:, 0:2] = box[:, 0:2] + corner * box[:, 2:4]
        rows[:, 2:4] = box[:, 4:6] + corner * box[:, 6:8]
        rows[:, 4] = _ROLE[role]
        rows[:, 5] = 0
        return rows


@lru_cache(maxsize=4096)
def _shape_rows(shape: SymbolShape) -> tuple[Floats, Floats]:
    """Return lines and faces of a symbol at the origin."""
    lines, faces = [], []
    for path in (shape.outline, shape.boxes, shape.solid):
        for points in _polygons(path):
            segments = np.column_stack((points[:-1], points[1:])).astype(np.float32)
            lines.append(_line_rows(segments, LINE_WIDTH, "symbol"))
    for path, role in ((shape.boxes, "symbol_fill"), (shape.solid, "symbol")):
        for points in _polygons(path):
            if len(points) > 2 and (corners := triangulate(points)):
                faces.append(_face_rows(points[corners], role))
    return _joined(lines, _NO_LINES), _joined(faces, _NO_FACES)


def _moved(rows: Floats, x: float, y: float, columns: int) -> Floats:
    copy = rows.copy()
    for column in range(0, columns, 2):
        copy[:, column] += x
        copy[:, column + 1] += y
    return copy


class Geometry:
    """Lines, faces and texts of one item, in sheet coordinates."""

    def __init__(self, item: SchematicItem, atlas: Atlas) -> None:
        self.item = item
        self.lines, self.faces, self.texts = _NO_LINES, _NO_FACES, _NO_FACES
        x, y = item.origin.x, item.origin.y
        if isinstance(item, WireItem):
            line = item.line
            segment = np.array([(line.x1(), line.y1(), line.x2(), line.y2())], dtype=np.float32)
            self.lines = _line_rows(segment, BUS_WIDTH if item.is_bus else LINE_WIDTH, "wire")
        elif isinstance(item, ComponentItem):
            lines, faces = _shape_rows(item.drawn_shape)
            self.lines, self.faces = _moved(lines, x, y, 4), _moved(faces, x, y, 2)
            font = make_font()
            texts = [
                atlas.text(font, text, x + area.left(), y + area.top(), role, area.height()) for area, role, text in item.texts
            ]
            small = make_font(7)
            metrics = QFontMetricsF(small)
            for place, text in item.drawn_shape.texts:
                left, top = place.x() - metrics.horizontalAdvance(text) / 2, place.y() - metrics.height() / 2
                texts.append(atlas.text(small, text, x + left, y + top, "symbol", metrics.height()))
            self.texts = _joined(texts, _NO_FACES)
        elif isinstance(item, LabelItem):
            parts = [_line_rows(np.column_stack((p[:-1], p[1:])).astype(np.float32), 1.2, "label") for p in _polygons(item.flag)]
            if item.label.port is None:
                parts.append(_line_rows(np.array([(-2.5, 0, 2.5, 0), (0, -2.5, 0, 2.5)], dtype=np.float32), 1.2, "label"))
            self.lines = _moved(_joined(parts, _NO_LINES), x, y, 4)
            area = item.text_area
            self.texts = atlas.text(make_font(bold=True), item.caption, x + area.left(), y + area.top(), "label", area.height())
        elif isinstance(item, NoteItem):
            is_code = item.text.kind is TextKind.DIRECTIVE
            font = make_font(mono=is_code)
            role = "directive" if is_code else "comment"
            self.texts = atlas.text(font, item.text.text, x, y, role, QFontMetricsF(font).lineSpacing())


def is_plain(item: SchematicItem) -> bool:
    """Tell whether an item always looks the same, so that it can lie on the graphics card."""
    if not isinstance(item, ComponentItem):
        return True
    return item.component.enabled and not item.component.symbol.behavior and item.component.symbol.kind is not SymbolKind.GRAPHIC


# --------------------------------------------------------------------------- #
# Drawing
# --------------------------------------------------------------------------- #


class _Batch:
    """Triangles on the graphics card."""

    def __init__(self, rows: Floats, attributes: Sequence[tuple[str, int]]) -> None:
        self.count = len(rows)
        self.size = rows.nbytes
        self._attributes = attributes
        self._stride = rows.shape[1] * 4
        self._buffer = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
        self._buffer.create()
        self._buffer.bind()
        self._buffer.allocate(rows.tobytes(), rows.nbytes)
        self._buffer.release()

    def draw(self, program: QOpenGLShaderProgram) -> None:
        if not self.count:
            return
        self._buffer.bind()
        offset = 0
        for name, size in self._attributes:
            program.enableAttributeArray(name)  # type: ignore[call-overload]
            program.setAttributeBuffer(name, _GL_FLOAT, offset, size, self._stride)  # type: ignore[call-overload]
            offset += 4 * size
        QOpenGLContext.currentContext().functions().glDrawArrays(_GL_TRIANGLES, 0, self.count)
        for name, _ in self._attributes:
            program.disableAttributeArray(name)  # type: ignore[call-overload]
        self._buffer.release()

    def destroy(self) -> None:
        self._buffer.destroy()


_LINE_ATTRIBUTES = (("start", 2), ("end", 2), ("corner", 2), ("width", 1), ("look", 2))
_FACE_ATTRIBUTES = (("place", 2), ("atlas", 2), ("look", 2))


class SheetRenderer:
    """Keeps the sheet on the graphics card and draws it.

    All methods but :meth:`update` need the OpenGL context to be current.
    """

    def __init__(self) -> None:
        self._atlas = Atlas()
        self._geometry: dict[str, Geometry] = {}
        self._items: list[SchematicItem] = []
        self._junctions = _NO_FACES
        self._open_pins = _NO_LINES
        self._batches: list[_Batch] = []
        self._programs: list[QOpenGLShaderProgram] = []
        self._texture: QOpenGLTexture | None = None
        self._is_stale = True
        self._context = 0  # its address
        self.hidden: set[str] = set()
        self.has_failed = False
        """Whether the graphics card does not do what is needed."""

    def attach(self, context: QOpenGLContext | None) -> None:
        """Note which context is in use, and start over if it is another one than before."""
        address = getCppPointer(context)[0] if context is not None else 0
        if context is None or address == self._context:
            return
        self._forget()
        self._context = address
        # Not a method of the view: it may be half deleted when its context goes.
        me = weakref.ref(self)

        def on_gone() -> None:
            if (renderer := me()) is not None:
                renderer._forget()

        context.aboutToBeDestroyed.connect(on_gone)

    def _forget(self) -> None:
        """Let go of what was in a context that is gone; its memory went with it."""
        self._batches, self._programs, self._texture, self._is_stale, self._context = [], [], None, True, 0

    def update(self, items: Iterable[SchematicItem], junctions: Iterable[QPointF], open_pins: Iterable[Point]) -> None:
        """Take over the items of the sheet; those that are unchanged are kept as they are."""
        self._items = [item for item in items if is_plain(item)]
        generation = self._atlas.generation
        present: dict[str, Geometry] = {}
        for item in self._items:
            known = self._geometry.get(item.item_id)
            present[item.item_id] = known if known is not None and known.item is item else Geometry(item, self._atlas)
        self._geometry = present
        if self._atlas.generation != generation:
            self._geometry = {item.item_id: Geometry(item, self._atlas) for item in self._items}
        angles = np.linspace(0, 2 * np.pi, 13)
        circle = 3.2 * np.column_stack((np.cos(angles), np.sin(angles)))
        fan = np.array([point for a, b in zip(circle, circle[1:]) for point in ((0.0, 0.0), a, b)])
        self._junctions = _joined([_face_rows(fan + (p.x(), p.y()), "wire") for p in junctions], _NO_FACES)
        ring = 2.6 / 3.2 * np.column_stack((circle[:-1], circle[1:]))
        self._open_pins = _joined(
            [_line_rows((ring + (at.x, at.y, at.x, at.y)).astype(np.float32), 1.2, "open_pin") for at in open_pins], _NO_LINES
        )
        self._is_stale = True

    @property
    def size_in_bytes(self) -> int:
        """How much memory the sheet takes on the graphics card, which may be memory of the computer itself."""
        return sum(batch.size for batch in self._batches) + self._atlas.image.sizeInBytes() * 4 // 3

    def hide(self, ids: set[str]) -> None:
        """Leave out wires that are shown in another way for now."""
        if ids != self.hidden:
            self.hidden = set(ids)
            self._is_stale = True

    def selection_changed(self) -> None:
        """Have the selected items drawn in another colour."""
        self._is_stale = True

    def _prepare(self) -> bool:
        if not self._programs:
            for vertex, fragment in (
                (_LINE_VERTEX, _LINE_FRAGMENT), (_FACE_VERTEX, _FACE_FRAGMENT), (_GRID_VERTEX, _GRID_FRAGMENT)
            ):  # fmt: skip
                program = QOpenGLShaderProgram()
                if not (
                    program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vertex)
                    and program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, fragment)
                    and program.link()
                ):
                    logger.warning("the sheet is drawn without shaders: %s", program.log())
                    self.has_failed = True
                    return False
                self._programs.append(program)
        if self._is_stale:
            self._upload()
        if self._atlas.image.height() > _LARGEST_TEXTURE:  # very many different characters
            logger.warning("the sheet is drawn part by part: it has too many different characters")
            self.has_failed = True
            return False
        if self._texture is None or self._atlas.is_changed:
            if self._texture is not None:
                self._texture.destroy()
            self._texture = QOpenGLTexture(self._atlas.image)
            self._texture.setMinMagFilters(QOpenGLTexture.Filter.LinearMipMapLinear, QOpenGLTexture.Filter.Linear)
            self._atlas.is_changed = False
        return True

    def _upload(self) -> None:
        for batch in self._batches:
            batch.destroy()
        kinds: list[Floats] = []
        parts = [part for part in self._geometry.values() if part.item.item_id not in self.hidden]
        chosen = np.array([part.item.isSelected() for part in parts], dtype=np.float32)
        for name, empty in (("lines", _NO_LINES), ("faces", _NO_FACES), ("texts", _NO_FACES)):
            tables = [getattr(part, name) for part in parts]
            rows = _joined(tables, empty).copy()
            if len(rows):
                rows[:, -1] = np.repeat(chosen, [len(table) for table in tables])
            kinds.append(rows)
        height = self._atlas.image.height()
        for rows in kinds[1:]:
            in_atlas = rows[:, 2] >= 0
            rows[in_atlas, 2] /= Atlas.WIDTH
            rows[in_atlas, 3] /= height
        lines, faces, texts = kinds
        self._batches = [
            _Batch(faces, _FACE_ATTRIBUTES), _Batch(lines, _LINE_ATTRIBUTES),
            _Batch(self._junctions, _FACE_ATTRIBUTES), _Batch(texts, _FACE_ATTRIBUTES),
            _Batch(self._open_pins, _LINE_ATTRIBUTES),
        ]  # fmt: skip
        self._is_stale = False

    def draw(self, painter: QPainter, to_window: QTransform, area: QRectF, theme: Theme, offset: QPointF, grid: float) -> bool:
        """Draw the sheet.

        Args:
            to_window: From the sheet to the window.
            area: The window.
            offset: How far the selected items have been dragged.
            grid: The distance between the dots of the grid.

        Returns:
            False if it was not possible, so that something else must draw.
        """
        if self.has_failed:
            return False
        painter.beginNativePainting()
        try:
            if not self._prepare():
                return False
            gl = QOpenGLContext.currentContext().functions()
            for capability in (_GL_DEPTH_TEST, _GL_STENCIL_TEST, _GL_SCISSOR_TEST):
                gl.glDisable(capability)
            gl.glEnable(_GL_BLEND)
            gl.glBlendFuncSeparate(_GL_SRC_ALPHA, _GL_ONE_MINUS_SRC_ALPHA, _GL_ONE, _GL_ONE_MINUS_SRC_ALPHA)
            matrix = QMatrix4x4()
            matrix.ortho(area)
            matrix = matrix * QMatrix4x4(to_window)
            zoom = to_window.m11()
            colors = [theme.color(role) for role in ROLES]
            values = [QVector4D(color.redF(), color.greenF(), color.blueF(), 1) for color in colors]
            faces, lines, junctions, texts, pins = self._batches
            line_program, face_program, grid_program = self._programs
            self._draw_grid(grid_program, matrix, to_window.inverted()[0].mapRect(area), grid, zoom, theme)
            assert self._texture is not None
            for program, batches in ((face_program, [faces]), (line_program, [lines, pins]), (face_program, [junctions, texts])):
                program.bind()
                program.setUniformValue("matrix", matrix)  # type: ignore[call-overload]
                program.setUniformValue("offset", QVector2D(offset))  # type: ignore[call-overload]
                for index, value in enumerate(values):
                    program.setUniformValue(f"colors[{index}]", value)  # type: ignore[call-overload]
                if program is line_program:
                    program.setUniformValue1f("zoom", zoom)  # type: ignore[call-overload]
                else:
                    self._texture.bind(0)
                    program.setUniformValue1i("glyphs", 0)  # type: ignore[call-overload]
                for batch in batches:
                    if batch not in (texts, pins) or zoom >= MIN_TEXT_DETAIL:
                        batch.draw(program)
                program.release()
            self._texture.release()
        finally:
            painter.endNativePainting()
        return True

    @staticmethod
    def _draw_grid(
        program: QOpenGLShaderProgram, matrix: QMatrix4x4, sheet: QRectF, grid: float, zoom: float, theme: Theme
    ) -> None:
        left, right, top, bottom = sheet.left(), sheet.right(), sheet.top(), sheet.bottom()
        corners = [(left, top), (right, top), (right, bottom), (left, top), (right, bottom), (left, bottom)]
        batch = _Batch(np.array(corners, dtype=np.float32), (("place", 2),))
        color = theme.color("grid")
        program.bind()
        program.setUniformValue("matrix", matrix)  # type: ignore[call-overload]
        origin = QVector2D(math.floor(left / grid) * grid, math.floor(top / grid) * grid)
        program.setUniformValue("origin", origin)  # type: ignore[call-overload]
        program.setUniformValue("dot_color", QVector4D(color.redF(), color.greenF(), color.blueF(), 1))  # type: ignore[call-overload]
        program.setUniformValue1f("distance_", grid)  # type: ignore[call-overload]
        program.setUniformValue1f("pixels", grid * zoom)  # type: ignore[call-overload]
        batch.draw(program)
        program.release()
        batch.destroy()

    def release(self) -> None:
        """Give back the memory of the graphics card."""
        for batch in self._batches:
            batch.destroy()
        if self._texture is not None:
            self._texture.destroy()
        self._batches, self._programs, self._texture, self._is_stale = [], [], None, True
