"""The schematic scene: shows one sheet and lets the user edit it.

Mouse input goes to the active :class:`Tool`. Tools and commands change the
model through :class:`Document`; the scene then updates itself from the model.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from PySide6.QtCore import QMimeData, QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent, QPainterPath, QPen
from PySide6.QtWidgets import QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsSceneMouseEvent

from core import editing
from core.interactive import is_closed, is_operable, toggled, turned, wiper_position
from core.models import (
    GRID,
    Component,
    Connectivity,
    ModelError,
    Net,
    NetLabel,
    Orientation,
    Point,
    PortDirection,
    Schematic,
    SymbolDef,
    TextItem,
    TextKind,
    Wire,
    bus_members,
)
from core.router import Router, direct_path
from ui.document import Document, Item, copy_item
from ui.items import ComponentItem, JunctionLayer, LabelItem, NoteItem, SchematicItem, WireItem, WireLayer
from ui.theme import Theme

CLIPBOARD_FORMAT = "application/x-opensimeda-items"
_PIN_REACH = 4  # how near the mouse must be to a pin
_NO_ROUTE = "No free route was found; check the wiring for unwanted connections."


def make_item(model: Item) -> SchematicItem:
    """Create the graphics item for a model item."""
    if isinstance(model, Component):
        return ComponentItem(model)
    if isinstance(model, Wire):
        return WireItem(model)
    if isinstance(model, NetLabel):
        return LabelItem(model)
    return NoteItem(model)


class SchematicScene(QGraphicsScene):
    """Displays and edits one sheet.

    Signals:
        tool_changed: Name of the active tool.
        message: A hint or warning for the status bar.
        activated: Id of an item that was double-clicked.
        text_activated: Id of a part, and the name of its text that was double-clicked.
        probed: A place that was clicked with the probe.

    While ``is_live``, clicks operate switches and the like instead of moving
    them. The space bar operates the selected ones at any time.
    """

    tool_changed = Signal(str)
    message = Signal(str)
    activated = Signal(str)
    text_activated = Signal(str, str)
    probed = Signal(QPointF)

    def __init__(self, document: Document, sheet_name: str, theme: Theme, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.document = document
        self.sheet_name = sheet_name
        self.theme = theme
        self.grid = GRID
        self.snap_enabled = True
        self.is_live = False
        self.revision = 0
        """Counts the changes to what is shown."""
        self.hidden_wires: set[str] = set()
        """Wires that are shown in another way while something is dragged."""
        self.modifiers = Qt.KeyboardModifier.NoModifier
        """The keys that were held at the latest mouse event."""
        self._items: dict[str, tuple[SchematicItem, Item]] = {}
        self._open_pins: set[tuple[str, int]] = set()
        self._junctions = JunctionLayer()
        self.addItem(self._junctions)
        self._wires = WireLayer()
        self.addItem(self._wires)
        self.selectionChanged.connect(self._wires.selection_changed)
        self.preview = QGraphicsPathItem()
        self.preview.setZValue(4)
        self.addItem(self.preview)
        # A fixed, practically endless canvas; it never jumps as parts move.
        self.setSceneRect(-50_000, -50_000, 100_000, 100_000)
        self.setItemIndexMethod(QGraphicsScene.ItemIndexMethod.BspTreeIndex)
        self.connectivity: Connectivity = self.sheet.connectivity()
        self._tool: Tool = SelectTool(self)
        self.set_theme(theme)
        document.sheet_changed.connect(self._on_sheet_changed)
        document.component_tuned.connect(self._on_tuned)
        self.refresh()

    @property
    def sheet(self) -> Schematic:
        """The displayed sheet."""
        return self.document.project.sheets[self.sheet_name]

    # -- display ---------------------------------------------------------------- #

    def _on_sheet_changed(self, name: str) -> None:
        if name == self.sheet_name:
            self.refresh()

    def _on_tuned(self, name: str, component_id: str, _electrical: bool) -> None:
        if name == self.sheet_name and component_id in self._items:
            self._update_graphic(component_id, self.sheet.components[component_id])

    def _update_graphic(self, item_id: str, model: Item) -> None:
        """Create the graphics of an item, or replace them after a change."""
        self.revision += 1
        present = self._items.get(item_id)
        snapshot = copy_item(model)
        graphic = make_item(snapshot)
        self._items[item_id] = (graphic, snapshot)
        self.addItem(graphic)
        if present is not None:
            graphic.setSelected(present[0].isSelected())
            if isinstance(graphic, ComponentItem) and isinstance(present[0], ComponentItem):
                graphic.levels = present[0].levels
            self.removeItem(present[0])

    def refresh(self) -> None:
        """Bring the graphics in line with the model."""
        self.hidden_wires = set()
        sheet = self.sheet
        models: dict[str, Item] = {**sheet.components, **sheet.wires, **sheet.labels, **sheet.texts}
        for item_id in [key for key in self._items if key not in models]:
            self.removeItem(self._items.pop(item_id)[0])
        for item_id, model in models.items():
            present = self._items.get(item_id)
            if present is not None and present[1] == model:
                present[0].setPos(present[0].origin.x, present[0].origin.y)
                continue
            self._update_graphic(item_id, model)
        self._wires.set_wires([item for item, _ in self._items.values() if isinstance(item, WireItem)])
        self.connectivity = sheet.connectivity()
        self._junctions.set_points(sheet.junctions())
        self._open_pins = {
            (ref.component_id, ref.pin_number)
            for net in self.connectivity.nets
            if len(net.pins) == 1 and not net.label_ids and not net.is_ground
            for ref in net.pins
        }
        self.preview.setPath(QPainterPath())
        self.revision += 1
        self._tool.sheet_changed()
        self.update()

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self.theme = theme
        self.setBackgroundBrush(theme.color("canvas"))
        self.preview.setPen(QPen(theme.color("selection"), 1.4, Qt.PenStyle.DashLine))
        self.update()

    def item_for(self, item_id: str) -> SchematicItem:
        """Return the graphics item of a model item."""
        return self._items[item_id][0]

    @property
    def junction_points(self) -> set[Point]:
        """The junction dots as shown."""
        return {Point(round(p.x()), round(p.y())) for p in self._junctions.points}

    def is_open_pin(self, component_id: str, pin_number: int) -> bool:
        return (component_id, pin_number) in self._open_pins

    @property
    def part_items(self) -> list[SchematicItem]:
        """The graphics of everything in the model."""
        return [item for item, _ in self._items.values()]

    @property
    def junction_items(self) -> list[QPointF]:
        """Where there are junction dots."""
        return self._junctions.points

    @property
    def open_pins(self) -> list[Point]:
        """Where there are pins without a connection."""
        parts = self.sheet.components
        return [parts[key].pin_position(number) for key, number in self._open_pins if key in parts]

    @property
    def passing_items(self) -> list[QGraphicsItem]:
        """What is shown but not in the model: the part being placed, and the wire being drawn."""
        ghost = self._tool.ghost
        return [self.preview] if ghost is None else [self.preview, ghost]

    @property
    def drag_offset(self) -> Point:
        """How far the selected items have been dragged."""
        for item in self.selectedItems():
            if isinstance(item, SchematicItem):
                return item.drag_offset()
        return Point(0, 0)

    def text_at(self, position: QPointF) -> tuple[str, str] | None:
        """Return the part whose reference, value or parameter is written at a place, and which of them it is."""
        reach = 200  # texts lie outside the shape that takes clicks
        for item in self.items(QRectF(position.x() - reach, position.y() - 60, 2 * reach, 120)):
            if isinstance(item, ComponentItem) and item.item_id in self._items and (name := item.text_at(position)):
                return item.item_id, name
        return None

    def item_at(self, position: QPointF) -> SchematicItem | None:
        """Return the topmost schematic item under a position."""
        for item in self.items(position):
            if isinstance(item, SchematicItem) and item.item_id in self._items:
                return item
        return None

    # -- grid -------------------------------------------------------------------- #

    def snap(self, position: QPointF) -> Point:
        """Return the grid point nearest to a position."""
        point = Point(round(position.x()), round(position.y()))
        return point.snapped(self.grid) if self.snap_enabled else point

    def snap_to_contact(self, position: QPointF) -> Point:
        """Snap to a nearby pin or wire end if there is one, else to the grid.

        Pins of imported parts may lie off the grid.
        """
        x, y = position.x(), position.y()
        best, best_distance = None, 7.0
        for point in self._contacts_near(position, 7):
            distance = max(abs(point.x - x), abs(point.y - y))
            if distance < best_distance:
                best, best_distance = point, distance
        return best if best is not None else self.snap(position)

    def _contacts_near(self, position: QPointF, reach: float, with_wires: bool = True) -> list[Point]:
        found: list[Point] = []
        for item in self.items(QRectF(position.x() - reach, position.y() - reach, 2 * reach, 2 * reach)):
            if isinstance(item, ComponentItem) and item.item_id in self._items:
                found += [at for _, at in item.component.pin_positions()]
            elif with_wires and isinstance(item, WireItem):
                found += [item.wire.start, item.wire.end]
        return found

    def pin_at(self, position: QPointF) -> Point | None:
        """Return the pin under the mouse, from which a wire can be drawn."""
        for at in self._contacts_near(position, _PIN_REACH, with_wires=False):
            if max(abs(at.x - position.x()), abs(at.y - position.y())) <= _PIN_REACH:
                return at
        return None

    def net_at(self, position: QPointF) -> Net | None:
        """Return the net or bus of the wire, label or pin at a place."""
        item = self.item_at(position)
        if isinstance(item, WireItem):
            return self.connectivity.net_of_wire(item.item_id)
        if isinstance(item, LabelItem):
            return self.connectivity.net_of_label(item.item_id)
        if isinstance(item, ComponentItem):
            for pin, at in item.component.pin_positions():
                if max(abs(at.x - position.x()), abs(at.y - position.y())) <= _PIN_REACH:
                    return self.connectivity.net_of_pin(item.item_id, pin.number)
        return None

    def hide_wires(self, ids: set[str]) -> None:
        """Leave out wires until the next change to the sheet."""
        self.hidden_wires = ids
        self._wires.selection_changed()
        self.update()

    def snapped_drag(self, origin: Point, position: QPointF) -> QPointF:
        offset = self.snap(position - QPointF(origin.x, origin.y))
        return QPointF(origin.x + offset.x, origin.y + offset.y)

    # -- selection ------------------------------------------------------------------ #

    @property
    def selected_ids(self) -> list[str]:
        """Ids of the selected items."""
        return [item.item_id for item in self.selectedItems() if isinstance(item, SchematicItem)]

    def select(self, ids: Sequence[str]) -> None:
        """Select exactly these items; unknown ids are ignored."""
        self.clearSelection()
        for item_id in ids:
            if item_id in self._items:
                self._items[item_id][0].setSelected(True)

    def select_all(self) -> None:
        """Select everything."""
        self.select(list(self._items))

    # -- commands --------------------------------------------------------------------- #

    def apply(self, text: str, change: Callable[[Schematic], bool | None]) -> bool:
        """Run an edit as one undo step, reporting problems to the user.

        ``change`` returns False if it had to use a questionable wire route.
        """
        try:
            with self.document.edit(self.sheet_name, text) as sheet:
                clean = change(sheet)
        except (ModelError, ValueError) as exc:
            self.message.emit(str(exc))
            self.refresh()
            return False
        if clean is False:
            self.message.emit(_NO_ROUTE)
        return True

    def move_selection(self, delta: Point, keeps_wires: bool = True) -> None:
        """Move the selected items, with their wires attached or torn off."""
        ids = self.selected_ids
        if ids and delta != Point(0, 0):
            self.apply("Move", lambda sheet: editing.move_items(sheet, ids, delta, keeps_wires))

    def rotate(self) -> None:
        """Rotate the part being placed, or the selection."""
        if not self._tool.rotate() and (ids := self.selected_ids):
            self.apply("Rotate", lambda sheet: editing.rotate_items(sheet, ids))

    def flip(self) -> None:
        """Mirror the part being placed, or the selection."""
        if not self._tool.flip() and (ids := self.selected_ids):
            self.apply("Mirror", lambda sheet: editing.flip_items(sheet, ids))

    def delete_selection(self) -> None:
        """Delete the selected items."""
        if ids := self.selected_ids:
            self.apply("Delete", lambda sheet: editing.delete_items(sheet, ids))

    def copy_selection(self) -> bool:
        """Copy the selection to the clipboard."""
        if not (ids := self.selected_ids):
            return False
        mime = QMimeData()
        mime.setData(CLIPBOARD_FORMAT, json.dumps(editing.copy_items(self.sheet, ids)).encode())
        QGuiApplication.clipboard().setMimeData(mime)
        return True

    def cut_selection(self) -> None:
        """Move the selection to the clipboard."""
        if self.copy_selection():
            self.delete_selection()

    def paste(self, position: QPointF | None = None) -> None:
        """Insert the clipboard with its corner at ``position``, or offset."""
        mime = QGuiApplication.clipboard().mimeData()
        if mime is None or not mime.hasFormat(CLIPBOARD_FORMAT):
            return
        try:
            data = json.loads(bytes(mime.data(CLIPBOARD_FORMAT).data()))
            bounds = Schematic.from_dict(data).bounds()
        except (ValueError, ModelError) as exc:
            self.message.emit(f"The clipboard could not be read: {exc}")
            return
        offset = Point(2 * GRID, 2 * GRID)
        if position is not None and bounds is not None:
            offset = self.snap(position - QPointF(bounds.left, bounds.top)).snapped(GRID)
        self._insert("Paste", data, offset)

    def duplicate_selection(self) -> None:
        """Copy the selection next to itself, without using the clipboard."""
        if ids := self.selected_ids:
            self._insert("Duplicate", editing.copy_items(self.sheet, ids), Point(2 * GRID, 2 * GRID))

    def _insert(self, text: str, data: dict[str, Any], offset: Point) -> None:
        added: list[str] = []
        self.apply(text, lambda sheet: added.extend(editing.paste_items(sheet, data, offset)))
        self.select(added)

    def update_item(self, item_id: str, text: str, change: Callable[[Any], None]) -> bool:
        """Change the attributes of one item as an undo step."""

        def update(sheet: Schematic) -> None:
            tables: tuple[dict[str, Any], ...] = (sheet.components, sheet.wires, sheet.labels, sheet.texts)
            change(next(table[item_id] for table in tables if item_id in table))

        return self.apply(text, update)

    def tune(self, component_id: str, params: dict[str, str]) -> None:
        """Change the setting of a part, as one undo step per series."""
        self.document.tune(self.sheet_name, component_id, params=params)

    def _operate_selection(self, steps: float = 0.0) -> bool:
        """Toggle the selected switches, or turn potentiometers by ``steps`` percent."""
        chosen = [self.sheet.components[key] for key in self.selected_ids if key in self.sheet.components]
        parts = [c for c in chosen if is_operable(c) and (c.symbol.behavior == "potentiometer") == bool(steps)]
        for part in parts:
            self.tune(part.id, turned(part, wiper_position(part) + steps / 100) if steps else toggled(part))
        return bool(parts)

    # -- tools --------------------------------------------------------------------------- #

    @property
    def tool(self) -> Tool:
        """The active tool."""
        return self._tool

    def set_tool(self, tool: Tool | None = None) -> None:
        """Switch tools; None returns to selecting."""
        self._tool.cancel()
        self._tool = tool or SelectTool(self)
        self.preview.setPath(QPainterPath())
        self.tool_changed.emit(self._tool.name)
        self.message.emit(self._tool.hint)

    def start_wire(self) -> None:
        """Draw wires."""
        self.set_tool(WireTool(self))

    def start_bus(self) -> None:
        """Draw buses."""
        self.set_tool(WireTool(self, is_bus=True))

    def start_move(self) -> None:
        """Move the selection without its wires; it follows the mouse until a click."""
        if self.selected_ids:
            self.set_tool(MoveTool(self))
        else:
            self.message.emit("Select what to move first.")

    def name_open_pins(self, bus: str) -> None:
        """Connect the open pins of the selected parts to the nets of a bus, in order."""
        members, ids, count = bus_members(bus), self.selected_ids, 0
        if not members:
            self.message.emit(f"{bus!r} is no name of a bus. Write it like DATA[0..7].")
            return

        def change(sheet: Schematic) -> None:
            nonlocal count
            count = editing.name_open_pins(sheet, ids, members)

        self.apply("Connect to bus", change)
        self.message.emit(f"{count} pins were connected to {bus}." if count else "The selected parts have no open pins.")

    def start_probe(self) -> None:
        """Pick voltages and currents to plot."""
        self.set_tool(ProbeTool(self))

    def start_component(self, symbol: SymbolDef, sheet: str = "") -> None:
        """Place copies of a symbol, or of a block for a child sheet."""
        component = Component.create(symbol, self.sheet.next_reference(symbol.auto_reference_prefix))
        component.sheet = sheet
        self.set_tool(PlaceTool(self, component))

    def start_copy(self, component: Component) -> None:
        """Place copies of a part that has been set up."""
        component.reference = self.sheet.next_reference(component.symbol.auto_reference_prefix)
        self.set_tool(PlaceTool(self, component))

    def start_label(self, name: str, port: PortDirection | None = None) -> None:
        """Place net labels."""
        self.set_tool(PlaceTool(self, NetLabel(name, Point(0, 0), port)))

    def start_text(self, text: str, kind: TextKind) -> None:
        """Place a directive or comment."""
        self.set_tool(PlaceTool(self, TextItem(text, Point(0, 0), kind), repeat=False))

    # -- events ---------------------------------------------------------------------------- #

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        self.modifiers = event.modifiers()
        if event.button() is not Qt.MouseButton.LeftButton or not self._tool.press(event.scenePos()):
            super().mousePressEvent(event)
        else:
            event.accept()  # or the view would start a selection frame, which clears the selection

    def mouseMoveEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        self.modifiers = event.modifiers()
        if not self._tool.move(event.scenePos()):
            super().mouseMoveEvent(event)
            self._tool.dragged()

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        self.modifiers = event.modifiers()
        super().mouseReleaseEvent(event)
        if event.button() is Qt.MouseButton.LeftButton:
            self._tool.release(event.scenePos())

    def mouseDoubleClickEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        if self._tool.double_click(event.scenePos()):
            return
        item = self.item_at(event.scenePos())
        if item is not None and not isinstance(item, WireItem):
            self.activated.emit(item.item_id)
        elif item is None and (found := self.text_at(event.scenePos())) is not None:
            self.text_activated.emit(*found)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        arrows = {
            Qt.Key.Key_Left: Point(-1, 0),
            Qt.Key.Key_Right: Point(1, 0),
            Qt.Key.Key_Up: Point(0, -1),
            Qt.Key.Key_Down: Point(0, 1),
        }
        key = Qt.Key(event.key())
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        turn = {Qt.Key.Key_Left: -1, Qt.Key.Key_Down: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: 1}.get(key, 0)
        if key is Qt.Key.Key_Escape:
            self.cancel()
        elif key is Qt.Key.Key_Space and self._tool.ghost is not None:
            self.rotate()
        elif key is Qt.Key.Key_Space and self._operate_selection():
            event.accept()
        elif turn and self.is_live and self._operate_selection(turn * (10 if shift else 1)):
            event.accept()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._tool.finish()
        elif key in arrows and self.selected_ids:
            step = self.grid if self.snap_enabled else 1
            self.move_selection(Point(arrows[key].x * step, arrows[key].y * step))
        else:
            super().keyPressEvent(event)

    def cancel(self) -> None:
        """Leave the tool, or clear the selection when selecting."""
        if isinstance(self._tool, SelectTool):
            self.clearSelection()
        else:
            self.set_tool()


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #


class Tool:
    """Handles mouse input. The boolean results mean "handled"."""

    name = ""
    hint = ""

    def __init__(self, scene: SchematicScene) -> None:
        self.scene = scene
        self.ghost: SchematicItem | None = None
        """What follows the mouse until it is placed."""

    def press(self, position: QPointF) -> bool:
        """The left button went down."""
        return False

    def move(self, position: QPointF) -> bool:
        """The mouse moved."""
        return False

    def dragged(self) -> None:
        """Qt has moved the selected items along with the mouse."""

    def release(self, position: QPointF) -> None:
        """The left button went up."""

    def double_click(self, position: QPointF) -> bool:
        """The left button was double-clicked."""
        return False

    def rotate(self) -> bool:
        """Rotate what is being placed."""
        return False

    def flip(self) -> bool:
        """Mirror what is being placed."""
        return False

    def finish(self) -> None:
        """Complete what is being drawn."""

    def cancel(self) -> None:
        """Clean up before another tool takes over."""

    def sheet_changed(self) -> None:
        """The model has changed."""


class SelectTool(Tool):
    """Selects and moves items. Qt does the dragging; the drop edits the model."""

    name = "select"

    def __init__(self, scene: SchematicScene) -> None:
        super().__init__(scene)
        self._plan: editing.DragPlan | None = None
        self._shown: Point | None = None  # how far the wires that are shown have been dragged
        self._operated: tuple[Component, float] | None = None  # and the height it was gripped at

    def press(self, position: QPointF) -> bool:
        keys = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.AltModifier
        if not (self.scene.is_live or self.scene.modifiers & keys) and self.scene.pin_at(position) is not None:
            tool = WireTool(self.scene, is_single=True)
            self.scene.set_tool(tool)
            return tool.press(position)
        item = self.scene.item_at(position)
        if not (self.scene.is_live and isinstance(item, ComponentItem) and is_operable(item.component)):
            return False
        part = self.scene.sheet.components[item.item_id]
        self.scene.select([part.id])
        self._operated = part, position.y()
        if part.symbol.behavior != "potentiometer":
            self.scene.tune(part.id, toggled(part))
        return True

    def move(self, position: QPointF) -> bool:
        if self._operated is None:
            return False
        part, height = self._operated
        if part.symbol.behavior == "potentiometer" and position.y() != height:
            # The wiper travels 34 units on the drawing; twice that gives finer control.
            self.scene.tune(part.id, turned(part, wiper_position(part) + (height - position.y()) / 68))
            self._operated = part, position.y()
        return True

    def double_click(self, position: QPointF) -> bool:
        return self.press(position)

    def cancel(self) -> None:
        self._let_go()

    def _let_go(self) -> bool:
        operated, self._operated = self._operated, None
        if operated is None:
            return False
        part = self.scene.sheet.components.get(operated[0].id)
        if part is not None and part.symbol.behavior == "button" and is_closed(part.params):
            self.scene.tune(part.id, toggled(part))
        return True

    def _offset(self) -> Point:
        for item in self.scene.selectedItems():
            if isinstance(item, SchematicItem):
                return item.drag_offset()
        return Point(0, 0)

    def dragged(self) -> None:
        offset = self._offset()
        if offset == Point(0, 0):
            return
        scene = self.scene
        if self._tears:
            if self._plan is not None:
                self._forget_plan()
            return
        if self._plan is None:
            self._plan = editing.DragPlan(scene.sheet, scene.selected_ids)
            scene.hide_wires(self._plan.rerouted | self._plan.carried)
        if offset == self._shown:
            return
        self._shown = offset
        lines = [points for points, _ in self._plan.paths(offset)]
        for key in self._plan.carried:
            wire = scene.sheet.wires[key]
            lines.append([wire.start + offset, wire.end + offset])
        scene.preview.setPath(_path_along(lines))

    @property
    def _tears(self) -> bool:
        """Whether the wires stay behind: with the Alt key."""
        return bool(self.scene.modifiers & Qt.KeyboardModifier.AltModifier)

    def _forget_plan(self) -> None:
        self._plan = self._shown = None
        self.scene.hide_wires(set())
        self.scene.preview.setPath(QPainterPath())

    def release(self, position: QPointF) -> None:
        if self._let_go():
            return
        if self._plan is not None:
            self._forget_plan()
        self.scene.move_selection(self._offset(), keeps_wires=not self._tears)


def _path_along(lines: Sequence[Sequence[Point]]) -> QPainterPath:
    path = QPainterPath()
    for points in lines:
        path.moveTo(points[0].x, points[0].y)
        for point in points[1:]:
            path.lineTo(point.x, point.y)
    return path


class MoveTool(Tool):
    """Moves the selection without its wires, from one click to the next."""

    name = "move"
    hint = "Click where to put it. The wires stay behind. Esc cancels."

    def __init__(self, scene: SchematicScene) -> None:
        super().__init__(scene)
        self._items = [item for item in scene.selectedItems() if isinstance(item, SchematicItem)]
        self._from: QPointF | None = None
        self._is_done = False

    def move(self, position: QPointF) -> bool:
        if self._from is None:
            self._from = position
        for item in self._items:
            item.setPos(QPointF(item.origin.x, item.origin.y) + position - self._from)
        return True

    def press(self, position: QPointF) -> bool:
        self.move(position)
        offset = self._items[0].drag_offset()
        self._is_done = True
        self.scene.set_tool()
        self.scene.move_selection(offset, keeps_wires=False)
        return True

    def double_click(self, position: QPointF) -> bool:
        return True

    def cancel(self) -> None:
        if not self._is_done:
            for item in self._items:
                item.setPos(item.origin.x, item.origin.y)


class ProbeTool(Tool):
    """Picks what to plot."""

    name = "probe"
    hint = "Click a wire to plot its voltage, or a component to plot its current. Esc ends."

    def press(self, position: QPointF) -> bool:
        self.scene.probed.emit(position)
        return True

    def move(self, position: QPointF) -> bool:
        return True

    def double_click(self, position: QPointF) -> bool:
        return True


class WireTool(Tool):
    """Draws wires with automatic routing, or straight ones while Ctrl is held.

    Args:
        is_bus: Draw buses.
        is_single: Go back to selecting after one wire.
    """

    name = "wire"
    hint = "Click to start a wire. Click empty space to fix a corner; end on a pin or wire. Ctrl draws straight. Esc cancels."

    def __init__(self, scene: SchematicScene, is_bus: bool = False, is_single: bool = False) -> None:
        super().__init__(scene)
        self._is_bus, self._is_single = is_bus, is_single
        if is_bus:
            self.name = "bus"
            self.hint = "Click to start a bus, and double-click to end it. Then put a label such as DATA[0..7] on it."
        self._router = Router(scene.sheet, connectivity=scene.connectivity)
        self._pressed: Point | None = None
        self._is_straight = False
        self._fixed: list[Point] = []
        self._clean = True
        self._target: Point | None = None
        self._pending: list[Point] = []

    def _route(self, goal: Point) -> list[Point]:
        if self._is_straight:
            self._clean = True
            return [self._fixed[-1], goal]
        if self._is_bus:
            self._clean = True
            return direct_path(self._fixed[-1], goal)
        path = self._router.route(self._fixed[-1], goal)
        self._clean = path is not None
        return path or direct_path(self._fixed[-1], goal)

    def press(self, position: QPointF) -> bool:
        point = self.scene.snap_to_contact(position)
        self._is_straight = bool(self.scene.modifiers & Qt.KeyboardModifier.ControlModifier)
        self._pressed = None
        if not self._fixed:
            self._fixed = [point]
            self._pressed = point
        elif point == self._fixed[-1]:
            self.finish()
        else:
            self._fixed += self._route(point)[1:]
            if self._ends_at(point):
                self.finish()
        return True

    def _ends_at(self, point: Point) -> bool:
        """Tell whether there is something to connect to."""
        bus = self.scene.connectivity.bus_at(point)
        return bus is not None if self._is_bus else bus is not None or bool(self._router.nets_at(point))

    def release(self, position: QPointF) -> None:
        """Take a wire that was dragged from one place to another."""
        start, self._pressed = self._pressed, None
        if start is not None and self._fixed == [start] and self.scene.snap_to_contact(position) != start:
            self.press(position)
            self.finish()

    def move(self, position: QPointF) -> bool:
        if self._fixed:
            target = self.scene.snap_to_contact(position)
            is_straight = bool(self.scene.modifiers & Qt.KeyboardModifier.ControlModifier)
            if target != self._target or is_straight != self._is_straight:
                self._target, self._is_straight = target, is_straight
                self._pending = self._route(target)
                self._show([*self._fixed, *self._pending[1:]])
        return True

    def double_click(self, position: QPointF) -> bool:
        self.press(position)
        self.finish()
        return True

    def _show(self, points: list[Point]) -> None:
        self.scene.preview.setPath(_path_along([points]))

    def finish(self) -> None:
        points, self._fixed, self._target = self._fixed, [], None
        if len(points) < 2:
            self.scene.preview.setPath(QPainterPath())
        else:
            clean, is_bus, given = self._clean, self._is_bus, ""

            def draw(sheet: Schematic) -> bool:
                nonlocal given
                given = editing.draw_wire(sheet, points, is_bus)
                return clean

            self.scene.apply("Draw bus" if is_bus else "Draw wire", draw)
            if given:
                self.scene.message.emit(f"The wire is {given} of the bus. Double-click the name to change it.")
        if self._is_single and self.scene.tool is self:
            self.scene.set_tool()

    def sheet_changed(self) -> None:
        self._router = Router(self.scene.sheet, connectivity=self.scene.connectivity)
        self._fixed, self._target = [], None


class PlaceTool(Tool):
    """Places a component, label or text that follows the mouse."""

    name = "place"
    hint = "Click to place. Space rotates, E mirrors, Esc ends."

    def __init__(self, scene: SchematicScene, model: Component | NetLabel | TextItem, repeat: bool = True) -> None:
        super().__init__(scene)
        self._model = model
        self._repeat = repeat

    @property
    def model(self) -> Component | NetLabel | TextItem:
        """What will be placed."""
        return self._model

    def _show(self) -> None:
        """Rebuild the ghost at the model's position."""
        self._hide()
        self.ghost = make_item(self._model)
        self.ghost.setOpacity(0.65)
        self.ghost.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.scene.addItem(self.ghost)

    def _hide(self) -> None:
        if self.ghost is not None:
            self.scene.removeItem(self.ghost)
            self.ghost = None

    def move(self, position: QPointF) -> bool:
        is_label = isinstance(self._model, NetLabel)
        point = self.scene.snap_to_contact(position) if is_label else self.scene.snap(position)
        if self.ghost is None or point != self._model.position:
            self._model.position = point
            self._show()
        return True

    def press(self, position: QPointF) -> bool:
        self.move(position)
        model = copy_item(self._model)

        def place(sheet: Schematic) -> None:
            if isinstance(model, Component):
                editing.place_component(sheet, model)
            elif isinstance(model, NetLabel):
                sheet.labels[model.id] = model
            elif isinstance(model, TextItem):
                sheet.texts[model.id] = model

        name = model.reference if isinstance(model, Component) else "text"
        placed = self.scene.apply(f"Place {name}", place)
        if placed and not self._repeat:
            self.scene.set_tool()
        elif placed:
            self._prepare_next()
        return True

    def _prepare_next(self) -> None:
        old = self._model
        if isinstance(old, Component):
            reference = self.scene.sheet.next_reference(old.symbol.auto_reference_prefix)
            component = Component.create(old.symbol, reference, old.position, old.orientation)
            component.sheet, component.value = old.sheet, old.value
            component.params, component.attributes = dict(old.params), dict(old.attributes)
            self._model = component
        elif isinstance(old, NetLabel):
            self._model = NetLabel(old.name, old.position, old.port)
        self._hide()  # until the mouse moves, so the new part can be seen

    def double_click(self, position: QPointF) -> bool:
        return True  # the first click has placed it already

    def _turn(self, change: Callable[[Orientation], Orientation]) -> bool:
        if isinstance(self._model, Component):
            self._model.orientation = change(self._model.orientation)
            self._show()
        return True

    def rotate(self) -> bool:
        return self._turn(lambda orientation: orientation.rotated())

    def flip(self) -> bool:
        return self._turn(lambda orientation: orientation.flipped_horizontally())

    def cancel(self) -> None:
        self._hide()
