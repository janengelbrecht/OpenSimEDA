"""Backups, recovery, error reports, printing and the windows that go with them."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox

import core.library
from core.error_report import anonymous, packed
from core.locked import is_locked
from core.models import Point, Project, Schematic
from core.production import CHIP, FOOTPRINT, IN_BOM, PINS
from core.symbols import BUILTIN_SYMBOLS
from tests.test_locked import SECRET, exercise
from tests.test_production import amplifier
from tests.test_ui import fill, settings, view_of, window  # noqa: F401
from tools.library_sources import CLOSED, FREE, SILENT, notices, terms_of
from ui.autosave import Autosave, RecoveryDialog, forget, left_backups
from ui.dialogs import ErrorReportDialog, LockDialog
from ui.document import Document
from ui.main_window import MainWindow
from ui.production import ProductionDialog
from ui.report import sheet_picture

ROOT = Path(__file__).resolve().parent.parent


def changed() -> Document:
    document = Document()
    with document.edit(document.project.root, "Place") as sheet:
        sheet.place(BUILTIN_SYMBOLS["resistor"], Point(0, 0), value="47k")
    return document


def test_a_backup_exists_only_while_something_is_unsaved(tmp_path: Path) -> None:
    document = changed()
    saver = Autosave(document, tmp_path / "backup", lambda: None)
    saver.run()
    assert "47k" in saver.file.read_text("utf-8")
    assert left_backups(tmp_path / "backup") == []  # its program still runs
    document.save(tmp_path / "a.osim")
    assert not saver.file.exists()
    saver.run()
    assert not saver.file.exists()
    with document.edit(document.project.root, "Place") as sheet:
        sheet.place(BUILTIN_SYMBOLS["resistor"], Point(100, 0))
    saver.run()
    assert json.loads(saver.file.read_text("utf-8"))["path"] == str(tmp_path / "a.osim")
    saver.close()
    assert list((tmp_path / "backup").iterdir()) == []


def test_the_work_of_a_killed_program_is_found(tmp_path: Path) -> None:
    script = (
        "import sys, time; from pathlib import Path; from PySide6.QtCore import QCoreApplication\n"
        "from tests.test_safety import changed; from ui.autosave import Autosave\n"
        "app = QCoreApplication([]); saver = Autosave(changed(), Path(sys.argv[1]), lambda: None); saver.run()\n"
        "print('ready', flush=True); time.sleep(60)"
    )
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        assert left_backups(tmp_path) == []
    finally:
        process.kill()
        process.communicate()
    (backup,) = left_backups(tmp_path)
    assert backup.title == "Untitled" and backup.path is None
    assert [part.value for part in backup.project().root_sheet.components.values()] == ["47k"]
    forget(backup)
    assert list(tmp_path.iterdir()) == []


def leave(window: MainWindow, path: str = "") -> Path:  # noqa: F811
    window.backup_folder.mkdir(parents=True, exist_ok=True)
    file = window.backup_folder / "old.json"
    project = Project.single(amplifier())
    file.write_text(json.dumps({"version": 1, "title": "mine", "path": path, "project": project.to_dict()}), "utf-8")
    return file


@pytest.mark.standard_library
def test_unsaved_work_is_offered(window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: F811
    assert not window.offer_backups()
    file = leave(window, str(tmp_path / "mine.osim"))
    monkeypatch.setattr(RecoveryDialog, "exec", lambda _self: QDialog.DialogCode.Rejected)
    assert not window.offer_backups() and file.exists()
    monkeypatch.setattr(RecoveryDialog, "exec", lambda _self: QDialog.DialogCode.Accepted)
    assert window.offer_backups()
    assert window.document.is_modified and window.document.path == tmp_path / "mine.osim"
    assert view_of(window).schematic.sheet.find_component("Q1") is not None
    assert not file.exists() and window.autosave.file.exists()
    window.document.save()
    assert not window.autosave.file.exists()


@pytest.mark.standard_library
def test_a_damaged_backup_does_no_harm(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    file = leave(window)
    file.write_text("{", "utf-8")
    assert left_backups(window.backup_folder) == []
    file.write_text('{"title": "x", "project": {"sheets": 3}}', "utf-8")
    monkeypatch.setattr(RecoveryDialog, "exec", lambda _self: QDialog.DialogCode.Accepted)
    told: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: told.append(args[2]))
    assert not window.offer_backups() and told and file.exists()
    dialog = RecoveryDialog(left_backups(window.backup_folder), window)
    dialog.delete_button.click()
    assert not file.exists() and dialog.chosen is None


def test_names_are_taken_out() -> None:
    home = Path("C:/Users/Jane Doe")
    text = (
        'File "C:\\Users\\Jane Doe\\Desktop\\Client Smith\\amp.osim", line 3\n'
        'File "c:/users/jane doe/venv/Lib/site-packages/numpy/x.py"\n'
        f'File "{ROOT / "ui" / "view.py"}", line 5\n'
        "'C:\\\\Users\\\\Jane Doe\\\\secret.txt' on JANE-PC by Jane Doe"
    )
    found = anonymous(text, "Jane Doe", home, "JANE-PC")
    assert "ane" not in found and "Smith" not in found and "secret" not in found and "amp" not in found
    assert "numpy" in found and "line 3" in found and "<program>" in found and "view.py" in found


@pytest.mark.standard_library
def test_the_error_report(window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: F811
    fill(window, amplifier())

    def accept(dialog: ErrorReportDialog) -> int:
        dialog.circuit_box.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ErrorReportDialog, "exec", accept)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(tmp_path / "r"), "ZIP files (*.zip)"))
    assert window.pack_error_report()
    with zipfile.ZipFile(tmp_path / "r.zip") as archive:
        assert set(archive.namelist()) == {"report.txt", "circuit.osim"}
        assert "Python" in archive.read("report.txt").decode()
        assert Project.from_dict(json.loads(archive.read("circuit.osim"))).root_sheet.find_component("Q1") is not None
    with zipfile.ZipFile(io.BytesIO(packed("x"))) as archive:
        assert archive.namelist() == ["report.txt"]


def test_locking_in_the_window(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    view = fill(window, exercise())

    def select() -> None:
        part = view_of(window).schematic.sheet.find_component("X1")
        assert part is not None
        view_of(window).schematic.select([part.id])

    def type_in(dialog: LockDialog) -> int:
        dialog.password_field.setText(SECRET)
        assert not dialog._accept.isEnabled()
        dialog.again_field.setText(SECRET)
        assert dialog._accept.isEnabled()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(LockDialog, "exec", type_in)
    assert not window.lock_block()  # nothing is selected
    select()
    assert window.lock_block() and window.tabs.count() == 1
    part = view.schematic.sheet.find_component("X1")
    assert part is not None and is_locked(part)
    select()
    told: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: told.append(args[2]))
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("no", True))
    assert not window.unlock_block() and "wrong" in told[0]
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: (SECRET, True))
    assert window.unlock_block() and window.tabs.count() == 2


@pytest.mark.standard_library
def test_the_production_window(window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: F811
    fill(window, amplifier())
    dialog = ProductionDialog(window.document, window._save_parts_list, window._save_board, window)
    assert "no footprint" in dialog.findings.toPlainText()
    dialog.fill_in()
    assert "Everything" in dialog.findings.toPlainText()
    sheet = window.document.project.root_sheet
    part = sheet.find_component("Q1")
    assert part is not None and part.attributes[PINS] == "1 2 3" and "TO-92" in part.attributes[FOOTPRINT]
    row = next(row for row in range(dialog.table.rowCount()) if dialog.table.item(row, 0).text() == "R1")
    dialog.table.item(row, 0).setCheckState(Qt.CheckState.Unchecked)
    dialog.table.item(row, 4).setText(" U1 ")
    resistor = sheet.find_component("R1")
    assert resistor is not None and resistor.attributes[IN_BOM] == "no" and resistor.attributes[CHIP] == "U1"
    window.document.undo_stack.undo()
    resistor = sheet.find_component("R1")
    assert resistor is not None and CHIP not in resistor.attributes
    for name, chosen, press in (("p", "Excel (*.xlsx)", dialog.list_button.click), ("n", "KiCad netlist (*.net)", None)):
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_, name=name, chosen=chosen: (str(tmp_path / name), chosen))
        if press is not None:
            press()
        else:
            dialog.board_button.menu().actions()[0].trigger()
    assert (tmp_path / "p.xlsx").read_bytes()[:2] == b"PK" and "TO-92" in (tmp_path / "n.net").read_text("utf-8")
    dialog.close()


@pytest.mark.standard_library
def test_pictures_go_to_the_clipboard_and_the_printer(window: MainWindow, tmp_path: Path) -> None:  # noqa: F811
    assert not window.copy_sheet() and not window.copy_graph() and not window.print_picture()
    fill(window, amplifier())
    assert window.copy_sheet()
    data = QApplication.clipboard().mimeData()
    assert b"<svg" in bytes(data.data("image/svg+xml").data()) and isinstance(data.imageData(), QImage)
    picture = sheet_picture(window.document.project, "Main")
    assert picture is not None
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "a.pdf"))
    picture.print_on(printer)
    assert (tmp_path / "a.pdf").read_bytes().startswith(b"%PDF")


def test_a_portable_program_keeps_everything_with_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OPENSIMEDA_LIBRARY")
    monkeypatch.setattr(core.library, "__file__", str(tmp_path / "core" / "library.py"))
    assert core.library.portable_folder() is None
    (tmp_path / "portable").touch()
    assert core.library.user_folder() == tmp_path / "user" / "library"


def test_an_old_backup_from_another_computer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saver = Autosave(changed(), tmp_path, lambda: None)
    saver.run()
    assert left_backups(tmp_path) == []
    monkeypatch.setattr("ui.autosave.QSysInfo.machineHostName", lambda: "another")
    assert left_backups(tmp_path) == []
    old = time.time() - 3600
    os.utime(saver.file, (old, old))
    assert len(left_backups(tmp_path)) == 1
    saver.close()


def test_the_terms_of_a_model_are_those_near_it() -> None:
    lines = ["* Copyright A. All rights reserved.", ".model A D(IS=1f)", "", "* (C) B", "* The file may be copied, and distributed",
             ".subckt B 1 2", "R1 1 2 1", ".ends", "* nothing", ".model C D(IS=1f)"] + [""] * 3  # fmt: skip
    top = [""] * 50
    assert terms_of(notices(top + lines, "A")) is CLOSED
    assert terms_of(notices(top + lines, "B")) is FREE
    assert terms_of(notices(top + lines, "C")) is SILENT


def test_an_empty_sheet_is_no_reason_for_a_backup(window: MainWindow) -> None:  # noqa: F811
    fill(window, Schematic("Main"))
    window.autosave.run()
    assert not window.autosave.file.exists()
