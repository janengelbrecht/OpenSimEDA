"""GUI tests, run off-screen with pytest-qt."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QColor, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QLineEdit, QMessageBox, QPlainTextEdit, QTableWidget
from pytestqt.qtbot import QtBot

from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.engine.engine import SimulationEngine
from core.engine.session import SimulationState
from core.models import (
    Component,
    Diagnostic,
    Orientation,
    Point,
    PortDirection,
    Project,
    Rotation,
    Schematic,
    Severity,
    SymbolKind,
    TextKind,
)
from core.probing import format_quantity
from core.symbols import BUILTIN_SYMBOLS as S
from tests.fake_ngspice import FakeNgspice
from tests.test_models import attenuator_project, divider
from ui import main_window as main_window_module
from ui.dialogs import LabelDialog, TextDialog
from ui.document import Document
from ui.items import ComponentItem, WireItem
from ui.main_window import MainWindow
from ui.scene import SchematicScene
from ui.theme import DARK, LIGHT, THEMES, style_sheet
from ui.view import SYMBOL_FORMAT, SchematicView

P = Point
LEFT = Qt.MouseButton.LeftButton


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


def make_window(qtbot: QtBot, settings: QSettings, library: NgspiceLibrary) -> MainWindow:
    window = MainWindow(settings, SimulationEngine(library))
    # pytest-qt closes the window before fixtures are torn down.
    qtbot.addWidget(window, before_close_func=lambda w: w.document.new())
    window.show()
    qtbot.waitExposed(window)
    return window


def close(window: MainWindow) -> None:
    window.document.undo_stack.setClean()
    window.close()


@pytest.fixture
def window(qtbot: QtBot, settings: QSettings) -> Iterator[MainWindow]:
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


@pytest.fixture
def real_window(qtbot: QtBot, settings: QSettings) -> Iterator[MainWindow]:
    try:
        library = load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    window = make_window(qtbot, settings, library)
    yield window
    close(window)


def view_of(window: MainWindow) -> SchematicView:
    view = window.current_view
    assert view is not None
    return view


def fill(window: MainWindow, source: Schematic | Project) -> SchematicView:
    """Put a circuit in the window as if it had been opened."""
    project = source if isinstance(source, Project) else Project.single(source)
    window.document._replace(project, None)
    return view_of(window)


def at(view: SchematicView, x: float, y: float) -> QPoint:
    return view.mapFromScene(QPointF(x, y))


def move(view: SchematicView, x: float, y: float) -> None:
    QTest.mouseMove(view.viewport(), at(view, x, y))


def click(view: SchematicView, x: float, y: float) -> None:
    move(view, x, y)
    QTest.mouseClick(view.viewport(), LEFT, pos=at(view, x, y))


def drag(view: SchematicView, start: tuple[float, float], end: tuple[float, float]) -> None:
    move(view, *start)
    QTest.mousePress(view.viewport(), LEFT, pos=at(view, *start))
    middle = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
    for x, y in (middle, end):
        move(view, x, y)
    QTest.mouseRelease(view.viewport(), LEFT, pos=at(view, *end))


def part(view: SchematicView, reference: str) -> Component:
    component = view.schematic.sheet.find_component(reference)
    assert component is not None
    return component


# -- document ----------------------------------------------------------------------- #


def test_edit_undo_redo(qtbot: QtBot) -> None:
    document = Document()
    with document.edit("Main", "Place") as sheet:
        first = sheet.place(S["resistor"], P(0, 0))
        second = sheet.place(S["resistor"], P(100, 0))
    assert document.is_modified and document.undo_stack.undoText() == "Place"
    with document.edit("Main", "Value") as sheet:
        sheet.components[first.id].value = "47k"
        sheet.components[first.id].params["tc1"] = "1m"
    with document.edit("Main", "Nothing"):
        document.project.sheets["Main"].components[first.id].value = "47k"
    assert document.undo_stack.count() == 2, "an edit without effect is not a step"
    sheet = document.project.sheets["Main"]
    document.undo_stack.undo()
    assert sheet.components[first.id].value == "1k" and not sheet.components[first.id].params
    document.undo_stack.undo()
    assert not sheet.components and not document.is_modified
    document.undo_stack.redo()
    document.undo_stack.redo()
    assert sheet.components[first.id].value == "47k"
    assert list(sheet.components) == [first.id, second.id]


def test_failed_edit_is_rolled_back(qtbot: QtBot) -> None:
    document = Document()
    with pytest.raises(RuntimeError), document.edit("Main", "Oops") as sheet:
        sheet.place(S["resistor"], P(0, 0))
        raise RuntimeError
    assert not document.project.root_sheet.components and not document.is_modified


def test_sheets_can_be_added_and_removed_with_undo(qtbot: QtBot) -> None:
    document = Document()
    document.add_sheet("child")
    with document.edit("child", "Place") as sheet:
        sheet.place(S["resistor"], P(0, 0))
    document.remove_sheet("child")
    assert list(document.project.sheets) == ["Main"]
    document.undo_stack.undo()
    assert len(document.project.sheets["child"].components) == 1
    with pytest.raises(ValueError):
        document.remove_sheet("Main")


# -- theme ------------------------------------------------------------------------------ #


@pytest.mark.parametrize("theme", THEMES.values(), ids=lambda theme: theme.name)
def test_theme_is_complete_and_readable(theme: object) -> None:
    assert isinstance(theme, type(DARK))
    assert "$" not in style_sheet(theme)

    def luminance(role: str) -> float:
        channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in theme.color(role).getRgbF()[:3]]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    def contrast(a: str, b: str) -> float:
        high, low = sorted((luminance(a), luminance(b)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    for role in ("symbol", "wire", "reference", "value", "label", "directive", "comment"):
        assert contrast(role, "canvas") >= 4.5, role
    for role in ("text", "muted", "error"):
        assert contrast(role, "panel") >= 4.5, role


def test_theme_switch_is_applied_and_remembered(window: MainWindow, settings: QSettings) -> None:
    view = fill(window, divider())
    for theme in (LIGHT, DARK):
        window.theme_actions[theme.name].trigger()
        image = view.viewport().grab().toImage()
        assert image.pixelColor(3, 3) in (QColor(theme.canvas), QColor(theme.grid))
        assert settings.value("theme") == theme.name


# -- canvas ------------------------------------------------------------------------------------ #


def test_scene_shows_the_sheet(window: MainWindow) -> None:
    view = fill(window, divider())
    sheet, scene = view.schematic.sheet, view.schematic
    assert all(isinstance(scene.item_for(key), ComponentItem) for key in sheet.components)
    assert scene.junction_points == sheet.junctions() and scene.junction_points
    assert not scene._open_pins


def test_every_symbol_can_be_drawn(window: MainWindow) -> None:
    sheet = Schematic("all")
    for index, symbol in enumerate(S.values()):
        for turn in range(4):
            sheet.place(symbol, P(index * 120, turn * 120), orientation=Orientation(Rotation(turn), turn % 2 == 1))
    sheet.add_label("in", P(0, -100), PortDirection.INPUT)
    sheet.add_label("out", P(100, -100), PortDirection.OUTPUT)
    sheet.add_text("a comment", P(200, -100), TextKind.COMMENT)
    view = fill(window, sheet)
    view.schematic.select_all()
    image = view.viewport().grab().toImage()
    colors = {image.pixel(x, y) for x in range(0, image.width(), 3) for y in range(0, image.height(), 3)}
    assert len(colors) > 10


def test_drag_moves_a_part_with_its_wires(window: MainWindow) -> None:
    view = fill(window, divider())
    before = view.schematic.connectivity.net_of_pin(part(view, "R1").id, 1).name
    drag(view, (100, 0), (153, -38))
    assert part(view, "R1").position == P(150, -40), "snapped to the grid"
    assert view.schematic.connectivity.net_of_pin(part(view, "R1").id, 1).name == before
    assert view.schematic.connectivity.net_of_pin(part(view, "R1").id, 2).name == "out"
    assert view.schematic.preview.path().isEmpty()
    window.undo_action.trigger()
    assert part(view, "R1").position == P(100, 0)
    assert view.schematic.item_for(part(view, "R1").id).pos() == QPointF(100, 0)


def test_rubber_band_selects(window: MainWindow) -> None:
    view = fill(window, divider())
    drag(view, (60, -60), (180, 95))
    selected = {c.reference for key, c in view.schematic.sheet.components.items() if key in view.schematic.selected_ids}
    assert selected == {"R1", "R2"}


def test_place_from_library_and_wire(window: MainWindow) -> None:
    view = view_of(window)
    view.centerOn(50, 0)
    window.place_symbol("resistor")
    click(view, 1, 2)
    QTest.keyClick(view.viewport(), Qt.Key.Key_R)
    view.schematic.rotate()
    click(view, 100, 0)
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert view.schematic.tool.name == "select"
    assert part(view, "R1").position == P(0, 0) and part(view, "R2").position == P(100, 0)
    assert part(view, "R2").orientation.rotation is not Rotation.R0

    window.wire_action.trigger()
    assert view.schematic.tool.name == "wire" and window.wire_action.isChecked()
    target = part(view, "R2").pin_position(1)
    click(view, 2, -28)  # near the pin
    move(view, target.x, target.y)
    assert not view.schematic.preview.path().isEmpty()
    click(view, target.x, target.y)
    nets = view.schematic.connectivity
    assert nets.net_of_pin(part(view, "R1").id, 1) is nets.net_of_pin(part(view, "R2").id, 1)
    assert view.schematic.preview.path().isEmpty()


def test_wire_with_corners_ends_on_double_click(window: MainWindow) -> None:
    view = view_of(window)
    window.wire_action.trigger()
    click(view, 0, 0)
    click(view, 50, 0)
    click(view, 50, 50)
    QTest.mouseDClick(view.viewport(), LEFT, pos=at(view, 100, 50))
    ends = {frozenset((w.start, w.end)) for w in view.schematic.sheet.wires.values()}
    assert ends == {
        frozenset({P(0, 0), P(50, 0)}),
        frozenset({P(50, 0), P(50, 50)}),
        frozenset({P(50, 50), P(100, 50)}),
    }


def test_t_junction_gets_a_dot(window: MainWindow) -> None:
    sheet = Schematic("t")
    sheet.add_wire(P(-100, 0), P(100, 0))
    view = fill(window, sheet)
    assert not view.schematic.junction_points
    window.wire_action.trigger()
    click(view, 0, 60)
    click(view, 0, 0)
    assert view.schematic.junction_points == {P(0, 0)}


def test_commands_on_the_selection(window: MainWindow) -> None:
    view = fill(window, divider())
    scene = view.schematic
    scene.select([part(view, "R2").id])
    scene.duplicate_selection()
    assert part(view, "R3").id in scene.selected_ids and len(scene.selected_ids) == 1
    scene.flip()
    assert part(view, "R3").orientation.mirrored
    scene.copy_selection()
    scene.paste(QPointF(300, 0))
    assert part(view, "R4").position.x > 250
    scene.cut_selection()
    assert scene.sheet.find_component("R4") is None
    scene.select([part(view, "R3").id])
    x = part(view, "R3").position.x
    QTest.keyClick(view, Qt.Key.Key_Right)
    assert part(view, "R3").position.x == x + 10
    scene.delete_selection()
    assert scene.sheet.find_component("R3") is None


def test_zoom_keeps_the_place_under_the_mouse(window: MainWindow) -> None:
    view = fill(window, divider())
    anchor = QPoint(120, 90)
    before = view.mapToScene(anchor)
    for factor in (1.7, 1.7, 0.4):
        view.zoom_by(factor, anchor)
        moved = view.mapToScene(anchor) - before
        assert max(abs(moved.x()), abs(moved.y())) * view.zoom < 3
    view.zoom_by(1e9)
    assert view.zoom == pytest.approx(20)


def test_middle_button_pans(window: MainWindow) -> None:
    view = fill(window, divider())
    before = view.mapToScene(QPoint(0, 0))
    QTest.mousePress(view.viewport(), Qt.MouseButton.MiddleButton, pos=QPoint(100, 100))
    QTest.mouseMove(view.viewport(), QPoint(160, 100))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.MiddleButton, pos=QPoint(160, 100))
    shift = (before - view.mapToScene(QPoint(0, 0))).x() * view.zoom
    assert shift == pytest.approx(60, abs=2)


def test_drop_from_library(window: MainWindow) -> None:
    view = view_of(window)
    data = QMimeData()
    data.setData(SYMBOL_FORMAT, b"capacitor")
    event = QDropEvent(
        QPointF(at(view, 40, 40)), Qt.DropAction.CopyAction, data, LEFT, Qt.KeyboardModifier.NoModifier
    )
    view.dropEvent(event)
    assert part(view, "C1").position == P(40, 40) and view.schematic.tool.name == "select"


# -- panels ----------------------------------------------------------------------------------------- #


def test_library_search(window: MainWindow) -> None:
    window.library.filter_field.setText("transistor npn")
    assert window.library.visible_symbols == ["npn"]
    QTest.keyClick(window.library.filter_field, Qt.Key.Key_Return)
    assert view_of(window).schematic.tool.name == "place"
    window.library.filter_field.clear()
    assert len(window.library.visible_symbols) == len(S)


def test_properties_edit_a_component(qtbot: QtBot, window: MainWindow) -> None:
    view = fill(window, divider())
    resistor = part(view, "R1")
    view.schematic.select([resistor.id])
    qtbot.waitUntil(lambda: window.properties.findChild(QLineEdit, "Value") is not None)
    window.properties.focus_main_field()
    value = window.properties.field("Value")
    assert isinstance(value, QLineEdit)
    QTest.keyClicks(value, "4.7k")
    QTest.keyClick(value, Qt.Key.Key_Return)
    assert part(view, "R1").value == "4.7k"

    reference = window.properties.field("Reference")
    assert isinstance(reference, QLineEdit)
    reference.selectAll()
    QTest.keyClicks(reference, "R2")
    QTest.keyClick(reference, Qt.Key.Key_Return)
    assert part(view, "R1").id == resistor.id and "already in use" in window.statusBar().currentMessage()
    qtbot.wait(20)
    restored = window.properties.field("Reference")
    assert isinstance(restored, QLineEdit) and restored.text() == "R1"

    table = window.properties.field("Parameters")
    assert isinstance(table, QTableWidget)
    from PySide6.QtWidgets import QTableWidgetItem

    table.setItem(0, 0, QTableWidgetItem("tc1"))
    assert not part(view, "R1").params
    table.setItem(0, 1, QTableWidgetItem("1m"))
    assert part(view, "R1").params == {"tc1": "1m"}
    qtbot.wait(20)
    box = window.properties.field("Simulate")
    assert isinstance(box, QCheckBox)
    box.click()
    assert not part(view, "R1").enabled
    turn = window.properties.field("Rotation")
    assert isinstance(turn, QComboBox)
    turn.activated.emit(1)
    assert part(view, "R1").orientation.rotation is Rotation.R90


def test_properties_of_labels_texts_and_wires(qtbot: QtBot, window: MainWindow) -> None:
    sheet = divider()
    text = sheet.add_text(".tran 1u 1m", P(0, 200))
    view = fill(window, sheet)
    label_id = next(iter(sheet.labels))
    view.schematic.select([label_id])
    qtbot.wait(20)
    name = window.properties.field("Name")
    assert isinstance(name, QLineEdit)
    name.selectAll()
    QTest.keyClicks(name, "mid")
    QTest.keyClick(name, Qt.Key.Key_Return)
    assert view.schematic.connectivity.net_named("mid") is not None

    view.schematic.select([text.id])
    qtbot.wait(20)
    field = window.properties.field("Text")
    assert isinstance(field, QPlainTextEdit)
    window.activateWindow()
    field.setFocus()
    field.selectAll()
    QTest.keyClicks(field, ".op")
    window.library.filter_field.setFocus()
    qtbot.waitUntil(lambda: view.schematic.sheet.texts[text.id].text == ".op")

    view.schematic.select([next(iter(sheet.wires))])
    qtbot.wait(20)
    with pytest.raises(KeyError):
        window.properties.field("Name")
    view.schematic.select_all()
    qtbot.wait(20)
    view.schematic.clearSelection()
    qtbot.wait(20)


def test_project_tree_and_blocks(qtbot: QtBot, window: MainWindow) -> None:
    view = fill(window, attenuator_project())
    window.project_tree.rebuild()
    root = window.project_tree.topLevelItem(0)
    assert root is not None and window.project_tree.topLevelItemCount() == 1
    texts = [child.text(0) for index in range(root.childCount()) if (child := root.child(index))]
    assert texts == ["U1: half", "U2: half", "V1  DC 10"]
    child = root.child(0)
    assert child is not None and child.childCount() == 2
    window.project_tree.itemActivated.emit(child, 0)
    assert view_of(window).schematic.sheet_name == "half"
    resistor = child.child(0)
    window.project_tree.itemClicked.emit(resistor, 0)
    assert len(view_of(window).schematic.selected_ids) == 1

    window.tabs.setCurrentWidget(view)
    block = part(view, "U1")
    QTest.mouseDClick(view.viewport(), LEFT, pos=at(view, block.position.x, block.position.y))
    assert view_of(window).schematic.sheet_name == "half"

    window.tabs.setCurrentWidget(view)
    window.place_block("half")
    click(view, 400, 0)
    view.schematic.cancel()
    placed = part(view, "U3")
    assert placed.sheet == "half" and placed.symbol.kind is SymbolKind.BLOCK
    window.block_menu.aboutToShow.emit()
    assert [action.text() for action in window.block_menu.actions()] == ["half"]


def test_adding_and_removing_sheets(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_window_module.QInputDialog, "getText", lambda *_args: ("filter", True))
    window.add_sheet()
    assert view_of(window).schematic.sheet_name == "filter" and window.tabs.count() == 2
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window.add_sheet()
    assert "already exists" in warnings[0]
    window.place_block("filter")
    assert "no ports" in window.statusBar().currentMessage()
    window.remove_sheet()
    assert window.tabs.count() == 1
    window.remove_sheet()
    assert window.tabs.count() == 1
    window.undo_action.trigger()
    assert window.tabs.count() == 2


def test_label_and_text_dialogs(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    def fill_label(dialog: LabelDialog) -> int:
        dialog.name_field.setText(" sig ")
        dialog.type_field.setCurrentIndex(1)
        return QDialog.DialogCode.Accepted

    def fill_text(dialog: TextDialog) -> int:
        dialog.text_field.setPlainText(".op")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(LabelDialog, "exec", fill_label)
    monkeypatch.setattr(TextDialog, "exec", fill_text)
    view = view_of(window)
    window.label_action.trigger()
    click(view, 0, 0)
    window.text_action.trigger()
    click(view, 50, 50)
    assert view.schematic.tool.name == "select"
    label = next(iter(view.schematic.sheet.labels.values()))
    assert (label.name, label.port) == ("sig", PortDirection.INPUT)
    assert view.schematic.sheet.directives() == [".op"]


def test_log_links_and_python_logging(window: MainWindow, qtbot: QtBot) -> None:
    sheet = divider()
    ground = next(key for key, c in sheet.components.items() if c.symbol.kind is SymbolKind.GROUND)
    del sheet.components[ground]
    view = fill(window, sheet)
    window.run()
    assert "no ground" in window.log.toPlainText() and window.engine.state is SimulationState.IDLE
    window.log.finding_requested.emit(Diagnostic(Severity.ERROR, "", part(view, "R1").id))
    assert view.schematic.selected_ids == [part(view, "R1").id]
    logging.getLogger("x").warning("careful <b>")
    assert "x: careful <b>" in window.log.toPlainText()
    window.log.clear_log()
    assert not window.log.toPlainText()


# -- files -------------------------------------------------------------------------------------------- #


def test_save_and_open(window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "test.osim"
    monkeypatch.setattr(main_window_module.QFileDialog, "getSaveFileName", lambda *_args: (str(path), ""))
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    view = view_of(window)
    window.place_symbol("resistor")
    click(view, 0, 0)
    assert window.isWindowModified()
    assert window.save() and path.is_file() and not window.isWindowModified()
    assert window.windowTitle().startswith("test")
    window.new_project()
    assert not view_of(window).schematic.sheet.components
    window.open_project()
    assert part(view_of(window), "R1").position == P(0, 0)

    messages: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: messages.append(args[2]))
    path.write_text("nonsense", encoding="utf-8")
    assert not window.load(path)
    assert messages and part(view_of(window), "R1"), "the open project is kept"


def test_unsaved_changes_are_protected(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    view = view_of(window)
    window.place_symbol("resistor")
    click(view, 0, 0)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Cancel)
    assert not window.close() and window.isVisible()
    window.new_project()
    assert view_of(window).schematic.sheet.components
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Discard)
    window.new_project()
    assert not view_of(window).schematic.sheet.components


def test_layout_is_remembered(qtbot: QtBot, settings: QSettings) -> None:
    first = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    first._docks[0].hide()
    close(first)
    second = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    assert not second._docks[0].isVisible() and second._docks[1].isVisible()
    close(second)


# -- simulation -------------------------------------------------------------------------------------------- #


def wait_state(qtbot: QtBot, window: MainWindow, *states: SimulationState) -> None:
    qtbot.waitUntil(lambda: window.engine.state in states, timeout=10_000)


def probe(view: SchematicView, x: float, y: float) -> str:
    move(view, x, y)
    return view.probe_text


def test_probing_with_mock_engine(qtbot: QtBot, window: MainWindow) -> None:
    view = fill(window, divider())
    assert probe(view, 50, -30) == "N001", "only the net name before a run"
    window.run()
    wait_state(qtbot, window, SimulationState.FINISHED)
    assert probe(view, 100, 30).startswith("V(out) = 5 V")


@pytest.mark.ngspice
def test_live_probing(qtbot: QtBot, real_window: MainWindow) -> None:
    window = real_window
    view = fill(window, divider())
    window.run()
    wait_state(qtbot, window, SimulationState.FINISHED)
    assert probe(view, 50, -30) == "V(N001) = 10 V\nI \u2192 5 mA"
    assert probe(view, 50, 90) == "V(ground) = 0 V\nI \u2190 5 mA"
    assert probe(view, 100, 0) == "R1\nV = 5 V\nI = 5 mA\nP = 25 mW"
    assert probe(view, 0, 0) == "V1\nV = 10 V\nI = -5 mA\nP = -50 mW"
    assert probe(view, 100, 30) == "V(out) = 5 V"
    assert probe(view, 250, 250) == ""

    drag(view, (100, 0), (150, -40))  # moving parts does not change the circuit
    assert window.simulation.has_valid_results
    assert "I = 5 mA" in probe(view, 150, -40)
    view.schematic.update_item(part(view, "R1").id, "Value", lambda c: setattr(c, "value", "3k"))
    assert not window.simulation.has_valid_results and probe(view, 150, -40) == ""
    window.undo_action.trigger()
    assert "I = 5 mA" in probe(view, 150, -40), "valid again"


@pytest.mark.ngspice
def test_live_value_change_in_real_time_mode(qtbot: QtBot, real_window: MainWindow) -> None:
    window = real_window
    view = fill(window, divider())
    window.step_field.setText("50u")
    window.realtime_action.trigger()
    wait_state(qtbot, window, SimulationState.RUNNING)
    assert window.pause_action.isEnabled()
    qtbot.waitUntil(lambda: "I = 5 mA" in probe(view, 100, 0), timeout=5000)
    view.schematic.update_item(part(view, "R1").id, "Value", lambda c: setattr(c, "value", "4k"))
    qtbot.waitUntil(lambda: "I = 2 mA" in view.probe_text, timeout=5000)  # updated by the timer
    time = window.simulation.simulated_time
    assert time is not None and time > 0

    window.pause_action.trigger()
    wait_state(qtbot, window, SimulationState.PAUSED)
    assert window.pause_action.text() == "Resume"
    window.pause_action.trigger()
    wait_state(qtbot, window, SimulationState.RUNNING)
    later = window.simulation.simulated_time
    assert later is not None and later >= time, "the simulation continues where it was"

    with window.document.edit(view.schematic.sheet_name, "Add") as sheet:
        sheet.place(S["resistor"], P(300, 0))
    assert not window.simulation.has_valid_results
    assert "Restart the simulation" in window.log.toPlainText()
    window.stop_action.trigger()
    wait_state(qtbot, window, SimulationState.FINISHED)
    assert not window.stop_action.isEnabled()


@pytest.mark.ngspice
def test_transient_from_a_directive_and_errors(qtbot: QtBot, real_window: MainWindow) -> None:
    window = real_window
    sheet = divider()
    directive = sheet.add_text(".tran 1u 1m", P(0, 200))
    view = fill(window, sheet)
    window.run_action.trigger()
    wait_state(qtbot, window, SimulationState.FINISHED)
    assert window.simulation.simulated_time == pytest.approx(1e-3)
    assert "t = 1 ms" in window._state_label.text()

    view.schematic.update_item(directive.id, "Text", lambda t: setattr(t, "text", ".ac dec 5 1 1k"))
    source = part(view, "V1").id
    view.schematic.update_item(source, "Value", lambda c: setattr(c, "value", "DC 10 AC 1"))
    window.run()
    qtbot.waitUntil(lambda: any(p.is_complex and len(p) for p in window.simulation.plots), timeout=5000)
    assert probe(view, 100, 30) == "out", "AC results have no present value"

    view.schematic.update_item(part(view, "R1").id, "Value", lambda c: setattr(c, "value", "{nonsense}"))
    window.log.clear_log()
    window.run()
    qtbot.waitUntil(lambda: "nonsense" in window.log.toPlainText(), timeout=5000)
    assert not window.simulation.has_valid_results


def test_netlist_dialog(window: MainWindow) -> None:
    fill(window, divider())
    window.show_netlist()
    dialog = window.findChild(QDialog)
    assert dialog is not None
    text = dialog.findChild(QPlainTextEdit)
    assert text is not None and "V1 N001 0 DC 10" in text.toPlainText()
    dialog.close()


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0 V"), (0.0123456, "12.35 mV"), (1000, "1 kV"), (-2.5e-6, "-2.5 \u00b5V"), (999.96, "1 kV"), (5, "5 V"),
     (1e-20, "1.000e-20 V"), (3e-12, "3 pV"), (float("inf"), "inf V"), (0.001, "1 mV")],
)  # fmt: skip
def test_format_quantity(value: float, text: str) -> None:
    assert format_quantity(value, "V") == text


def test_large_sheet_is_responsive(window: MainWindow, qtbot: QtBot) -> None:
    """A generous limit, to catch quadratic behaviour rather than slow machines."""
    import time

    sheet = Schematic("large")
    for index in range(400):
        x, y = index % 20 * 100, index // 20 * 100
        sheet.place(S["resistor"], P(x, y))
        sheet.add_wire(P(x, y + 30), P(x, y + 70))
    begin = time.perf_counter()
    view = fill(window, sheet)
    assert isinstance(view.schematic, SchematicScene)
    assert any(isinstance(item, WireItem) for item in view.schematic.items())
    view.schematic.select([part(view, "R1").id])
    view.schematic.move_selection(P(10, 0))
    assert time.perf_counter() - begin < 5


def test_other_programs_files(window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "divider.cir"
    source.write_text("divider\nV1 in 0 10\nR1 in out 1k tol=5\nR2 out 0 1k\n.op\n.end\n")
    dialog = main_window_module.QFileDialog
    monkeypatch.setattr(dialog, "getOpenFileName", lambda *_args: (str(source), ""))
    window.open_project()
    sheet = window.document.project.root_sheet
    assert {"V1", "R1", "R2"} <= {part.reference for part in sheet.components.values()}
    assert window.document.title == "divider" and window.document.path is None
    assert window.document.is_modified, "it must not be lost without a question"
    actions = {action.text().split("\u2026")[0]: action for action in window.export_menu.actions()}
    assert "Multisim design" not in actions, "it can only be read"
    for name, suffix in (("LTspice schematic", ".asc"), ("QSPICE schematic", ".qsch"), ("KiCad schematic", ".kicad_sch"),
                         ("Qucs-S schematic", ".sch"), ("Micro-Cap circuit", ".cir"), ("SPICE netlist", ".cir")):  # fmt: skip
        monkeypatch.setattr(dialog, "getSaveFileName", lambda *_args, name=name: (str(tmp_path / f"out {name}"), ""))
        actions[name].trigger()
        assert window.load(tmp_path / f"out {name}{suffix}"), "the suffix is added"
        assert len(window.document.project.root_sheet.components) >= 3
    window.document.save(tmp_path / "saved.osim")
    assert not window.document.is_modified


def test_a_new_project_replaces_all_sheets(window: MainWindow) -> None:
    fill(window, attenuator_project())
    assert window.tabs.count() > 1
    window.show_sheet(next(name for name in window.document.project.sheets if name != window.document.project.root))
    window.document.new()  # an exception in a slot fails the test
    assert window.tabs.count() == 1


def test_import_errors_and_internal_attributes(
    qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(main_window_module.QMessageBox, "critical", lambda *args: messages.append(args[2]))
    broken = tmp_path / "broken.asc"
    broken.write_text("nonsense")
    before = window.document.project
    assert not window.load(broken) and not window.load(tmp_path / "missing.qsch") and len(messages) == 2
    assert window.document.project is before

    sheet = Schematic("Main")
    resistor = sheet.place(S["resistor"], P(0, 0))
    resistor.attributes = {"_ltspice": "{}", "maker": "Acme"}
    view = fill(window, sheet)
    click(view, 0, 0)
    qtbot.waitUntil(lambda: window.properties.findChild(QTableWidget, "Attributes") is not None)
    table = window.properties.field("Attributes")
    assert isinstance(table, QTableWidget)
    names = [item.text() for row in range(table.rowCount()) if (item := table.item(row, 0))]
    assert names == ["maker"], "what importers store is of no use to people"
    value = table.item(0, 1)
    assert value is not None
    value.setText("Other")
    assert part(view, resistor.reference).attributes == {"_ltspice": "{}", "maker": "Other"}
