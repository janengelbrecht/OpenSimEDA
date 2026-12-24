"""Tests of editing on the sheet itself: texts, suggestions, keys, wires from pins, buses and nets."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QInputDialog, QMenu

from core import editing, texts
from core.completion import Names, TextRole, complete
from core.models import NetlistError, NetlistGenerator, Orientation, Point, PortDirection, Project, Rotation, Schematic, TextKind, bus_members
from core.router import Router, part_within
from core.symbols import BUILTIN_SYMBOLS as S
from core.symbols import make_box_symbol
from core.models import Rect, SymbolKind
from io_parsers.formats import FORMATS, export_file, import_file
from tests.gl_probe import large_sheet
from tests.test_models import divider
from tests.test_ui import LEFT, at, click, drag, fill, part, settings, view_of, window  # noqa: F401
from ui.dialogs import LabelDialog, TextDialog
from ui.main_window import MainWindow
from ui.shortcuts import ShortcutDialog
from ui.view import SchematicView

Key = Qt.Key
P = Point


def double_click(view: SchematicView, place: QPointF) -> None:
    QTest.mouseMove(view.viewport(), view.mapFromScene(place))
    QTest.mouseDClick(view.viewport(), LEFT, pos=view.mapFromScene(place))


def text_place(view: SchematicView, reference: str, name: str) -> QPointF:
    item = view.schematic.item_for(part(view, reference).id)
    area = item.texts[item.text_names.index(name)][0]  # type: ignore[attr-defined]
    return item.pos() + area.center()


# -- texts on the sheet ------------------------------------------------------------------ #


def test_a_value_is_edited_where_it_stands(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, divider())
    double_click(view, text_place(view, "R1", "value"))
    assert view.editor is not None and view.editor.toPlainText() == part(view, "R1").value
    QTest.keyClicks(view.editor, "4k7")
    QTest.keyClick(view.editor, Key.Key_Return)
    assert view.editor is None and part(view, "R1").value == "4k7"
    window.undo_action.trigger()
    assert part(view, "R1").value != "4k7"

    double_click(view, text_place(view, "R1", "reference"))
    assert view.editor is not None
    QTest.keyClicks(view.editor, "R2")
    QTest.keyClick(view.editor, Key.Key_Return)
    assert part(view, "R1"), "R2 is taken"
    double_click(view, text_place(view, "R1", "value"))
    assert view.editor is not None
    QTest.keyClicks(view.editor, "9k")
    QTest.keyClick(view.editor, Key.Key_Escape)
    assert view.editor is None and part(view, "R1").value != "9k"


def test_directives_and_labels_are_edited_where_they_stand(window: MainWindow) -> None:  # noqa: F811
    sheet = divider()
    note = sheet.add_text(".tran 1u 5m", P(-100, 150))
    view = fill(window, sheet)
    double_click(view, QPointF(-90, 156))
    editor = view.editor
    assert editor is not None and editor.role is TextRole.DIRECTIVE
    editor.setPlainText(".op")
    editor.moveCursor(editor.textCursor().MoveOperation.End)
    QTest.keyClick(editor, Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClicks(editor, ".tr")
    assert editor.suggestions == [".tran"]
    QTest.keyClick(editor, Key.Key_Tab)
    QTest.keyClicks(editor, "1u 1m")
    QTest.keyClick(editor, Key.Key_Return)
    assert view.schematic.sheet.texts[note.id].text == ".op\n.tran 1u 1m"

    label = next(iter(view.schematic.sheet.labels.values()))
    view.schematic.select([label.id])
    window.edit_value_action.trigger()
    assert view.editor is not None and view.editor.toPlainText() == label.name
    view.editor.setPlainText("")
    view.zoom_by(1.1)  # takes the text over, but it is empty
    assert view.editor is None and view.schematic.sheet.labels[label.id].name == label.name


def test_the_text_dialog_suggests_too(window: MainWindow) -> None:  # noqa: F811
    dialog = TextDialog(window, window.theme, Names(nets=["out"]))
    dialog.show()
    QTest.keyClicks(dialog.text_field, ".me")
    assert dialog.text_field.suggestions == [".meas"]
    QTest.keyClick(dialog.text_field, Key.Key_Escape)
    assert dialog.isVisible() and not dialog.text_field.suggestions
    dialog.type_field.setCurrentIndex(1)
    QTest.keyClicks(dialog.text_field, "a")
    assert not dialog.text_field.suggestions, "a comment is free text"
    dialog.close()


NAMES = Names(["out", "in"], ["R1", "V1"], ["Rload"], {"BC547": "NPN", "1N4148": "D", "TL072": "SUBCKT"})


@pytest.mark.parametrize("before,role,prefix,length,words", [
    (".tr", TextRole.DIRECTIVE, "", 3, [".tran"]),
    (".tran 1u 5m\n.a", TextRole.DIRECTIVE, "", 2, [".ac"]),
    (".meas tran x FIND V(o", TextRole.DIRECTIVE, "", 1, ["out"]),
    (".meas tran x FIND I(", TextRole.DIRECTIVE, "", 0, ["R1", "V1"]),
    (".ac d", TextRole.DIRECTIVE, "", 1, ["dec"]),
    (".step param ", TextRole.DIRECTIVE, "", 0, ["Rload"]),
    (".dc V", TextRole.DIRECTIVE, "", 1, ["V1"]),
    (".model x NP", TextRole.DIRECTIVE, "", 2, ["NPN"]),
    ("* .tr", TextRole.DIRECTIVE, "", 2, []),
    ("bc", TextRole.VALUE, "Q", 2, ["BC547"]),
    ("bc", TextRole.VALUE, "D", 2, []),
    ("tl", TextRole.VALUE, "X", 2, ["TL072"]),
    ("si", TextRole.VALUE, "V", 2, ["SINE("]),
    ("{rl", TextRole.VALUE, "R", 2, ["Rload"]),
    ("1k", TextRole.VALUE, "R", 2, []),
    ("o", TextRole.NET, "", 1, ["out"]),
    ("o", TextRole.PLAIN, "", 0, []),
])  # fmt: skip
def test_suggestions(before: str, role: TextRole, prefix: str, length: int, words: list[str]) -> None:
    assert complete(before, role, NAMES, prefix) == (length, words)


def test_names_are_collected_from_the_sheet() -> None:
    sheet = divider()
    sheet.add_text(".param Rx=1k Cy = 2n\n.model fast D(IS=1f)\n.subckt amp a b\n.ends", P(0, 200))
    sheet.add_label("D[0..1]", P(500, 500))
    names = Names.of(sheet)
    assert names.parameters == ["Rx", "Cy"] and names.models["fast"] == "D" and names.models["amp"] == "SUBCKT"
    assert {"out", "D0", "D1"} <= set(names.nets) and "R1" in names.references


# -- where texts stand ---------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["resistor", "npn", "nmos", "opamp", "voltage", "diode", "potentiometer"])
@pytest.mark.parametrize("turn", range(8))
def test_texts_never_lie_on_the_symbol_or_a_pin(name: str, turn: int) -> None:
    sheet = Schematic("s")
    component = sheet.place(S[name], P(0, 0), orientation=Orientation(Rotation(turn % 4), turn > 3))
    boxes = texts.boxes(component)
    assert len(boxes) == len(texts.texts(component)) > 0
    body = component.bounds()
    for box in boxes:
        assert box.left >= body.right or box.right <= body.left or box.top >= body.bottom or box.bottom <= body.top
        for _, pin in component.pin_positions():
            assert not (box.left < pin.x < box.right and (pin.y == body.top and box.bottom <= pin.y or pin.y == body.bottom and box.top >= pin.y))


def test_the_user_chooses_what_is_written_on_the_sheet(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, divider())
    component = part(view, "R1")
    view.schematic.update_item(component.id, "p", lambda item: item.params.update(tc1="1m"))
    view.schematic.select([component.id])
    menu = QMenu()
    window._add_text_choices(menu, view.schematic)
    entries = {action.text(): action for action in menu.actions()[0].menu().actions()}  # type: ignore[attr-defined]
    assert list(entries) == ["Reference", "Value", "tc1"] and [a.isChecked() for a in entries.values()] == [True, True, False]
    entries["tc1"].trigger()
    assert texts.texts(part(view, "R1"))[-1] == ("tc1", "tc1=1m")
    texts.show(part(view, "R1"), "value", False)
    assert texts.shown(part(view, "R1")) == ["reference", "tc1"]
    texts.show(part(view, "R1"), "value", True)
    texts.show(part(view, "R1"), "tc1", False)
    assert texts.SHOWN not in part(view, "R1").attributes


def test_routes_go_around_texts() -> None:
    sheet = Schematic("s")
    sheet.place(S["resistor"], P(0, 0), value="a long value")
    path = Router(sheet).route(P(60, -100), P(60, 100))
    assert path is not None and len(path) > 2


# -- keys ------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("key,name", [("R", "resistor"), ("C", "capacitor"), ("L", "inductor"), ("D", "diode"), ("G", "ground")])
def test_one_key_places_a_part(window: MainWindow, key: str, name: str) -> None:  # noqa: F811
    view = view_of(window)
    view.setFocus()
    QTest.keyClick(view.viewport(), key)  # type: ignore[call-overload]
    assert view.schematic.tool.name == "place"
    click(view, 0, 0)
    placed = next(iter(view.schematic.sheet.components.values()))
    assert placed.symbol == S[name]


def test_keys_mean_something_else_in_the_graph(window: MainWindow) -> None:  # noqa: F811
    view = view_of(window)
    window._docks[4].raise_()
    window.waveforms.tree.setFocus()
    QTest.keyClick(window.waveforms.tree, "C")  # type: ignore[call-overload]
    assert window.waveforms.cursor_box.isChecked() and view.schematic.tool.name == "select"
    QTest.keyClicks(window.waveforms.expression_field, "rc")
    assert window.waveforms.expression_field.text() == "rc" and window.waveforms.cursor_box.isChecked()


def test_space_turns_the_part_being_placed(window: MainWindow) -> None:  # noqa: F811
    view = view_of(window)
    window.place_symbol("resistor")
    QTest.mouseMove(view.viewport(), at(view, 10, 0))
    view.schematic.tool.move(QPointF(0, 0))
    QTest.keyClick(view, Key.Key_Space)
    click(view, 0, 0)
    assert part(view, "R1").orientation.rotation is Rotation.R90


def test_keys_can_be_changed_and_are_remembered(window: MainWindow, settings: object) -> None:  # noqa: F811
    dialog = ShortcutDialog(window.shortcuts, window)
    names = [dialog._text(line, 0) for line in range(dialog.table.rowCount())]
    assert {"Wire", "Run", "Undo", "Resistor", "Graph: Cursors"} <= set(names) and len(names) == len(set(names))
    dialog.table.selectRow(names.index("Wire"))
    dialog.set_key(QKeySequence("R"))
    assert window.wire_action.shortcut() == QKeySequence("R") and "Resistor" in dialog.note.text()
    assert window.shortcuts.commands["Resistor"].action.shortcut().isEmpty()
    dialog.table.selectRow(names.index("Capacitor"))
    dialog.set_key(QKeySequence("F"))
    assert window.graph_actions[1].shortcut() == QKeySequence("F"), "the graph has keys of its own"
    again = type(window.shortcuts)(window._settings)
    action = window.wire_action
    again.add(action)
    assert action.shortcut() == QKeySequence("R")
    dialog.reset()
    assert window.wire_action.shortcut() == QKeySequence("W") and window.fit_action.shortcut() == QKeySequence("F")
    dialog.filter_field.setText("undo")
    assert [n for line, n in enumerate(names) if not dialog.table.isRowHidden(line)] == ["Undo"]


def test_no_key_is_used_twice(window: MainWindow) -> None:  # noqa: F811
    for name, command in window.shortcuts.commands.items():
        for key in command.action.shortcuts():
            assert not window.shortcuts.user_of(key, name), f"{key.toString()}: {name}"


# -- wires -------------------------------------------------------------------------------------- #


def two_resistors() -> Schematic:
    sheet = Schematic("s")
    sheet.place(S["resistor"], P(0, 0))
    sheet.place(S["resistor"], P(150, 60))
    return sheet


@pytest.mark.parametrize("by_dragging", [False, True])
def test_a_wire_starts_at_a_pin_without_choosing_a_tool(window: MainWindow, by_dragging: bool) -> None:  # noqa: F811
    view = fill(window, two_resistors())
    start, end = part(view, "R1").pin_position(2), part(view, "R2").pin_position(1)
    QTest.mouseMove(view.viewport(), at(view, start.x, start.y))
    assert view.viewport().cursor().shape() is Qt.CursorShape.CrossCursor
    if by_dragging:
        drag(view, (start.x, start.y), (end.x, end.y))
    else:
        click(view, start.x, start.y)
        assert view.schematic.tool.name == "wire"
        click(view, end.x, end.y)
    assert view.schematic.tool.name == "select"
    nets = view.schematic.connectivity
    assert nets.net_of_pin(part(view, "R1").id, 2) is nets.net_of_pin(part(view, "R2").id, 1)
    QTest.mouseMove(view.viewport(), at(view, 75, -60))
    assert view.viewport().cursor().shape() is Qt.CursorShape.ArrowCursor


def test_a_double_click_on_a_pin_draws_nothing(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, two_resistors())
    pin = part(view, "R1").pin_position(2)
    click(view, pin.x, pin.y)
    QTest.mouseDClick(view.viewport(), LEFT, pos=at(view, pin.x, pin.y))
    view.schematic.cancel()
    assert not view.schematic.sheet.wires and view.schematic.tool.name == "select"


def test_ctrl_draws_diagonal_wires(window: MainWindow) -> None:  # noqa: F811
    view = view_of(window)
    window.wire_action.trigger()
    QTest.mouseClick(view.viewport(), LEFT, pos=at(view, 0, 0))
    control = Qt.KeyboardModifier.ControlModifier
    QTest.mouseClick(view.viewport(), LEFT, control, at(view, 50, 30))
    view.schematic.tool.finish()
    (wire,) = view.schematic.sheet.wires.values()
    assert {wire.start, wire.end} == {P(0, 0), P(50, 30)}


def test_the_net_under_the_mouse_is_marked(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, divider())
    wire = next(iter(view.schematic.sheet.wires.values()))
    middle = QPointF((wire.start.x + wire.end.x) / 2, (wire.start.y + wire.end.y) / 2)
    before = view.viewport().grab().toImage()
    QTest.mouseMove(view.viewport(), view.mapFromScene(middle))
    net = view.schematic.connectivity.net_of_wire(wire.id)
    assert view._hovered is net
    window.highlight_action.trigger()
    assert view.highlighted == net.name and view.viewport().grab().toImage() != before
    window.highlight_action.trigger()
    assert not view.highlighted


def test_routes_in_a_part_of_a_large_sheet_are_legal() -> None:
    sheet = large_sheet(400)
    nets = sheet.connectivity()
    chosen = list(sheet.components)[205]
    names = {number: len(nets.net_of_pin(chosen, number).pins) for number in (1, 2)}
    before = {ref.component_id for ref in nets.net_of_pin(chosen, 1).pins}
    assert len(part_within(sheet, Rect(0, 0, 300, 300)).components) < 40
    plan = editing.DragPlan(sheet, [chosen])
    assert all(len(points) >= 2 for points, _ in plan.paths(P(40, 30)) + plan.paths(P(3000, 900)))
    assert editing.move_items(sheet, [chosen], P(50, 20))
    nets = sheet.connectivity()
    assert {number: len(nets.net_of_pin(chosen, number).pins) for number in (1, 2)} == names
    assert {ref.component_id for ref in nets.net_of_pin(chosen, 1).pins} == before


# -- buses ---------------------------------------------------------------------------------------- #


def test_names_of_buses() -> None:
    assert bus_members("D[0..2]") == ["D0", "D1", "D2"] and bus_members("A[2:1]") == ["A2", "A1"]
    assert bus_members("D") == bus_members("D[1]") == bus_members("D[0..99999]") == []


def bus_sheet() -> Schematic:
    """Return a bus along y = 0 with two wires that end on it."""
    sheet = Schematic("s")
    sheet.add_wire(P(0, 0), P(300, 0), is_bus=True)
    sheet.add_label("DATA[0..3]", P(0, 0))
    for x in (100, 200):
        assert editing.draw_wire(sheet, [P(x, 0), P(x, 100)]) == f"DATA{x // 100 - 1}"
    return sheet


def test_wires_on_a_bus_are_named_and_stay_apart() -> None:
    sheet = bus_sheet()
    nets = sheet.connectivity()
    names = {net.name for net in nets.nets}
    assert names == {"DATA0", "DATA1"}, "the bus does not short them"
    (bus,) = nets.buses
    assert bus.name == "DATA[0..3]" and nets.bus_nets(bus) == ["DATA0", "DATA1", "DATA2", "DATA3"]
    assert not sheet.junctions() and nets.bus_at(P(150, 0)) is bus and nets.bus_at(P(150, 5)) is None
    again = Schematic.from_dict(sheet.to_dict())
    assert sum(wire.is_bus for wire in again.wires.values()) == 1
    editing.move_items(again, [next(key for key, wire in again.wires.items() if wire.is_bus)], P(0, -40))
    assert sum(wire.is_bus for wire in again.wires.values()) >= 1
    assert {net.name for net in again.connectivity().nets} == {"DATA0", "DATA1"}


def test_a_bus_without_a_name_is_reported() -> None:
    sheet = Schematic("s")
    sheet.add_wire(P(0, 0), P(100, 0), is_bus=True)
    assert any("no name" in item.message for item in sheet.connectivity().diagnostics)


def bus_project(outside: str = "Q[0..1]") -> Project:
    child = Schematic("child")
    child.add_label("D[0..1]", P(0, 0), PortDirection.INPUT)
    child.add_wire(P(0, 0), P(100, 0), is_bus=True)
    for index in range(2):
        resistor = child.place(S["resistor"], P(index * 100, 200), value=f"{index + 1}k")
        child.add_label(f"D{index}", resistor.pin_position(1))
        child.place(S["ground"], resistor.pin_position(2))
    top = Schematic("top")
    block = top.place(make_box_symbol("child", ["D[0..1]"], [], kind=SymbolKind.BLOCK), P(300, 0), reference="X1")
    block.sheet = "child"
    pin = block.pin_position(1)
    top.add_wire(pin, P(pin.x - 100, pin.y), is_bus=True)
    top.add_label(outside, P(pin.x - 100, pin.y))
    for index in range(2):
        source = top.place(S["voltage"], P(index * 100 - 200, 200), value=str(index + 1))
        top.add_label(f"Q{index}", source.pin_position(1))
        top.place(S["ground"], source.pin_position(2))
    project = Project()
    project.add_sheet(top)
    project.add_sheet(child)
    return project


def test_a_bus_goes_into_a_block() -> None:
    netlist = NetlistGenerator(bus_project()).generate()
    text = netlist.text.casefold()
    assert ".subckt child d0 d1" in text and "x1 q0 q1 child" in text
    assert not [item for item in netlist.diagnostics if "not connected" in item.message]
    with pytest.raises(NetlistError, match="3 nets"):
        NetlistGenerator(bus_project("Q[0..2]")).generate()


def test_open_pins_are_named_after_a_bus(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    view = fill(window, two_resistors())
    view.schematic.select_all()
    monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("A[3..0]", True))
    window.pins_to_bus_action.trigger()
    assert {net.name for net in view.schematic.connectivity.nets} == {"A0", "A1", "A2", "A3"}
    view.schematic.name_open_pins("A")
    assert len(view.schematic.sheet.labels) == 4


def test_a_bus_is_drawn_with_the_mouse(window: MainWindow) -> None:  # noqa: F811
    view = view_of(window)
    QTest.keyClick(view.viewport(), "B")  # type: ignore[call-overload]
    assert view.schematic.tool.name == "bus" and window.bus_action.isChecked()
    click(view, -100, 0)
    QTest.mouseDClick(view.viewport(), LEFT, pos=at(view, 100, 0))
    (wire,) = view.schematic.sheet.wires.values()
    assert wire.is_bus
    view.schematic.set_tool()
    QTest.mouseMove(view.viewport(), at(view, 0, 0))
    assert window.simulation.probe(view.schematic, QPointF(0, 0)) == "bus without a name"
    assert window.simulation.signal_at(view.schematic, QPointF(0, 0)) == ""
    assert view.viewport().grab().toImage().width()


@pytest.mark.parametrize("kind", [item for item in FORMATS if item.export is not None], ids=lambda item: item.name)
def test_other_programs_get_the_circuit_without_buses(kind: object, tmp_path: Path) -> None:
    assert isinstance(kind, type(FORMATS[0]))
    sheet = bus_sheet()
    for x in (100, 200):
        sheet.place(S["resistor"], P(x, 130))
        sheet.place(S["ground"], P(x, 160))
    path = tmp_path / f"bus{kind.suffixes[0]}"
    _, result = export_file(Project.single(sheet), path, kind)
    if kind is not FORMATS[0]:
        assert any("buses were left out" in item.message for item in result.diagnostics)
    assert sum(wire.is_bus for wire in sheet.wires.values()) == 1, "the drawing itself is unchanged"
    found = import_file(path).project.root_sheet
    tops = [found.connectivity().net_of_pin(item.id, 1).name for item in found.components.values() if item.symbol.prefix == "R"]
    assert len(tops) == 2 and len(set(tops)) == 2, "the wires are still apart"


def test_a_label_can_hold_on_all_sheets(window: MainWindow) -> None:  # noqa: F811
    dialog = LabelDialog(window)
    dialog.name_field.setText("VCC")
    dialog.global_box.setChecked(True)
    assert dialog.values == ("$G_VCC", None)
    dialog.type_field.setCurrentIndex(1)
    assert dialog.values == ("VCC", PortDirection.INPUT)
    view = view_of(window)
    view.schematic.start_label("$G_VCC")
    click(view, 0, 0)
    (label,) = view.schematic.sheet.labels.values()
    assert view.schematic.item_for(label.id).caption == "VCC"  # type: ignore[attr-defined]


def test_a_comment_is_plain_text(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("s")
    note = sheet.add_text("one", P(0, 0), TextKind.COMMENT)
    view = fill(window, sheet)
    assert view.edit_text(note.id) and view.editor is not None and view.editor.role is TextRole.PLAIN
    view.editor.setPlainText("one\ntwo")
    view.editor.finish(takes_over=True)
    assert view.schematic.sheet.texts[note.id].text == "one\ntwo"
    assert not view.edit_text("nothing")

def test_the_editor_stays_within_the_view(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("s")
    note = sheet.add_text(".op", P(0, 0))
    view = fill(window, sheet)
    view.centerOn(-view.viewport().width() / 2 / view.zoom, -view.viewport().height() / 2 / view.zoom)  # the text in the corner
    assert view.edit_text(note.id) and view.editor is not None
    view.editor.setPlainText("\n".join([".param some_long_name=1"] * 5))
    assert view.viewport().rect().contains(view.editor.geometry())
    view.editor.finish(takes_over=False)


def test_fit_shows_long_texts(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("s")
    sheet.place(S["resistor"], P(0, 0))
    note = sheet.add_text(".meas tran " + "x" * 120, P(0, 100))
    view = fill(window, sheet)
    view.fit()
    item = view.schematic.item_for(note.id)
    assert item is not None and view.viewport().rect().contains(view.mapFromScene(item.sceneBoundingRect()).boundingRect())
