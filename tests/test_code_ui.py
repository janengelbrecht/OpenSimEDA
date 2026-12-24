"""The editor of code blocks, and the question before foreign code runs."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QPointF, QSettings
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from core.code import security
from core.code.blocks import source_of
from core.code.compilers import CodeMessage
from core.code.examples import TEMPLATES
from core.code.security import digest, is_approved
from core.engine.bindings import NgspiceLibrary
from core.engine.session import SimulationState
from core.models import Component
from tests.fake_ngspice import FakeNgspice
from tests.test_code_blocks import GAIN, sheet_with_block
from tests.test_ui import close, make_window, view_of
from ui.code_blocks import CodeDialog
from ui.main_window import MainWindow
from ui.theme import DARK, LIGHT


@pytest.fixture(autouse=True)
def nothing_approved() -> Iterator[None]:
    security.forget()
    yield
    security.forget()


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def window(qtbot: QtBot, settings: QSettings) -> Iterator[MainWindow]:
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


def block_of(window: MainWindow) -> Component:
    return next(part for part in window.document.project.root_sheet.components.values() if part.reference == "U1")


def messages(dialog: CodeDialog) -> list[str]:
    return [dialog.messages.item(row).text() for row in range(dialog.messages.count())]


def test_pins_follow_the_text(qtbot: QtBot) -> None:
    dialog = CodeDialog(DARK)
    qtbot.addWidget(dialog)
    dialog.editor.setPlainText(GAIN)
    dialog.read()
    assert dialog.preview.symbol is not None
    assert [pin.name for pin in dialog.preview.symbol.ordered_pins] == ["u", "clk", "y", "q"]
    dialog.editor.setPlainText("OUTPUTS = ['y']\ndef step(t, u)\n    return u")
    dialog.read()
    assert messages(dialog)[0].startswith("Line 2: ") and len(dialog.editor.extraSelections()) == 1
    dialog.accept()
    assert dialog.component is None


@pytest.mark.parametrize("theme", [DARK, LIGHT])
def test_every_language_has_colours_and_an_example(qtbot: QtBot, theme: object) -> None:
    dialog = CodeDialog(theme)  # type: ignore[arg-type]
    qtbot.addWidget(dialog)
    for row in range(dialog.language_field.count()):
        dialog.language_field.setCurrentIndex(row)
        assert dialog.source == next(iter(TEMPLATES[dialog.language].values())) and dialog.found is not None
        formats = [entry for number in range(6) for entry in dialog.editor.document().findBlockByNumber(number).layout().formats()]
        assert formats
    dialog.editor.setPlainText("module m(output q); assign q = 1; endmodule // own")
    dialog.language_field.setCurrentIndex(0)
    assert "own" in dialog.source  # what the user has written is kept


def test_check_reports_in_the_background(qtbot: QtBot, monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = CodeDialog(DARK)
    qtbot.addWidget(dialog)
    dialog.editor.setPlainText("OUTPUTS = ['y']\n\ndef step(time, u):\n    return u\n")
    dialog.check()
    assert not dialog.check_button.isEnabled()
    qtbot.waitUntil(dialog.check_button.isEnabled, timeout=20_000)
    assert messages(dialog) == ["No mistakes were found."]
    dialog.show_messages([CodeMessage(3, "wrong"), CodeMessage(0, "also wrong")])
    dialog._go_to(dialog.messages.item(0))
    assert dialog.editor.textCursor().blockNumber() == 2 and messages(dialog) == ["Line 3: Wrong", "Also wrong"]


def test_place_and_change_a_block(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CodeDialog, "exec", lambda self: (self.accept(), QDialog.DialogCode.Accepted)[1])
    window.new_code_block()
    scene = view_of(window).schematic
    scene.tool.press(QPointF(200, 200))
    scene.tool.press(QPointF(600, 200))
    scene.set_tool()
    parts = list(scene.sheet.components.values())
    assert [part.reference for part in parts] == ["U1", "U2"]
    assert source_of(parts[0]) == source_of(parts[1]) and parts[1].params == parts[0].params
    assert is_approved(digest(*source_of(parts[0])))

    def change(dialog: CodeDialog) -> QDialog.DialogCode:
        dialog.editor.setPlainText(GAIN)
        dialog.accept()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CodeDialog, "exec", change)
    window._activate_item(parts[0].id)
    changed = scene.sheet.components[parts[0].id]
    assert source_of(changed) == ("python", GAIN) and len(changed.symbol.pins) == 4
    window.document.undo_stack.undo()
    assert source_of(scene.sheet.components[parts[0].id]) == source_of(parts[1])


def test_foreign_code_asks_first(qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "theirs.osim"
    sheet_with_block().save(path)
    asked: list[str] = []
    answer = QMessageBox.ButtonRole.RejectRole

    def respond(box: QMessageBox) -> int:
        asked.append(box.informativeText() + box.detailedText())
        button = next(b for b in box.buttons() if box.buttonRole(b) == answer)
        monkeypatch.setattr(box, "clickedButton", lambda: button)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", respond)
    assert window.load(path) and not asked
    window.run()
    assert len(asked) == 1 and "U1 (Python)" in asked[0] and "return gain * u" in asked[0]
    assert "not been approved" in window.log.toPlainText() and window.simulation.state is SimulationState.IDLE
    window.run_realtime()
    assert len(asked) == 2 and not is_approved(digest("python", GAIN))
    answer = QMessageBox.ButtonRole.AcceptRole
    window.run()
    qtbot.waitUntil(lambda: window.simulation.state is SimulationState.FINISHED, timeout=20_000)
    assert len(asked) == 3
    security.forget()
    security.approve(window.guard._stored)  # as when the program starts again
    window.run()
    assert len(asked) == 3


def test_looking_at_foreign_code_does_not_approve_it(
    qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "theirs.osim"
    sheet_with_block().save(path)
    assert window.load(path)
    dialog = CodeDialog(DARK, block_of(window))
    qtbot.addWidget(dialog)
    assert dialog.is_foreign
    dialog.check()
    qtbot.waitUntil(dialog.check_button.isEnabled, timeout=20_000)
    dialog.accept()
    assert dialog.component is not None and not is_approved(digest("python", GAIN))
