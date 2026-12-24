"""Drawing symbols, keeping them in the library, and the editor."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QInputDialog
from pytestqt.qtbot import QtBot

from core.drawing import Drawing, History, half_circle, outline_of
from core.engine.bindings import NgspiceLibrary
from core.library import Library, LibraryError, Part, part_of
from core.models import (
    Component,
    Graphic,
    GraphicKind,
    Netlist,
    NetlistGenerator,
    Orientation,
    PinType,
    Point,
    Project,
    Rect,
    Schematic,
    symbol_to_dict,
)
from core.symbols import BUILTIN_SYMBOLS as S
from core.symbols import make_box_symbol
from io_parsers import ltspice
from tests.conftest import RunNgspice
from tests.fake_ngspice import FakeNgspice
from tests.test_ui import close, fill, make_window, view_of
from ui.main_window import MainWindow
from ui.symbol_editor import ARC, CIRCLE, LINE, PIN, RECTANGLE, SELECT, TEXT, SymbolCanvas, SymbolEditor, can_edit
from ui.theme import DARK

P = Point
LEFT = Qt.MouseButton.LeftButton
GAIN = ".subckt GAIN out in ref\nE1 out ref in ref 10\nR1 in ref 1meg\n.ends"


def line(*points: tuple[int, int]) -> Graphic:
    return Graphic(GraphicKind.POLYLINE, tuple(P(*point) for point in points))


TRIANGLE = Drawing((line((-20, -20), (20, 0), (-20, 20), (-20, -20)),)).with_pin(P(20, 0), "OUT").with_pin(P(-20, 0), "IN").with_pin(P(0, 20), "REF")


def gain_part(name: str = "Gain") -> Part:
    return Part(name, "My parts", GAIN, model="GAIN", drawing=symbol_to_dict(TRIANGLE.symbol(name, "X", "U")))


# -- the drawing --------------------------------------------------------------------- #


def test_items_can_be_added_moved_and_removed() -> None:
    assert [pin.number for pin in TRIANGLE.pins] == [1, 2, 3] and len(TRIANGLE) == 4
    moved = TRIANGLE.moved([0, 2], P(10, 0))
    assert moved.graphics[0].points[1] == P(30, 0) and moved.pins[1].position == P(-10, 0) and moved.pins[0] == TRIANGLE.pins[0]
    fewer = TRIANGLE.without([1])
    assert [(pin.number, pin.name) for pin in fewer.pins] == [(1, "IN"), (2, "REF")]
    assert [pin.name for pin in TRIANGLE.with_pin_order([2, 0, 1]).pins] == ["REF", "OUT", "IN"]
    with pytest.raises(ValueError):
        TRIANGLE.with_pin_order([0, 0, 1])
    assert TRIANGLE.with_point(0, 1, P(40, 0)).graphics[0].points[1] == P(40, 0)
    assert TRIANGLE.with_point(3, 0, P(0, 40)).pins[2].position == P(0, 40)
    assert Drawing().with_pin(P(0, 0)).with_pin(P(0, 10)).pins[1].name == "2"


def test_mirrored_arcs_still_bulge_outwards() -> None:
    arc = half_circle(P(0, 10), P(0, -10))  # the right half
    assert max(x for x, _ in outline_of(arc)) == pytest.approx(10) and min(x for x, _ in outline_of(arc)) > -0.01
    mirrored = Drawing((arc,)).turned([0], Orientation(mirrored=True), P(0, 0)).graphics[0]
    assert min(x for x, _ in outline_of(mirrored)) == pytest.approx(-10) and max(x for x, _ in outline_of(mirrored)) < 0.01
    turned = Drawing((arc,)).turned([0], Orientation().rotated(), P(0, 0)).graphics[0]
    assert max(y for _, y in outline_of(turned)) == pytest.approx(10) and min(y for _, y in outline_of(turned)) > -0.01


def test_items_are_found_by_their_lines() -> None:
    circle = Graphic(GraphicKind.ELLIPSE, (P(100, 0), P(140, 40)))
    drawing = TRIANGLE.with_graphic(circle)
    assert drawing.nearest(120, 1, 3) == 1 and drawing.nearest(120, 20, 3) is None
    assert drawing.nearest(20, 1, 3) == drawing.pin_index(0)
    assert drawing.inside(Rect(90, -10, 150, 50)) == [1]
    bounds = drawing.bounds()
    assert bounds is not None and bounds.right == 140 and Drawing().bounds() is None


def test_problems_are_told() -> None:
    assert not TRIANGLE.problems()
    assert "at least one pin" in Drawing().problems()[0]
    wrong = Drawing().with_pin(P(0, 0), "a").with_pin(P(0, 0), "A").with_pin(P(5, 0), "")
    assert len([text for text in wrong.problems()]) >= 3


def test_history() -> None:
    history = History(Drawing())
    assert not history.push(Drawing()) and history.push(TRIANGLE) and history.can_undo
    history.undo()
    assert history.present == Drawing() and history.can_redo
    history.redo()
    assert history.present == TRIANGLE and not history.can_redo


# -- the library ----------------------------------------------------------------------- #


def test_a_drawn_part_survives_the_library(tmp_path: Path) -> None:
    library = Library(tmp_path / "none", tmp_path)
    library.save(gain_part())
    symbol = Library(tmp_path / "none", tmp_path)["gain"].symbol_def()
    assert symbol.graphics == TRIANGLE.graphics and [pin.name for pin in symbol.ordered_pins] == ["OUT", "IN", "REF"]
    assert symbol.prefix == "X" and symbol.auto_reference_prefix == "U" and symbol.models == {"GAIN": GAIN}


def test_a_symbol_without_a_model(tmp_path: Path) -> None:
    library = Library(tmp_path / "none", tmp_path)
    box = Drawing((line((0, 0), (0, 40)),)).with_pin(P(0, 0)).with_pin(P(0, 40))
    library.save(Part("My R", "My parts", "", drawing=symbol_to_dict(box.symbol("x", "R", "R", "10k"))))
    symbol = library["My R"].symbol_def()
    assert (symbol.name, symbol.prefix, symbol.default_value) == ("My R", "R", "10k")
    broken = Part("Bad", "My parts", "", drawing={"name": "x"})
    with pytest.raises(LibraryError, match="damaged"):
        broken.symbol_def()
    with pytest.raises(LibraryError):
        library.save(broken)


def test_a_placed_part_keeps_its_drawing_in_the_library() -> None:
    component = Component.create(gain_part().symbol_def(), "U1")
    again = part_of(component, "Other", "My parts")
    assert again.symbol_def().graphics == TRIANGLE.graphics
    assert again.symbol_def().ordered_pins == component.symbol.ordered_pins


def circuit(symbol_part: Part) -> Netlist:
    sheet = Schematic("Main")
    source = sheet.place(S["voltage"], P(-200, 0), value="0.5", reference="V1")
    amplifier = sheet.place(symbol_part.symbol_def(), P(0, 0), reference="U1")
    for part, names in ((source, ("a", "0")), (amplifier, ("b", "a", "0"))):
        for number, name in enumerate(names, start=1):
            sheet.add_label(name, part.pin_position(number))
    return NetlistGenerator(Project.single(sheet)).generate()


@pytest.mark.ngspice
def test_the_pin_order_reaches_the_simulator(run_ngspice: RunNgspice) -> None:
    assert run_ngspice(circuit(gain_part()), "v(b)")["v(b)"] == pytest.approx(5)


# -- the canvas --------------------------------------------------------------------------- #


@pytest.fixture
def canvas(qtbot: QtBot) -> SymbolCanvas:
    canvas = SymbolCanvas(DARK)
    qtbot.addWidget(canvas)
    canvas.resize(600, 600)
    canvas.show()
    qtbot.waitExposed(canvas)
    return canvas


def spot(canvas: SymbolCanvas, x: int, y: int) -> QPoint:
    return canvas.to_widget(P(x, y)).toPoint()


def drag(canvas: SymbolCanvas, start: tuple[int, int], end: tuple[int, int]) -> None:
    QTest.mousePress(canvas, LEFT, pos=spot(canvas, *start))
    QTest.mouseMove(canvas, spot(canvas, *end))
    canvas.grab()  # draws what is in progress
    QTest.mouseRelease(canvas, LEFT, pos=spot(canvas, *end))


def test_all_tools_draw(canvas: SymbolCanvas) -> None:
    QTest.keyClick(canvas, Qt.Key.Key_B)
    assert canvas.tool == RECTANGLE
    drag(canvas, (-20, -20), (20, 20))
    canvas.set_tool(CIRCLE)
    drag(canvas, (-10, -10), (10, 10))
    drag(canvas, (0, 0), (0, 0))  # nothing
    canvas.set_tool(ARC)
    drag(canvas, (0, 30), (0, 50))
    canvas.set_tool(TEXT)
    canvas.ask_text = lambda: "hello"
    QTest.mouseClick(canvas, LEFT, pos=spot(canvas, 0, 0))
    canvas.set_tool(LINE)
    for x, y in ((0, -20), (0, -40), (15, -40)):
        QTest.mouseClick(canvas, LEFT, pos=spot(canvas, x, y))
    canvas.grab()
    QTest.keyClick(canvas, Qt.Key.Key_Return)
    kinds = [item.kind for item in canvas.drawing.graphics]
    assert kinds == [GraphicKind.RECTANGLE, GraphicKind.ELLIPSE, GraphicKind.ARC, GraphicKind.TEXT, GraphicKind.POLYLINE]
    assert canvas.drawing.graphics[0].points == (P(-20, -20), P(20, 20))
    assert canvas.drawing.graphics[-1] == line((0, -20), (0, -40), (15, -40))
    canvas.set_tool(PIN)
    drag(canvas, (-42, 3), (-20, 0))
    QTest.mouseClick(canvas, LEFT, pos=spot(canvas, 40, 0))
    assert [pin.position for pin in canvas.drawing.pins] == [P(-40, 0), P(40, 0)]
    assert canvas.drawing.graphics[-1] == line((-40, 0), (-20, 0))
    QTest.keyClick(canvas, Qt.Key.Key_Escape)
    assert canvas.tool == SELECT


def test_select_move_and_reshape(canvas: SymbolCanvas) -> None:
    canvas.show_drawing(TRIANGLE)
    drag(canvas, (0, -10), (13, 1))
    assert canvas.selection == {0} and canvas.drawing.graphics[0].points[0] == P(-5, -10)
    canvas.undo()
    assert canvas.drawing == TRIANGLE
    canvas.redo()
    canvas.undo()
    canvas.select([0])
    drag(canvas, (-20, -20), (-20, -40))
    assert canvas.drawing.graphics[0].points[0] == P(-20, -40)
    canvas.undo()
    drag(canvas, (-35, -35), (35, 35))
    assert canvas.selection == {0, 1, 2, 3}
    QTest.keyClick(canvas, Qt.Key.Key_Right)
    assert canvas.drawing.pins[0].position == P(30, 0)
    canvas.undo()
    canvas.turn()
    assert canvas.drawing.pins[0].position == P(0, 20)
    canvas.undo()
    canvas.turn(mirrored=True)
    assert canvas.drawing.pins[0].position == P(-20, 0)
    canvas.undo()
    canvas.select([3])
    QTest.keyClick(canvas, Qt.Key.Key_Delete)
    assert len(canvas.drawing.pins) == 2


# -- the editor ------------------------------------------------------------------------------ #


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path / "none", tmp_path / "own")


def accepts(editor: SymbolEditor) -> bool:
    return editor._accept.isEnabled()


def test_a_box_is_drawn_from_a_model(qtbot: QtBot, library: Library) -> None:
    editor = SymbolEditor(DARK, library)
    qtbot.addWidget(editor)
    assert not accepts(editor) and not editor.generate_button.isEnabled()
    editor.model_field.setPlainText(GAIN)
    assert not accepts(editor)
    editor.generate_button.click()
    assert accepts(editor), editor.problem.text()
    assert editor.name_field.text() == "GAIN" and editor.pin_table.item(1, 2).text() == "in"
    symbol = editor.symbol
    assert [pin.name for pin in symbol.ordered_pins] == ["out", "in", "ref"] and symbol.default_value == "GAIN"
    editor.model_field.setPlainText(GAIN.replace(".ends", ""))
    assert not accepts(editor) and editor.problem.text()
    editor.model_field.setPlainText(".model Q9 NPN(BF=50)")
    assert editor.letter_field.currentData() == "Q" and editor.value_field.text() == "Q9"


def test_pins_are_named_and_ordered(qtbot: QtBot, library: Library) -> None:
    editor = SymbolEditor(DARK, library, part=gain_part())
    qtbot.addWidget(editor)
    assert accepts(editor)
    editor.pin_table.item(0, 0).setText("my out")
    assert editor.canvas.drawing.pins[0].name == "myout"
    editor.pin_table.selectRow(0)
    assert editor.canvas.selection == {1}
    editor.down_button.click()
    assert [pin.name for pin in editor.canvas.drawing.pins] == ["IN", "myout", "REF"] and editor.pin_table.currentRow() == 1
    editor.down_button.click()
    editor.down_button.click()
    assert [pin.name for pin in editor.canvas.drawing.pins] == ["IN", "REF", "myout"]
    kind = editor.pin_table.cellWidget(0, 1)
    kind.setCurrentIndex(1)
    kind.activated.emit(1)
    assert editor.canvas.drawing.pins[0].type is PinType.INPUT
    editor.pin_table.item(0, 0).setText("REF")
    assert not accepts(editor) and "twice" in editor.problem.text()


def test_shapes_have_properties(qtbot: QtBot, library: Library) -> None:
    editor = SymbolEditor(DARK, library, part=gain_part())
    qtbot.addWidget(editor)
    editor.show()
    editor.canvas.select([0])
    editor.item_filled.setChecked(True)
    assert editor.canvas.drawing.graphics[0].filled
    editor.canvas.change(editor.canvas.drawing.with_graphic(Graphic(GraphicKind.TEXT, (P(0, 0),), "a")), [1])
    assert editor.item_text.isVisible() and not editor.item_filled.isVisible()
    editor.item_text.setText("b")
    editor.item_text.editingFinished.emit()
    assert editor.canvas.drawing.graphics[1].text == "b"
    editor.grid_field.setCurrentText("1")
    assert editor.canvas.grid == 1


def test_a_built_in_symbol_keeps_what_it_does(qtbot: QtBot, library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    editor = SymbolEditor(DARK, library)
    qtbot.addWidget(editor)
    title = S["nmos"].description or "nmos"
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_a, **_k: (title, True))
    editor.choose_symbol()
    symbol = editor.symbol
    assert symbol.spice_template == S["nmos"].spice_template and symbol.models == S["nmos"].models
    assert symbol.graphics == S["nmos"].graphics and accepts(editor)
    assert can_edit(S["nmos"]) and not can_edit(S["led"]) and not can_edit(S["ground"]) and not can_edit(S["multimeter"])


def test_a_symbol_file_can_be_opened(qtbot: QtBot, library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "gain.asy"
    ltspice.write_symbol(gain_part().symbol_def(), path)
    monkeypatch.setattr("ui.symbol_editor.QFileDialog.getOpenFileName", lambda *_a, **_k: (str(path), ""))
    editor = SymbolEditor(DARK, library)
    qtbot.addWidget(editor)
    editor.open_file()
    assert [pin.name for pin in editor.canvas.drawing.pins] == ["OUT", "IN", "REF"]


# -- in the main window -------------------------------------------------------------------------- #


@pytest.fixture
def window(qtbot: QtBot, tmp_path: Path) -> Iterator[MainWindow]:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    window.parts.own = tmp_path / "own"
    window.parts.reload()
    yield window
    close(window)


def test_a_new_symbol_is_placed_and_kept(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    def draw(editor: SymbolEditor) -> int:
        editor.model_field.setPlainText(GAIN)
        editor.canvas.change(TRIANGLE)
        editor.name_field.setText("Gain 10")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(SymbolEditor, "exec", draw)
    window.new_symbol()
    assert "Gain 10" in window.parts and "Gain 10" in window.library.visible_parts
    view = view_of(window)
    view.schematic.tool.press(QPointF(0, 0))
    placed = next(iter(window.document.project.root_sheet.components.values()))
    assert placed.symbol.graphics == TRIANGLE.graphics and placed.value == "GAIN" and placed.reference == "U1"


def test_all_equal_parts_are_redrawn(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    sheet = Schematic("Main")
    first = sheet.place(S["resistor"], P(0, 0), value="5k")
    second = sheet.place(S["resistor"], P(100, 0), value="6k")
    sheet.place(S["capacitor"], P(200, 0))
    view = fill(window, sheet)

    def draw(editor: SymbolEditor) -> int:
        editor.canvas.change(editor.canvas.drawing.with_graphic(line((0, 0), (10, 10))))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(SymbolEditor, "exec", draw)
    view.schematic.select([])
    window.edit_symbol()
    assert not window.document.undo_stack.canUndo()
    view.schematic.select([first.id])
    window.edit_symbol()
    parts = window.document.project.root_sheet.components
    assert parts[first.id].symbol == parts[second.id].symbol != S["resistor"]
    assert (parts[first.id].value, parts[second.id].value) == ("5k", "6k") and parts[first.id].symbol.prefix == "R"
    window.document.undo_stack.undo()
    assert parts is not None and window.document.project.root_sheet.components[second.id].symbol == S["resistor"]


def test_a_part_of_the_library_can_be_redrawn(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    window.parts.save(gain_part())
    window.library.rebuild()

    def draw(editor: SymbolEditor) -> int:
        editor.canvas.change(editor.canvas.drawing.without([0]))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(SymbolEditor, "exec", draw)
    window.library.edit_requested.emit("Gain")
    assert window.parts["Gain"].symbol_def().graphics == ()


def test_boxes_are_still_kept_as_boxes() -> None:
    names = ["a", "b", "c"]
    part = Part("Box", "My parts", GAIN, model="GAIN", order=(1, 2, 3), left=tuple(names[:2]), right=("c",))
    again = part_of(Component.create(part.symbol_def(), "U1"), "Box", "My parts")
    assert not again.drawing and again.left == ("a", "b")
    assert make_box_symbol("x", names[:2], names[2:]).graphics