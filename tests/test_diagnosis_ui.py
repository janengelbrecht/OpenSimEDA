"""GUI tests of the diagnosis: marks, corrections, explanations and the convergence doctor."""

from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QPointF, QSettings, QUrl
from pytestqt.qtbot import QtBot

from core.doctor import GEAR, Pace
from core.engine.session import SimulationState
from core.models import Diagnostic, Point, Schematic, Severity, SymbolKind
from core.symbols import make_box_symbol
from tests.test_diagnosis import LOAD, SUPPLY, draw
from tests.test_ui import close, fill, make_window, real_window, settings, view_of, window  # noqa: F401
from ui.main_window import MainWindow

FLOATING = [SUPPLY, ("capacitor", "a b", "1n"), ("capacitor", "b 0", "1n")]


def links(window: MainWindow, kind: str) -> list[str]:  # noqa: F811
    """Return the targets of the links of a kind in the log."""
    return re.findall(rf'href="({kind}:[\d.]+)"', window.log.toHtml())


def texts(window: MainWindow) -> str:  # noqa: F811
    return window.log.toPlainText()


def test_check_marks_and_correct(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    view = fill(window, draw(*FLOATING))
    window.check_action.trigger()
    assert "net b has no path" in texts(window)
    (item,) = view.marked
    assert view.marks_at(QPointF(200, 30)) == [item] and not view.marks_at(QPointF(100, 100))
    (fix,) = links(window, "fix")
    window.log._follow(QUrl(fix))
    assert len(view.schematic.sheet.components) == 5  # a resistor and a ground symbol
    qtbot.waitUntil(lambda: view.marked == [], timeout=3000)
    window.document.undo_stack.undo()
    qtbot.wait(400)
    assert len(view.schematic.sheet.components) == 3
    window.log.clear_log()
    window.document.undo_stack.redo()
    window.check_circuit()
    assert "No mistakes were found" in texts(window)


def test_links_lead_to_the_place(window: MainWindow) -> None:  # noqa: F811
    child = draw(("resistor", "x -", "1k"), ("resistor", "x 0", "1k"))
    child.name = "Child"
    child.add_label("x", Point(0, -30))
    root = draw(SUPPLY, LOAD)
    root.place(make_box_symbol("Child", [], [], kind=SymbolKind.BLOCK), Point(600, 0)).sheet = "Child"
    from core.models import Project

    fill(window, Project({"Main": root, "Child": child}, "Main"))
    window.check_circuit()
    window.log._follow(QUrl(links(window, "show")[0]))
    view = view_of(window)
    assert view.schematic.sheet_name == "Child" and view.marked[0].position == Point(0, 30)
    window.show_finding(Diagnostic(Severity.WARNING, "", nets=("a",)))
    assert view_of(window).schematic.sheet_name == "Main"
    window.show_finding(Diagnostic(Severity.WARNING, "", component_id="gone"))


def test_explanation(window: MainWindow) -> None:  # noqa: F811
    fill(window, draw(*FLOATING))
    window.check_circuit()
    window.log._follow(QUrl(links(window, "help")[0]))
    assert window.manual is not None and window.manual.isVisible()
    assert "no path for direct current" in window.manual.text.toPlainText()


def test_an_error_stops_the_simulation(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, draw(SUPPLY, ("voltage", "a 0", "3")))
    window.run()
    assert not window.simulation.is_active and window.simulation.state is SimulationState.IDLE
    assert "V1 and V2 are connected in parallel" in texts(window)
    assert view.marked[0].severity is Severity.ERROR
    view.update_probe()
    before = view.schematic.theme.color("error").alpha()
    view.grab()  # the marks are drawn
    assert view.schematic.theme.color("error").alpha() == before


def test_a_new_project_has_no_marks(window: MainWindow) -> None:  # noqa: F811
    fill(window, draw(*FLOATING))
    window.check_circuit()
    window.document.undo_stack.setClean()
    window.document.new()
    assert view_of(window).marked == [] and window.simulation.findings == ()


def finished(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    simulation = window.simulation
    qtbot.waitUntil(lambda: simulation._awaited == 0 and simulation._job is None, timeout=20000)
    qtbot.wait(50)


STEEP = draw(("bvoltage", "x 0", "V=V(x)>2 ? 0 : 5"), ("resistor", "x 0", "1k"), directive=".tran 10n 20u").to_dict()


def test_the_doctor_helps(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    fill(window, Schematic.from_dict(STEEP))
    window.run()
    finished(qtbot, window)
    assert window.simulation.state is SimulationState.FINISHED
    assert "The simulation succeeded with looser tolerances" in texts(window)
    assert len(window.simulation.datasets) == 1  # nothing is left of the failed attempts
    assert window.simulation.voltage("x") == pytest.approx(2, abs=0.02)


def test_the_doctor_can_be_turned_off(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    view = fill(window, Schematic.from_dict(STEEP))
    window.doctor_action.trigger()
    window.run()
    finished(qtbot, window)
    assert window.simulation.state is SimulationState.FAILED
    assert "No starting point was found; the trouble is at x" in texts(window)
    assert "Convergence Doctor" not in texts(window)
    assert view.marked[0].topic == "start"


def test_a_missing_model_is_explained(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    view = fill(window, draw(SUPPLY, LOAD, ("diode", "a 0", "NONE")))
    window.run()
    finished(qtbot, window)
    qtbot.waitUntil(lambda: "D1: its model was not found" in texts(window), timeout=5000)
    assert "Convergence Doctor" not in texts(window)
    (mark,) = view.marked
    assert mark.component_id == next(c.id for c in view.schematic.sheet.components.values() if c.reference == "D1")


def test_absurd_results_are_pointed_out(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    fill(window, draw(SUPPLY, ("diode", "a 0", "HARD"), directive=".model HARD D(IS=1f)"))
    window.run()
    finished(qtbot, window)
    assert "which no real circuit reaches" in texts(window)


RINGING = [("voltage", "a 0", "PULSE(0 1 1u 1p 1p 1u 2u)"), ("capacitor", "a x", "1n"), ("inductor", "x 0", "1p")]


def test_a_crawling_simulation_is_restarted_with_gear(
    qtbot: QtBot, real_window: MainWindow, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(Pace, "PATIENCE", 1.0)
    monkeypatch.setattr(Pace, "_WINDOW", 0.9)
    monkeypatch.setattr(Pace, "_TOO_LONG", 20.0)
    window = real_window
    view = fill(window, draw(*RINGING, directive=".tran 10n 200u"))
    window.run()
    qtbot.waitUntil(lambda: "has almost stopped. The Convergence Doctor tries" in texts(window), timeout=15000)
    qtbot.waitUntil(lambda: "The simulation succeeded with Gear" in texts(window), timeout=40000)
    window.log._follow(QUrl(links(window, "fix")[-1]))
    assert GEAR in [text.text for text in view.schematic.sheet.texts.values()]


def test_the_setting_is_remembered(qtbot: QtBot, settings: QSettings, window: MainWindow) -> None:  # noqa: F811
    from core.engine.bindings import NgspiceLibrary
    from tests.fake_ngspice import FakeNgspice

    window.doctor_action.trigger()
    again = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    assert not again.doctor_action.isChecked() and not again.simulation.doctor_enabled
    close(again)
