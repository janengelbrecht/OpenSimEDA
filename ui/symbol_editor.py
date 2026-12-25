"""The symbol editor: draw a symbol, name its pins, and give it a model."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QKeyEvent, QKeySequence, QMouseEvent, QPainter, QPaintEvent, QPainterPath, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.drawing import PIN_TYPES, Drawing, History, half_circle, outline_of
from core.library import Definition, Library, LibraryError, Part, definitions, model_text
from core.models import (
    GRID,
    Component,
    Graphic,
    GraphicKind,
    ModelError,
    Orientation,
    Pin,
    Point,
    Rect,
    SymbolDef,
    SymbolKind,
    symbol_to_dict,
)
from core.spice_text import decode_text
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol
from io_parsers import ltspice, qspice
from ui.items import LINE_WIDTH, SymbolShape, make_font
from ui.theme import Theme

SELECT, LINE, RECTANGLE, CIRCLE, ARC, TEXT, PIN = "Select", "Line", "Rectangle", "Circle", "Arc", "Text", "Pin"
TOOLS = {
    SELECT: ("S", "Select and move. Drag a square to change a shape."),
    LINE: ("L", "Click for each corner; double-click to end"),
    RECTANGLE: ("B", "Drag from corner to corner"),
    CIRCLE: ("C", "Drag a box around it"),
    ARC: ("A", "Drag from one end to the other, counter-clockwise"),
    TEXT: ("T", "Click where the text should be"),
    PIN: ("P", "Click where wires connect, or drag from there to the body"),
}
LETTERS = {
    "X": "X  Subcircuit", "R": "R  Resistor", "C": "C  Capacitor", "L": "L  Inductor", "D": "D  Diode", "Q": "Q  Bipolar transistor",
    "J": "J  JFET", "M": "M  MOSFET", "Z": "Z  MESFET", "S": "S  Voltage switch", "V": "V  Voltage source", "I": "I  Current source",
    "B": "B  Behavioural source", "E": "E  VCVS", "G": "G  VCCS",
}  # fmt: skip
_GRIDS = (10, 5, 2, 1)
_OWN_CATEGORY = "My parts"
_REACH = 6.0  # pixels
_SYMBOL_FILTER = "Symbols (*.asy *.qsym);;LTspice symbols (*.asy);;QSPICE symbols (*.qsym)"


def can_edit(symbol: SymbolDef) -> bool:
    """Tell if a symbol can be redrawn. Some draw themselves, by what they do."""
    return symbol.kind is SymbolKind.DEVICE and not symbol.behavior and bool(symbol.pins)


class SymbolCanvas(QWidget):
    """Where a symbol is drawn.

    Signals:
        changed: The drawing is different.
        selected: Other items are selected.
        tool_changed: The name of the tool in use.
    """

    changed = Signal()
    selected = Signal()
    tool_changed = Signal(str)

    def __init__(self, theme: Theme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.history = History(Drawing())
        self.selection: set[int] = set()
        self.tool = SELECT
        self.grid = 5
        self.ask_text: Callable[[], str] = self._ask_text
        self._scale, self._origin = 4.0, QPointF()
        self._has_fitted = False
        self._start: Point | None = None  # where the button went down, on the grid
        self._cursor = Point(0, 0)
        self._corners: list[Point] = []  # of a line in progress
        self._handle: tuple[int, int] | None = None  # item and point being dragged
        self._is_moving = False
        self._band: tuple[QPointF, QPointF] | None = None
        self._pan: QPointF | None = None
        self.setMinimumSize(420, 320)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # -- contents ------------------------------------------------------------------- #

    @property
    def drawing(self) -> Drawing:
        """What is drawn."""
        return self.history.present

    def show_drawing(self, drawing: Drawing) -> None:
        """Start with another drawing."""
        self.history = History(drawing)
        self.selection.clear()
        self.cancel()
        self.fit()
        self._tell()

    def change(self, drawing: Drawing, selection: Sequence[int] | None = None) -> None:
        """Take over a changed drawing, as one step to undo."""
        self.history.push(drawing)
        if selection is not None:
            self.selection = set(selection)
        self.selection = {index for index in self.selection if index < len(drawing)}
        self._tell()

    def _tell(self) -> None:
        self.update()
        self.changed.emit()
        self.selected.emit()

    def undo(self) -> None:
        """Take back the last step."""
        self.cancel()
        self.history.undo()
        self.selection.clear()
        self._tell()

    def redo(self) -> None:
        """Take the step again."""
        self.cancel()
        self.history.redo()
        self.selection.clear()
        self._tell()

    def select(self, indexes: Sequence[int]) -> None:
        """Select items by index."""
        self.selection = set(indexes)
        self.update()
        self.selected.emit()

    def delete_selection(self) -> None:
        """Remove what is selected."""
        if self.selection:
            self.change(self.drawing.without(self.selection), [])

    def turn(self, mirrored: bool = False) -> None:
        """Rotate what is selected, or everything, a quarter turn; or mirror it."""
        chosen = self.selection or set(range(len(self.drawing)))
        if not chosen:
            return
        box = Rect.around([point for index in chosen for point in self.drawing.points(index)])
        center = Point((box.left + box.right) // 2, (box.top + box.bottom) // 2).snapped()
        orientation = Orientation(mirrored=True) if mirrored else Orientation().rotated()
        self.change(self.drawing.turned(chosen, orientation, center))

    def set_tool(self, name: str) -> None:
        """Choose what the mouse does."""
        self.cancel()
        self.tool = name
        self.setCursor(Qt.CursorShape.ArrowCursor if name == SELECT else Qt.CursorShape.CrossCursor)
        self.tool_changed.emit(name)

    def cancel(self) -> None:
        """Forget what was begun."""
        self._start = self._handle = self._band = None
        self._corners.clear()
        self._is_moving = False
        self.update()

    # -- view ------------------------------------------------------------------------- #

    def fit(self) -> None:
        """Show everything."""
        bounds = self.drawing.bounds()
        area = QRectF(-60, -60, 120, 120)
        if bounds is not None:
            area = area.united(QRectF(bounds.left - 30, bounds.top - 30, bounds.width + 60, bounds.height + 60))
        self._scale = min(self.width() / area.width(), self.height() / area.height(), 8.0)
        self._origin = QPointF(self.width() / 2, self.height() / 2) - area.center() * self._scale
        self.update()

    def resizeEvent(self, event: object) -> None:
        self.fit()

    def to_widget(self, point: Point) -> QPointF:
        """Return where a point of the drawing is in the window."""
        return self._origin + QPointF(point.x, point.y) * self._scale

    def _to_drawing(self, place: QPointF) -> QPointF:
        return (place - self._origin) / self._scale

    def _snapped(self, place: QPointF, grid: int = 0) -> Point:
        grid = grid or (GRID if self.tool == PIN else self.grid)
        at = self._to_drawing(place)
        return Point(round(at.x() / grid) * grid, round(at.y() / grid) * grid)

    def wheelEvent(self, event: QWheelEvent) -> None:
        factor = min(max(self._scale * 1.0015 ** event.angleDelta().y(), 0.5), 40.0) / self._scale
        self._origin = event.position() + (self._origin - event.position()) * factor
        self._scale *= factor
        self.update()

    # -- mouse and keys ------------------------------------------------------------------ #

    def _handle_at(self, place: QPointF) -> tuple[int, int] | None:
        """Return the point of the selected item under the mouse."""
        if len(self.selection) == 1:
            index = next(iter(self.selection))
            points = self.drawing.points(index)
            if len(points) > 1:
                near = min(range(len(points)), key=lambda number: (self.to_widget(points[number]) - place).manhattanLength())
                if (self.to_widget(points[near]) - place).manhattanLength() <= 1.5 * _REACH:
                    return index, near
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()
        place = event.position()
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan = place
        elif event.button() == Qt.MouseButton.RightButton:
            self._end_line()
        elif event.button() == Qt.MouseButton.LeftButton:
            self._cursor = self._snapped(place)
            if self.tool == SELECT:
                self._press_select(place, bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier))
            elif self.tool == LINE:
                if self._cursor not in self._corners[-1:]:
                    self._corners.append(self._cursor)
            elif self.tool == TEXT:
                at = self._cursor
                if text := self.ask_text().strip():
                    self._add(Graphic(GraphicKind.TEXT, (at,), text))
            else:
                self._start = self._cursor
        self.update()

    def _press_select(self, place: QPointF, adds: bool) -> None:
        self._handle = self._handle_at(place)
        at = self._to_drawing(place)
        self._start = self._snapped(place, 1)
        if self._handle is not None:
            return
        found = self.drawing.nearest(at.x(), at.y(), _REACH / self._scale)
        if found is None:
            self._band = place, place
            self.select(sorted(self.selection) if adds else [])
        elif adds:
            self.select(sorted(self.selection ^ {found}))
        else:
            if found not in self.selection:
                self.select([found])
            self._is_moving = True

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        place = event.position()
        if self._pan is not None:
            self._origin += place - self._pan
            self._pan = place
        self._cursor = self._snapped(place, 1 if self.tool == SELECT else 0)
        if self._band is not None:
            self._band = self._band[0], place
        self.update()

    def _dragged(self) -> Drawing:
        """Return the drawing as it would be if the button were released now."""
        if self._start is None:
            return self.drawing
        has_pins = any(map(self.drawing.is_pin, self.selection))
        if self._handle is not None:
            return self.drawing.with_point(*self._handle, self._cursor.snapped(self.grid))
        if self._is_moving:
            return self.drawing.moved(self.selection, (self._cursor - self._start).snapped(GRID if has_pins else self.grid))
        return self.drawing

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan = None
            return
        if event.button() != Qt.MouseButton.LeftButton or self._start is None:
            return
        if self.tool == SELECT:
            changed = self._dragged()
            if self._band is not None:
                a, b = (self._to_drawing(corner) for corner in self._band)
                corners = [Point(math.floor(min(a.x(), b.x())), math.floor(min(a.y(), b.y()))),
                           Point(math.ceil(max(a.x(), b.x())), math.ceil(max(a.y(), b.y())))]  # fmt: skip
                self.select(sorted(self.selection | set(self.drawing.inside(Rect.around(corners)))))
            self.cancel()
            if changed != self.drawing:
                self.change(changed)
            return
        start, end = self._start, self._cursor
        self.cancel()
        if self.tool == PIN:
            drawing = self.drawing
            if start != end:
                drawing = drawing.with_graphic(Graphic(GraphicKind.POLYLINE, (start, end)))
            drawing = drawing.with_pin(start)
            self.change(drawing, [len(drawing) - 1])
        elif (shape := self._shape(start, end)) is not None:
            self._add(shape)

    def _shape(self, start: Point, end: Point) -> Graphic | None:
        if start == end or (self.tool in (RECTANGLE, CIRCLE) and (start.x == end.x or start.y == end.y)):
            return None
        if self.tool == ARC:
            return half_circle(start, end)
        return Graphic(GraphicKind.RECTANGLE if self.tool == RECTANGLE else GraphicKind.ELLIPSE, (start, end))

    def _add(self, graphic: Graphic) -> None:
        drawing = self.drawing.with_graphic(graphic)
        self.change(drawing, [len(drawing.graphics) - 1])

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self.tool == LINE:
            self._end_line()
        elif self.tool != SELECT:
            self.mousePressEvent(event)

    def _end_line(self) -> None:
        corners = tuple(self._corners)
        self.cancel()
        if len(corners) > 1:
            self._add(Graphic(GraphicKind.POLYLINE, corners))

    def _ask_text(self) -> str:
        text, accepted = QInputDialog.getText(self, "Text", "Text on the symbol")
        return text if accepted else ""

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        steps = {Qt.Key.Key_Left: Point(-1, 0), Qt.Key.Key_Right: Point(1, 0), Qt.Key.Key_Up: Point(0, -1), Qt.Key.Key_Down: Point(0, 1)}
        plain = event.modifiers() == Qt.KeyboardModifier.NoModifier
        tool = next((name for name, (letter, _) in TOOLS.items() if plain and event.text().upper() == letter), None)
        if event.matches(QKeySequence.StandardKey.Undo):
            self.undo()
        elif event.matches(QKeySequence.StandardKey.Redo) or (key == Qt.Key.Key_Z and not plain):
            self.redo()
        elif event.matches(QKeySequence.StandardKey.SelectAll):
            self.select(range(len(self.drawing)))
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selection()
        elif key == Qt.Key.Key_Escape and (self._corners or self._start is not None or self.tool != SELECT):
            if self._corners or self._start is not None:
                self.cancel()
            else:
                self.set_tool(SELECT)
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._corners:
            self._end_line()
        elif key == Qt.Key.Key_R:
            self.turn()
        elif key == Qt.Key.Key_E:
            self.turn(mirrored=True)
        elif (step := steps.get(Qt.Key(key))) is not None and self.selection:
            size = GRID if any(map(self.drawing.is_pin, self.selection)) else self.grid
            self.change(self.drawing.moved(self.selection, Point(step.x * size, step.y * size)))
        elif tool is not None:
            self.set_tool(tool)
        else:
            super().keyPressEvent(event)

    # -- drawing ----------------------------------------------------------------------------- #

    def paintEvent(self, event: QPaintEvent) -> None:
        theme, drawing = self._theme, self._dragged()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), theme.color("canvas"))
        self._paint_grid(painter)
        if (shape := self._in_progress()) is not None:
            drawing = drawing.with_graphic(shape)
        painter.save()
        painter.translate(self._origin)
        painter.scale(self._scale, self._scale)
        symbol = replace(drawing, pins=()).symbol("drawing", "", "")
        SymbolShape(symbol, Orientation()).paint(painter, QPen(theme.color("symbol"), LINE_WIDTH), theme)
        painter.setPen(QPen(theme.color("selection"), LINE_WIDTH))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for index in self.selection:
            if index < len(drawing.graphics) and drawing.graphics[index].kind is not GraphicKind.TEXT:
                path = QPainterPath()
                first, *rest = outline_of(drawing.graphics[index])
                path.moveTo(*first)
                for point in rest:
                    path.lineTo(*point)
                painter.drawPath(path)
        painter.restore()
        self._paint_pins(painter, drawing)
        self._paint_handles(painter, drawing)
        if self._band is not None:
            painter.setPen(QPen(theme.color("accent"), 1, Qt.PenStyle.DashLine))
            painter.drawRect(QRectF(*self._band).normalized())

    def _in_progress(self) -> Graphic | None:
        if self._corners and self._cursor != self._corners[-1]:
            return Graphic(GraphicKind.POLYLINE, (*self._corners, self._cursor))
        if len(self._corners) > 1:
            return Graphic(GraphicKind.POLYLINE, tuple(self._corners))
        if self._start is None or self.tool == SELECT or self._start == self._cursor:
            return None
        if self.tool == PIN:
            return Graphic(GraphicKind.POLYLINE, (self._start, self._cursor))
        return self._shape(self._start, self._cursor)

    def _paint_grid(self, painter: QPainter) -> None:
        step = self.grid
        while step * self._scale < 8:
            step *= 2
        low, high = self._to_drawing(QPointF(0, 0)), self._to_drawing(QPointF(self.width(), self.height()))
        columns = range(math.floor(low.x() / step), math.ceil(high.x() / step) + 1)
        rows = range(math.floor(low.y() / step), math.ceil(high.y() / step) + 1)
        painter.setPen(QPen(self._theme.color("grid"), 1.4))
        painter.drawPoints([self.to_widget(Point(i * step, j * step)) for i in columns for j in rows])
        painter.setPen(QPen(self._theme.color("border"), 1))
        origin = self._origin
        painter.drawLine(QPointF(origin.x(), 0), QPointF(origin.x(), self.height()))
        painter.drawLine(QPointF(0, origin.y()), QPointF(self.width(), origin.y()))

    def _paint_pins(self, painter: QPainter, drawing: Drawing) -> None:
        painter.setFont(make_font(8, bold=True))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        bounds = drawing.bounds()
        middle = (bounds.left + bounds.right) / 2 if bounds is not None else 0
        for place, pin in enumerate(drawing.pins):
            chosen = drawing.pin_index(place) in self.selection
            painter.setPen(QPen(self._theme.color("selection" if chosen else "accent"), 2))
            at = self.to_widget(pin.position)
            painter.drawEllipse(at, 5, 5)
            is_left = pin.position.x < middle
            box = QRectF(at.x() - 128 if is_left else at.x() + 8, at.y() - 19, 120, 16)
            side = Qt.AlignmentFlag.AlignRight if is_left else Qt.AlignmentFlag.AlignLeft
            painter.drawText(box, side | Qt.AlignmentFlag.AlignVCenter, f"{pin.number}  {pin.name}")

    def _paint_handles(self, painter: QPainter, drawing: Drawing) -> None:
        painter.setPen(QPen(self._theme.color("selection"), 1.4))
        painter.setBrush(self._theme.color("canvas"))
        for index in self.selection:
            if not drawing.is_pin(index):
                for point in drawing.points(index):
                    at = self.to_widget(point)
                    painter.drawRect(QRectF(at.x() - 3.5, at.y() - 3.5, 7, 7))


class SymbolEditor(QDialog):
    """Makes or changes a symbol.

    Args:
        component: A placed part whose symbol is to be changed; a new symbol
            is made if omitted.
        part: An entry of the library to change.
    """

    def __init__(
        self, theme: Theme, parts: Library, component: Component | None = None, part: Part | None = None,
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self.setWindowTitle("Symbol Editor")
        self.resize(1080, 700)
        self._parts = parts
        self._is_filling = False
        self._base: SymbolDef | None = None  # what it was made from
        self.canvas = SymbolCanvas(theme)
        self._create_widgets("Update" if component is not None else "Place")
        self.canvas.changed.connect(self._on_changed)
        self.canvas.selected.connect(self._show_selection)
        self.canvas.tool_changed.connect(lambda name: self.tool_buttons[name].setChecked(True))
        if component is not None:
            self.load(component.symbol, model_text(component), component.symbol.name)
            self.keep_field.setChecked(False)
        elif part is not None:
            self.load(part.symbol_def(), part.text, part.name)
            self.category_field.setText(part.category)
            self.description_field.setText(part.description)
        else:
            self._on_changed()

    def _create_widgets(self, verb: str) -> None:
        self.tool_buttons: dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        tools = QHBoxLayout()
        for name, (letter, tip) in TOOLS.items():
            button = QPushButton(name)
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.setToolTip(f"{tip} ({letter})")
            button.clicked.connect(lambda _on=False, name=name: self.canvas.set_tool(name))
            group.addButton(button)
            tools.addWidget(button)
            self.tool_buttons[name] = button
        self.tool_buttons[SELECT].setChecked(True)
        tools.addStretch(1)
        tools.addWidget(QLabel("Grid"))
        self.grid_field = QComboBox()
        self.grid_field.addItems([str(size) for size in _GRIDS])
        self.grid_field.setCurrentText(str(self.canvas.grid))
        self.grid_field.setToolTip(f"Pins are always placed on the grid of {GRID}")
        self.grid_field.currentTextChanged.connect(self._set_grid)
        tools.addWidget(self.grid_field)

        actions = QHBoxLayout()

        def add(text: str, tip: str, slot: Callable[[], object]) -> QPushButton:
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.setToolTip(tip)
            button.clicked.connect(lambda _on=False: slot())
            actions.addWidget(button)
            return button

        self.start_button = add("Start from", "Copy another symbol", lambda: None)
        menu = QMenu(self.start_button)
        menu.addAction("Empty Drawing", lambda: self.canvas.change(Drawing(), []))
        menu.addAction("Symbol of the Library\u2026", self.choose_symbol)
        menu.addAction("Symbol File\u2026", self.open_file)
        self.start_button.setMenu(menu)
        self.undo_button = add("Undo", "Take back the last change of the drawing (Ctrl+Z)", self.canvas.undo)
        self.redo_button = add("Redo", "Make the change again (Ctrl+Y)", self.canvas.redo)
        add("Rotate", "Rotate the selection, or everything (R)", self.canvas.turn)
        add("Mirror", "Mirror the selection, or everything (E)", lambda: self.canvas.turn(mirrored=True))
        add("Delete", "Delete the selection", self.canvas.delete_selection)
        add("Fit", "Show everything", self.canvas.fit)
        actions.addStretch(1)

        self.item_text = QLineEdit()
        self.item_text.setPlaceholderText("Text")
        self.item_text.editingFinished.connect(self._enter_item_text)
        self.item_filled = QCheckBox("Filled")
        self.item_filled.toggled.connect(self._enter_item_filled)
        actions.addWidget(self.item_text)
        actions.addWidget(self.item_filled)

        self.name_field, self.description_field = QLineEdit("My symbol"), QLineEdit()
        self.category_field = QLineEdit(_OWN_CATEGORY)
        self.letter_field = QComboBox()
        for letter, text in LETTERS.items():
            self.letter_field.addItem(text, letter)
        self.reference_field = QLineEdit("U")
        self.reference_field.setToolTip("What the names of placed parts begin with")
        self.value_field = QLineEdit()
        self.value_field.setToolTip("The value of a new part. With a model of its own, that is the name of the model.")
        form = QFormLayout()
        for title, field in (("Name", self.name_field), ("Description", self.description_field), ("Category", self.category_field),
                             ("SPICE element", self.letter_field), ("Reference", self.reference_field), ("Value", self.value_field)):  # fmt: skip
            form.addRow(title, field)
        for line in (self.name_field, self.description_field, self.category_field, self.reference_field, self.value_field):
            line.textChanged.connect(lambda _text: self._check())
        self.letter_field.currentIndexChanged.connect(lambda _index: self._check())

        self.pin_table = QTableWidget(0, 3)
        self.pin_table.setHorizontalHeaderLabels(["Pin", "Type", "Node of the model"])
        self.pin_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.pin_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.pin_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pin_table.setToolTip("The order is that of the nodes in the netlist")
        self.pin_table.itemChanged.connect(self._enter_pin_name)
        self.pin_table.itemSelectionChanged.connect(self._select_pin)
        self.up_button, self.down_button = QPushButton("Move Up"), QPushButton("Move Down")
        order = QHBoxLayout()
        for button, step in ((self.up_button, -1), (self.down_button, 1)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _on=False, step=step: self.move_pin(step))
            order.addWidget(button)
        order.addStretch(1)

        self.model_field = QPlainTextEdit()
        self.model_field.setFont(make_font(8.5, mono=True))
        self.model_field.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.model_field.setPlaceholderText("Optional: .model NAME TYPE(...)  or  .subckt NAME nodes \u2026 .ends")
        self.model_field.textChanged.connect(self._on_model)
        load, self.generate_button = QPushButton("Load Model\u2026"), QPushButton("Draw from Model")
        self.generate_button.setToolTip("Draw a box with a pin for each node of the .subckt")
        load.setAutoDefault(False)
        self.generate_button.setAutoDefault(False)
        load.clicked.connect(lambda _on=False: self.open_model())
        self.generate_button.clicked.connect(lambda _on=False: self.generate())
        model_bar = QHBoxLayout()
        model_bar.addWidget(QLabel("SPICE model"))
        model_bar.addStretch(1)
        model_bar.addWidget(load)
        model_bar.addWidget(self.generate_button)

        left, right, columns = QVBoxLayout(), QVBoxLayout(), QHBoxLayout()
        left.addLayout(tools)
        left.addWidget(self.canvas, 1)
        left.addLayout(actions)
        right.addLayout(form)
        right.addWidget(self.pin_table, 2)
        right.addLayout(order)
        right.addLayout(model_bar)
        right.addWidget(self.model_field, 2)
        columns.addLayout(left, 5)
        columns.addLayout(right, 3)
        self.problem = QLabel()
        self.problem.setWordWrap(True)
        self.keep_field = QCheckBox("Save in my library")
        self.keep_field.setChecked(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept.setText(verb)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.problem, 1)
        bottom.addWidget(self.keep_field)
        bottom.addWidget(buttons)
        layout = QVBoxLayout(self)
        layout.addLayout(columns, 1)
        layout.addLayout(bottom)

    # -- contents ---------------------------------------------------------------------- #

    def load(self, symbol: SymbolDef, model: str = "", name: str = "") -> None:
        """Start with a copy of a symbol."""
        self._base = symbol
        self._is_filling = True
        self.name_field.setText(name or symbol.name)
        self.description_field.setText(symbol.description)
        self.letter_field.setCurrentIndex(max(0, self.letter_field.findData(symbol.prefix)))
        self.reference_field.setText(symbol.auto_reference_prefix)
        self.value_field.setText(symbol.default_value)
        self.model_field.setPlainText(model)
        self._is_filling = False
        self.canvas.show_drawing(Drawing.of(symbol))

    def choose_symbol(self) -> None:
        """Ask for a symbol of the library and copy it."""
        found = {symbol.description or name: symbol for name, symbol in BUILTIN_SYMBOLS.items() if can_edit(symbol)}
        own = {part.name: part for part in self._parts if self._parts.is_own(part)}
        title, accepted = QInputDialog.getItem(self, "Start from Symbol", "Symbol", [*own, *found], 0, False)
        if not accepted:
            return
        try:
            if title in own:
                self.load(own[title].symbol_def(), own[title].text)
            else:
                self.load(found[title])
        except LibraryError as exc:
            QMessageBox.warning(self, "Symbol Editor", str(exc))

    def open_file(self) -> None:
        """Ask for a symbol of LTspice or QSPICE and copy it."""
        name, _ = QFileDialog.getOpenFileName(self, "Open Symbol", "", _SYMBOL_FILTER)
        if name:
            path = Path(name)
            try:
                symbol = (qspice if path.suffix.lower() == ".qsym" else ltspice).read_symbol(path)
            except (OSError, ModelError, ValueError) as exc:
                QMessageBox.warning(self, "Open Symbol", f"{path.name} cannot be used.\n\n{exc}")
                return
            self.load(symbol)

    def open_model(self) -> None:
        """Ask for a model file and put its text in the field."""
        name, _ = QFileDialog.getOpenFileName(self, "Load Model", "", "Model files (*.lib *.mod *.sub *.cir *.txt *.inc);;All files (*)")
        if name:
            try:
                self.model_field.setPlainText(decode_text(Path(name).read_bytes()))
            except OSError as exc:
                QMessageBox.warning(self, "Load Model", f"{Path(name).name} cannot be read.\n\n{exc}")

    def definition(self) -> Definition | None:
        """Return the model that the symbol stands for: one that fits its pins, or the first."""
        try:
            found = definitions(self.model_field.toPlainText())
        except LibraryError:
            return None
        count = len(self.canvas.drawing.pins)
        return next((item for item in found if item.is_subcircuit and len(item.ports) == count), found[0] if found else None)

    def generate(self) -> None:
        """Draw a box with the nodes of the subcircuit."""
        item = self.definition()
        if item is None or not item.is_subcircuit:
            return
        half = (len(item.ports) + 1) // 2
        symbol = make_box_symbol(item.name, item.ports[:half], item.ports[half:])
        self.canvas.change(Drawing.of(symbol), [])
        self.canvas.fit()
        self.name_field.setText(item.name)

    @property
    def part(self) -> Part:
        """The symbol as an entry of the library."""
        name, text = self.name_field.text().strip(), self.model_field.toPlainText().strip()
        letter = str(self.letter_field.currentData())
        drawn = self.canvas.drawing.symbol(
            name or "symbol", letter, self.reference_field.text().strip(), self.value_field.text().strip()
        )
        base = self._base
        if base is not None and base.prefix == letter and len(base.pins) == len(drawn.pins) and not text:
            drawn = replace(
                drawn, spice_template=base.spice_template, default_params=dict(base.default_params), models=dict(base.models)
            )
        item = self.definition() if text else None
        return Part(
            name, self.category_field.text().strip() or _OWN_CATEGORY, text, model=item.name if item is not None else "",
            description=self.description_field.text().strip(), drawing=symbol_to_dict(drawn),
        )  # fmt: skip

    @property
    def symbol(self) -> SymbolDef:
        """The symbol to place."""
        return self.part.symbol_def()

    @property
    def keeps(self) -> bool:
        """Whether it should go into the user's library."""
        return self.keep_field.isChecked()

    # -- the drawing and the fields --------------------------------------------------------- #

    def _set_grid(self, text: str) -> None:
        self.canvas.grid = int(text)
        self.canvas.update()

    def _on_model(self) -> None:
        item = self.definition()
        self.generate_button.setEnabled(item is not None and item.is_subcircuit)
        if item is not None and not self._is_filling:
            base = BUILTIN_SYMBOLS.get(item.family)
            letter = "X" if item.is_subcircuit else base.prefix if base is not None else ""
            if (index := self.letter_field.findData(letter)) >= 0:
                self.letter_field.setCurrentIndex(index)
            self.value_field.setText(item.name)
        self._show_pins()
        self._check()

    def _on_changed(self) -> None:
        self.undo_button.setEnabled(self.canvas.history.can_undo)
        self.redo_button.setEnabled(self.canvas.history.can_redo)
        self._show_pins()
        self.generate_button.setEnabled((item := self.definition()) is not None and item.is_subcircuit)
        self._check()

    def _show_pins(self) -> None:
        item, pins = self.definition(), self.canvas.drawing.pins
        nodes = item.ports if item is not None and item.is_subcircuit else ()
        self.pin_table.blockSignals(True)
        self.pin_table.setRowCount(len(pins))
        for row, pin in enumerate(pins):
            self.pin_table.setItem(row, 0, QTableWidgetItem(pin.name))
            node = QTableWidgetItem(nodes[row] if row < len(nodes) else "")
            node.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.pin_table.setItem(row, 2, node)
            kind = self.pin_table.cellWidget(row, 1)
            if not isinstance(kind, QComboBox):
                kind = QComboBox()
                kind.addItems([item.value.capitalize() for item in PIN_TYPES])
                kind.activated.connect(lambda index, row=row: self._change_pin(row, lambda pin: replace(pin, type=PIN_TYPES[index])))
                self.pin_table.setCellWidget(row, 1, kind)
            kind.setCurrentIndex(PIN_TYPES.index(pin.type))
        self.pin_table.blockSignals(False)

    def _change_pin(self, row: int, change: Callable[[Pin], Pin]) -> None:
        drawing = self.canvas.drawing
        self.canvas.change(drawing.with_item(drawing.pin_index(row), change(drawing.pins[row])))

    def _enter_pin_name(self, item: QTableWidgetItem) -> None:
        if item.column() == 0:
            self._change_pin(item.row(), lambda pin: replace(pin, name="".join(item.text().split())))

    def _select_pin(self) -> None:
        row = self.pin_table.currentRow()
        if 0 <= row < len(self.canvas.drawing.pins) and self.pin_table.selectedItems():
            index = self.canvas.drawing.pin_index(row)
            if self.canvas.selection != {index}:
                self.canvas.select([index])

    def move_pin(self, step: int) -> None:
        """Move the chosen pin up or down in the order of the nodes."""
        row, count = self.pin_table.currentRow(), len(self.canvas.drawing.pins)
        if 0 <= row < count and 0 <= row + step < count:
            order = list(range(count))
            order[row], order[row + step] = order[row + step], order[row]
            drawing = self.canvas.drawing.with_pin_order(order)
            self.canvas.change(drawing, [drawing.pin_index(row + step)])

    def _show_selection(self) -> None:
        drawing, chosen = self.canvas.drawing, self.canvas.selection
        index = next(iter(chosen)) if len(chosen) == 1 else None
        graphic = drawing.graphics[index] if index is not None and not drawing.is_pin(index) else None
        is_text = graphic is not None and graphic.kind is GraphicKind.TEXT
        self.item_text.setVisible(is_text)
        self.item_filled.setVisible(graphic is not None and not is_text)
        self.item_text.setText(graphic.text if graphic is not None else "")
        self.item_filled.blockSignals(True)
        self.item_filled.setChecked(graphic is not None and graphic.filled)
        self.item_filled.blockSignals(False)
        self.pin_table.blockSignals(True)
        if index is not None and drawing.is_pin(index):
            self.pin_table.selectRow(index - len(drawing.graphics))
        else:
            self.pin_table.clearSelection()
        self.pin_table.blockSignals(False)

    def _change_graphic(self, change: Callable[[Graphic], Graphic]) -> None:
        drawing, chosen = self.canvas.drawing, self.canvas.selection
        if len(chosen) == 1 and not drawing.is_pin(index := next(iter(chosen))):
            self.canvas.change(drawing.with_item(index, change(drawing.graphics[index])))

    def _enter_item_text(self) -> None:
        text = self.item_text.text().strip()
        if text and self.item_text.isVisible():
            self._change_graphic(lambda graphic: replace(graphic, text=text))

    def _enter_item_filled(self, on: bool) -> None:
        self._change_graphic(lambda graphic: replace(graphic, filled=on))

    def _check(self) -> None:
        if self._is_filling:
            return
        problems = self.canvas.drawing.problems()
        if not self.name_field.text().strip():
            problems.append("The symbol needs a name.")
        if not problems:
            try:
                definitions(self.model_field.toPlainText())
                self.part.symbol_def()
            except (ModelError, ValueError) as exc:
                problems.append(str(exc))
        self.problem.setText(problems[0] if problems else "")
        self._accept.setEnabled(not problems)
