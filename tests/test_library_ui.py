"""GUI tests of the library panel, the model field and the dialogs for models."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton
from pytestqt.qtbot import QtBot

from core.engine.bindings import NgspiceLibrary
from core.library import definitions, model_text
from core.models import Component, Point, Schematic
from core.symbols import BUILTIN_SYMBOLS as S
from tests.fake_ngspice import FakeNgspice
from tests.test_library import AMPLIFIER
from tests.test_ui import close, fill, make_window, part, view_of
from ui import main_window as main_window_module
from ui.main_window import MainWindow
from ui.model_dialogs import ImportModelDialog, MakeModelDialog
from ui.theme import DARK
from ui.view import SYMBOL_FORMAT, SchematicView


@pytest.fixture
def window(qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MainWindow]:
    monkeypatch.setenv("OPENSIMEDA_LIBRARY", str(tmp_path / "own"))
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


def drop(view: SchematicView, data: QMimeData, x: float = 40, y: float = 40) -> None:
    place = QPointF(view.mapFromScene(QPointF(x, y)))
    view.dropEvent(QDropEvent(place, Qt.DropAction.CopyAction, data, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))


def model_field(window: MainWindow) -> QPlainTextEdit:
    field = window.properties.field("Model")
    assert isinstance(field, QPlainTextEdit)
    return field


def enter_model(qtbot: QtBot, window: MainWindow, component: Component, text: str) -> None:
    """Type a model and leave the field."""
    view_of(window).schematic.select([component.id])
    window.properties.rebuild()
    field = model_field(window)
    field.setPlainText(text)
    field.document().setModified(True)
    field.setFocus()
    view_of(window).setFocus()
    if field.document().isModified():  # the platform has no focus to lose
        field.edited.emit(text)
    qtbot.wait(20)


# -- library ----------------------------------------------------------------------------------------- #


@pytest.mark.standard_library
def test_search_and_place_a_part(window: MainWindow) -> None:
    window.library.filter_field.setText("lm 358n")
    assert window.library.visible_parts == ["LM358"] and window.library.visible_symbols == []
    QTest.keyClick(window.library.filter_field, Qt.Key.Key_Return)
    tool = view_of(window).schematic.tool
    assert tool.name == "place"
    tool.press(QPointF(0, 0))
    placed = part(view_of(window), "U1")
    assert placed.value == "LM358" and ".SUBCKT LM358" in model_text(placed).upper()


@pytest.mark.standard_library
def test_drag_a_part(window: MainWindow) -> None:
    data = QMimeData()
    data.setData(SYMBOL_FORMAT, b"part:2N2222")
    drop(view_of(window), data)
    assert part(view_of(window), "Q1").value == "2N2222"


def test_indexed_models_are_found(qtbot: QtBot, window: MainWindow, tmp_path: Path) -> None:
    folder = tmp_path / "many"
    folder.mkdir()
    (folder / "x.lib").write_text(".model ZX9000 NPN(BF=77)\n", "utf-8")
    window.start_index(folder)
    qtbot.waitUntil(lambda: window._index_worker is None, timeout=5000)
    assert "1 models can be searched" in window.log.toPlainText()
    window.library.filter_field.setText("zx9000")
    qtbot.waitUntil(lambda: len(window.library.found_entries) == 1)
    QTest.keyClick(window.library.filter_field, Qt.Key.Key_Return)
    view_of(window).schematic.tool.press(QPointF(0, 0))
    assert "BF=77" in model_text(part(view_of(window), "Q1"))


# -- the model field ------------------------------------------------------------------------------------ #


def test_type_a_model(qtbot: QtBot, window: MainWindow) -> None:
    sheet = Schematic("Main")
    sheet.place(S["custom4"], Point(0, 0))
    view = fill(window, sheet)
    custom = part(view, "U1")
    enter_model(qtbot, window, custom, ".subckt FILTER 1 2 3 4\nR1 1 3 1k\nC1 3 4 1n\nR2 2 4 1\n.ends")
    assert part(view, "U1").value == "FILTER" and "C1 3 4 1n" in model_text(part(view, "U1"))
    window.document.undo_stack.undo()
    assert part(view, "U1").value == "CUSTOM4"


def test_mistake_keeps_the_text(qtbot: QtBot, window: MainWindow) -> None:
    sheet = Schematic("Main")
    sheet.place(S["custom2"], Point(0, 0))
    view = fill(window, sheet)
    text = ".subckt BAD 1 2\nR1 1 2 1k"
    enter_model(qtbot, window, part(view, "U1"), text)
    window.properties.rebuild()
    problem = window.properties.field("ModelProblem")
    assert isinstance(problem, QLabel) and "no .ends" in problem.text()
    assert model_field(window).toPlainText() == text and part(view, "U1").value == "CUSTOM2"
    enter_model(qtbot, window, part(view, "U1"), text + "\n.ends")
    window.properties.rebuild()
    assert part(view, "U1").value == "BAD" and not window.properties.findChild(QLabel, "ModelProblem").text()


@pytest.mark.standard_library
def test_value_finds_its_model(qtbot: QtBot, window: MainWindow) -> None:
    sheet = Schematic("Main")
    sheet.place(S["npn"], Point(0, 0))
    view = fill(window, sheet)
    view.schematic.select([part(view, "Q1").id])
    window.properties.rebuild()
    value = window.properties.field("Value")
    assert isinstance(value, QLineEdit)
    value.selectAll()
    QTest.keyClicks(value, "bc547")
    QTest.keyClick(value, Qt.Key.Key_Return)
    assert part(view, "Q1").value == "BC547" and "BC547" in model_text(part(view, "Q1"))


def test_save_to_the_library_and_remove(qtbot: QtBot, window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    sheet = Schematic("Main")
    sheet.place(S["diode"], Point(0, 0))
    view = fill(window, sheet)
    enter_model(qtbot, window, part(view, "D1"), ".model D77 D(IS=7n)")
    window.properties.rebuild()
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_options: ("D77", True))
    button = window.properties.findChild(QPushButton)
    assert button.isEnabled()
    button.click()
    assert window.parts.is_own(window.parts["D77"]) and "D77" in window.library.visible_parts
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    window.remove_part("D77")
    assert "D77" not in window.library.visible_parts


# -- files -------------------------------------------------------------------------------------------------- #


def drop_file(qtbot: QtBot, window: MainWindow, path: Path) -> None:
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(path))])
    drop(view_of(window), data)
    qtbot.wait(20)


def test_dropped_model_file(
    qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "amp.lib"
    path.write_text(AMPLIFIER + ".subckt BROKEN 1 2\n", "utf-8")
    dialogs: list[ImportModelDialog] = []

    def accept(dialog: ImportModelDialog) -> int:
        dialogs.append(dialog)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ImportModelDialog, "exec", accept)
    drop_file(qtbot, window, path)
    placed = part(view_of(window), "U1")
    assert placed.position == Point(40, 40) and placed.value == "MYAMP" and ".param gain" in model_text(placed)
    assert "MYAMP" in window.parts and "BROKEN" in window.log.toPlainText() and len(dialogs) == 1


def test_dropped_circuit_is_opened(qtbot: QtBot, window: MainWindow, tmp_path: Path) -> None:
    path = tmp_path / "circuit.cir"
    path.write_text("title\nV1 a 0 1\nR1 a 0 1k\n.end\n", "utf-8")
    drop_file(qtbot, window, path)
    assert {item.reference for item in view_of(window).schematic.sheet.components.values()} >= {"V1", "R1"}


def test_file_without_models(
    window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: messages.append(text))
    path = tmp_path / "empty.lib"
    path.write_text("nothing here\n", "utf-8")
    window.import_model_file(path)
    path.write_text(".subckt A 1 2\nR1 1 2 1\n", "utf-8")
    window.import_model_file(path)
    window.import_model_file(tmp_path / "gone.lib")
    assert "no .model" in messages[0] and "no .ends" in messages[1] and len(messages) == 3


def test_pins_can_be_mapped(qtbot: QtBot) -> None:
    text = ".subckt T1 1 2 3\nQ1 3 1 2 QX\n.model QX NPN\n.ends"
    dialog = ImportModelDialog(definitions(text), text, "t.lib", DARK)
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog.part.symbol == "npn" and dialog.order == (1, 2, 3)
    dialog.assign(0, 2)  # node 1 is the base
    assert dialog.order == (2, 1, 3)
    dialog.pin_table.setCurrentCell(1, 0)
    place = dialog.preview.pin_place(3).toPoint()  # node 2 is the emitter
    QTest.mouseClick(dialog.preview, Qt.MouseButton.LeftButton, pos=place)
    assert dialog.order == (2, 3, 1) and not dialog.preview.grab().isNull()
    symbol = dialog.part.symbol_def()
    assert [pin.name for pin in symbol.ordered_pins] == ["B", "E", "C"]
    dialog.symbol_field.setCurrentIndex(dialog.symbol_field.findData(""))
    assert dialog.pin_table.rowCount() == 0 and [pin.name for pin in dialog.part.symbol_def().ordered_pins] == ["1", "2", "3"]
    dialog.name_field.clear()
    assert "needs a name" in dialog.problem.text()


def test_import_dialog_filters_and_shows_all(qtbot: QtBot) -> None:
    dialog = ImportModelDialog(definitions(AMPLIFIER), AMPLIFIER, "a.lib", DARK, "OTHER")
    qtbot.addWidget(dialog)
    assert dialog.definition.name == "OTHER" and dialog.part.symbol == "npn"
    dialog.filter_field.setText("amp")
    assert [dialog.list.item(row).isHidden() for row in range(3)] == [False, False, True]


def test_make_model(qtbot: QtBot, window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = MakeModelDialog(DARK)
    qtbot.addWidget(dialog)
    for row in range(dialog.type_field.count()):
        dialog.type_field.setCurrentIndex(row)
        assert dialog.problem.text() == "" and dialog.text_view.toPlainText(), dialog.type_field.currentText()
    dialog.type_field.setCurrentIndex(0)
    dialog.figures["vf"].setText("4k7")
    assert "not a number" in dialog.problem.text()

    monkeypatch.setattr(main_window_module, "MakeModelDialog", _MadeDiode)
    window.make_model_action.trigger()
    view_of(window).schematic.tool.press(QPointF(0, 0))
    assert part(view_of(window), "D1").value == "LED9" and "LED9" in window.parts


class _MadeDiode(MakeModelDialog):
    """The dialog as filled in by a user."""

    def exec(self) -> int:
        self.name_field.setText("LED9")
        self.figures["vf"].setText("1.8")
        self.figures["vf_high"].setText("2.4")
        return QDialog.DialogCode.Accepted