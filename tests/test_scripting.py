"""Scripts: the process that runs them, and the console."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QInputDialog, QMessageBox
from pytestqt.qtbot import QtBot

from core.api import Circuit
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.models import Project
from core.script_examples import EXAMPLES
from core.script_host import ANSWER_MARK, Host, parse_answer, serve
from tests.fake_ngspice import FakeNgspice
from tests.test_api import low_pass
from tests.test_ui import close, fill, make_window
from ui.console import CodeEditor
from ui.main_window import MainWindow
from ui.script_process import ScriptProcess
from ui.theme import DARK, LIGHT


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def window(qtbot: QtBot, settings: QSettings) -> Iterator[MainWindow]:
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


@pytest.fixture
def ngspice() -> Iterator[None]:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


class Script:
    """Runs code in a host and sorts the answers."""

    def __init__(self) -> None:
        self.answers: list[dict[str, Any]] = []
        self.host = Host(lambda answer: self.answers.append(json.loads(json.dumps(answer))))

    def run(self, code: str, project: Project | None = None, **more: Any) -> dict[str, Any]:
        self.answers.clear()
        self.host.handle({"action": "run", "code": code, "project": (project or low_pass()).to_dict(), **more})
        assert self.answers[-1]["done"]
        return self.answers[-1]

    @property
    def output(self) -> str:
        return "".join(answer["output"] for answer in self.answers if "output" in answer)

    @property
    def plots(self) -> list[dict[str, Any]]:
        return [answer["plot"] for answer in self.answers if "plot" in answer]


# -- the host --------------------------------------------------------------------- #


def test_the_last_expression_is_shown_and_names_are_kept() -> None:
    script = Script()
    assert script.run("a = 6\na * 7")["error"] == "" and script.output == "42\n"
    script.run("print(a)\nNone")
    assert script.output == "6\n"
    script.run("")
    assert script.output == ""


def test_changes_come_back() -> None:
    script = Script()
    done = script.run('circuit["R1"].value = 2200\ncircuit')
    assert Circuit(Project.from_dict(done["project"]))["R1"].value == "2.2k"
    assert "R1" in script.output


def test_errors_show_the_line_of_the_script() -> None:
    script = Script()
    error = script.run("x = 1\nx / 0", name="mine")["error"]
    assert "ZeroDivisionError" in error and '"<mine>", line 2' in error and "x / 0" in error and "script_host" not in error
    assert "SyntaxError" in script.run("for")["error"]
    assert script.run('\ncircuit["R7"]')["error"] == "line 2: there is no part called R7"
    assert script.run("raise SystemExit")["error"] == ""
    assert "EOFError" in script.run("input()")["error"]
    assert "KeyboardInterrupt" in script.run("raise KeyboardInterrupt")["error"]


def test_error_stream_and_endless_output() -> None:
    script = Script()
    script.run("import sys\nprint('oh', file=sys.stderr)")
    assert any(answer.get("is_error") for answer in script.answers)
    script.run("for _ in range(300): print('x' * 5000)")
    assert len(script.output) < 520_000 and "left out" in script.output


def test_plots_of_numbers() -> None:
    script = Script()
    script.run('plot([1, 2, 3], [4, 5, 6])\nplot([1, 2], [1j, 2], b=[3, 4], x="frequency", title="gain")')
    first, second = script.plots
    assert first == {"title": "Script", "x_name": "x", "x": [1, 2, 3], "columns": {"y": [[4, 5, 6], None]}}
    assert second["columns"] == {"y": [[0, 2], [1, 0]], "b": [[3, 4], None]} and second["title"] == "gain"
    script.run("plot(range(100_000), np.zeros(100_000))")
    assert len(script.plots[0]["x"]) <= 20_000
    for wrong in ("plot()", "plot([1])", "plot([1], [1, 2])", 'plot([1], ["a"])', "plot([1], *[[1]] * 9)"):
        assert script.run(wrong)["error"].startswith("line 1: "), wrong


def test_the_protocol() -> None:
    requests = [json.dumps({"id": 5, "action": "run", "code": "1+1", "project": low_pass().to_dict()}), "",
                json.dumps({"id": 6, "action": "run", "code": "1", "project": {}})]  # fmt: skip
    answers = io.StringIO()
    serve(requests, answers)
    found = [parse_answer(line) for line in answers.getvalue().splitlines()]
    assert [answer["id"] for answer in found if answer] == [5, 5, 6]
    assert found[-1] and "not an OpenSimEDA project" in found[-1]["error"] and found[-1]["project"] is None
    assert parse_answer("Note: from ngspice") is None and answers.getvalue().startswith(ANSWER_MARK)


@pytest.mark.ngspice
def test_simulate_and_plot(ngspice: None) -> None:
    script = Script()
    done = script.run('r = circuit.run(".ac dec 5 10 1k")\nplot(r, "V(out)", "V(in)")')
    assert done["error"] == ""
    assert script.plots[0]["x_name"] == "frequency" and set(script.plots[0]["columns"]) == {"V(out)", "V(in)"}
    assert "name the signals" in script.run('plot(circuit.run(".op"))')["error"]
    assert "V(nowhere)" in script.run('plot(circuit.run(".op"), "V(nowhere)")')["error"]


@pytest.mark.ngspice
def test_search_on_request(ngspice: None) -> None:
    script = Script()
    project = low_pass(".ac dec 20 10 1meg", ".meas ac fc WHEN mag(V(out))=0.70711")
    request = {"action": "optimize", "project": project.to_dict(), "budget": 40,
               "variables": [{"name": "R1", "low": 100, "high": 1e5, "series": "E12"}],
               "goals": [{"measurement": "fc", "kind": "equals", "target": 1e4}]}  # fmt: skip
    script.host.handle(request)
    *_, last, done = script.answers
    assert done["error"] == "" and last["progress"]["values"] == {"R1": 150} and last["progress"]["start"]
    assert Circuit(Project.from_dict(done["project"]))["R1"].value == "150"


@pytest.mark.ngspice
@pytest.mark.parametrize("title", list(EXAMPLES))
def test_examples_work(title: str, ngspice: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    script = Script()
    done = script.run(EXAMPLES[title], low_pass(".ac dec 10 10 1meg", ".meas ac fc WHEN mag(V(out))=0.7071"))
    assert done["error"] == ""
    if title == "Save results to a file":
        assert len((tmp_path / "results.csv").read_text().splitlines()) > 10


# -- the process ----------------------------------------------------------------------- #


def test_a_script_in_its_own_process(qtbot: QtBot) -> None:
    process = ScriptProcess()
    said: list[str] = []
    process.output.connect(lambda text, _error: said.append(text))
    with qtbot.waitSignal(process.finished, timeout=20_000) as done:
        process.start(low_pass(), {"action": "run", "code": "print('æøå €')"})
        assert process.is_busy
        with pytest.raises(RuntimeError):
            process.start(low_pass(), {"action": "run", "code": ""})
    assert done.args[0] == "" and "".join(said) == "æøå €\n"
    with qtbot.waitSignal(process.finished, timeout=20_000) as done:
        process.start(low_pass(), {"action": "run", "code": "while True: pass"})
        qtbot.wait(100)
        process.stop()
    assert done.args == ["Stopped.", None] and not process.is_busy
    with qtbot.waitSignal(process.finished, timeout=20_000) as done:
        process.start(low_pass(), {"action": "run", "code": "import os; os._exit(3)"})
    assert "unexpectedly" in done.args[0]
    with qtbot.waitSignal(process.finished, timeout=20_000) as done:
        process.start(low_pass(), {"action": "run", "code": "1"})
    assert done.args[0] == ""
    process.close()


def test_a_process_that_cannot_start(qtbot: QtBot) -> None:
    process = ScriptProcess(command=["there-is-no-such-program"])
    with qtbot.waitSignal(process.finished, timeout=5000):
        process.start(low_pass(), {"action": "run", "code": "1"})
    assert not process.is_busy


# -- the console ------------------------------------------------------------------------- #


def run(qtbot: QtBot, window: MainWindow, line: str) -> str:
    """Type a line and return the output it gives."""
    console = window.console
    console.clear_output()
    with qtbot.waitSignal(console.process.finished, timeout=20_000):
        console.input.setText(line)
        QTest.keyClick(console.input, Qt.Key.Key_Return)
    return console.output.toPlainText()


def test_a_line_changes_the_drawing_as_one_step(qtbot: QtBot, window: MainWindow) -> None:
    fill(window, low_pass())
    text = run(qtbot, window, 'circuit["R1"].value = 330; circuit["C1"].value = "1u"')
    assert text.startswith(">>> circuit")
    sheet = window.document.project.root_sheet
    values = lambda: [part.value for part in sheet.components.values()]  # noqa: E731
    assert values() == ["1 AC 1", "330", "1u"]
    window.document.undo_stack.undo()
    assert values() == ["1 AC 1", "1k", "100n"]
    QTest.keyClick(window.console.input, Qt.Key.Key_Up)
    assert window.console.input.text().startswith("circuit[")
    QTest.keyClick(window.console.input, Qt.Key.Key_Down)
    assert window.console.input.text() == ""


def test_edits_in_the_meantime_are_not_lost(qtbot: QtBot, window: MainWindow) -> None:
    fill(window, low_pass())
    sheet = window.document.project.root_sheet
    with qtbot.waitSignal(window.console.process.finished, timeout=20_000):
        window.console.run_line('circuit["R1"].value = 330')
        with window.document.edit("Main", "Edit") as present:
            next(iter(present.components.values())).value = "7"
    assert [part.value for part in sheet.components.values()] == ["7", "1k", "100n"]
    assert "in the meantime" in window.console.output.toPlainText()


def test_plots_go_to_the_viewer(qtbot: QtBot, window: MainWindow) -> None:
    fill(window, low_pass())
    run(qtbot, window, 'plot([10, 100, 1000], gain=[1, 2, 1j], x="frequency", title="Mine")')
    viewer = window.waveforms
    assert viewer.analysis_field.currentText() == "Mine" and viewer.is_logarithmic
    assert [trace.text for trace in viewer.traces] == ["gain"] and not viewer.traces[0].error
    run(qtbot, window, 'plot([0, 1], other=[1, 2], title="Mine")')
    assert viewer.analysis_field.count() == 1 and not viewer.is_logarithmic
    window.document.undo_stack.setClean()
    window.new_project()
    assert viewer.analysis_field.count() == 0 or not viewer.results


def test_scripts_are_saved_with_the_project(qtbot: QtBot, window: MainWindow, tmp_path: Path) -> None:
    console, document = window.console, window.document
    assert not document.is_modified
    QTest.keyClicks(console.editor, "x = 5")
    qtbot.waitUntil(lambda: document.is_modified)
    assert console.script == "script" and document.project.scripts == {"script": "x = 5"}
    QTest.keyClicks(console.editor, "1")
    path = tmp_path / "a.osim"
    assert window._save_to(path) and not document.is_modified
    window.new_project()
    assert console.script == "" and console.editor.toPlainText() == ""
    assert window.load(path)
    assert console.editor.toPlainText() == "x = 51" and not document.is_modified


def test_scripts_can_be_added_renamed_and_deleted(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    console, scripts = window.console, window.document.project.scripts
    console.add_example("Sweep a part")
    console.add_example("Sweep a part")
    assert list(scripts) == ["Sweep a part", "Sweep a part 2"]
    monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("b", True))
    console.rename_script()
    assert list(scripts) == ["Sweep a part", "b"] and console.script == "b" and "Simulates" in console.editor.toPlainText()
    console.add_script()
    assert console.script == "b 2" and console.editor.toPlainText() == ""
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes)
    console.delete_script()
    assert list(scripts) == ["Sweep a part", "b"]


def test_a_script_from_a_file_asks_first(
    qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = low_pass()
    project.scripts["evil"] = "print('ran')"
    path = tmp_path / "theirs.osim"
    project.save(path)
    assert window.load(path)
    console = window.console
    asked: list[str] = []
    answer = QMessageBox.ButtonRole.RejectRole

    def respond(box: QMessageBox) -> int:
        asked.append(box.text())
        button = next(b for b in box.buttons() if box.buttonRole(b) == answer)
        monkeypatch.setattr(box, "clickedButton", lambda: button)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", respond)
    assert not console.run_script() and "ran" not in console.output.toPlainText() and len(asked) == 1
    answer = QMessageBox.ButtonRole.AcceptRole
    with qtbot.waitSignal(console.process.finished, timeout=20_000):
        assert console.run_script()
    assert "ran" in console.output.toPlainText() and len(asked) == 2
    assert window.load(path)
    with qtbot.waitSignal(console.process.finished, timeout=20_000):
        assert console.run_script()  # it is known now
    assert len(asked) == 2
    console.editor.setPlainText("print('changed')")
    answer = QMessageBox.ButtonRole.RejectRole
    assert not console.run_script() and len(asked) == 3
    console.add_example("Read results")
    monkeypatch.setattr(console, "_start", lambda *_a: None)
    assert console.run_script() and len(asked) == 3  # it is the user's own


def test_nothing_to_run(window: MainWindow) -> None:
    said: list[str] = []
    window.console.message.connect(said.append)
    assert not window.console.run_script() and said


def test_the_editor_indents(qtbot: QtBot) -> None:
    editor = CodeEditor(DARK)
    qtbot.addWidget(editor)
    editor.show()
    keys = Qt.Key
    QTest.keyClicks(editor, "if x:")
    QTest.keyClick(editor, keys.Key_Return)
    QTest.keyClicks(editor, "y")
    QTest.keyClick(editor, keys.Key_Return)
    QTest.keyClick(editor, keys.Key_Backspace)
    QTest.keyClicks(editor, "z")
    QTest.keyClick(editor, keys.Key_Tab)
    assert editor.toPlainText() == "if x:\n    y\nz   "
    editor.selectAll()
    QTest.keyClick(editor, keys.Key_Tab)
    assert editor.toPlainText() == "    if x:\n        y\n    z   "
    editor.selectAll()
    QTest.keyClick(editor, keys.Key_Backtab)
    assert editor.toPlainText() == "if x:\n    y\nz   "
    editor.setPlainText("a = '''one\n\ntwo''' + \"b\"  # note\nfor i in range(3e-5): pass")
    editor.set_theme(LIGHT)
    block = editor.document().findBlockByNumber(1)
    assert block.userState() == 1 and block.next().userState() == -1
    colors = {part.format.foreground().color().name() for part in block.next().next().layout().formats()}
    assert {LIGHT.label, LIGHT.symbol, LIGHT.reference} <= colors
    assert not editor.grab().isNull()