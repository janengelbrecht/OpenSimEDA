"""Uses the whole program as a person would, from an empty sheet to a file for another program."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from pytestqt.qtbot import QtBot

from core.api import Circuit
from core.engine.session import SimulationState
from core.models import Point, Project, Schematic
from io_parsers.formats import FORMATS
from tests.conftest import wiring
from tests.test_instrument_ui import curve, scope_of, wired
from tests.test_ui import at, click, fill, move, part, real_window, settings, view_of, window  # noqa: F401
from ui.main_window import MainWindow
from ui.view import SchematicView

pytestmark = pytest.mark.ngspice


def run(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    window.run()
    # The results come a moment after the simulation has ended.
    simulation = window.simulation
    qtbot.waitUntil(lambda: simulation.state is SimulationState.FINISHED and simulation.has_valid_results, timeout=20_000)


def wire(view: SchematicView, start: Point, end: Point) -> None:
    QTest.keyClick(view.viewport(), Qt.Key.Key_W)
    click(view, start.x, start.y)
    move(view, end.x, end.y)
    click(view, end.x, end.y)
    QTest.keyClick(view, Qt.Key.Key_Escape)


def set_value(view: SchematicView, reference: str, value: str) -> None:
    view.schematic.update_item(part(view, reference).id, "Value", lambda item: setattr(item, "value", value))


def written(window: MainWindow) -> list[str]:  # noqa: F811
    return [text for _, text in window.simulation.annotations(view_of(window).schematic)]


def test_a_circuit_is_drawn_simulated_changed_saved_and_exported(qtbot: QtBot, real_window: MainWindow, tmp_path: Path) -> None:  # noqa: F811
    window, view = real_window, view_of(real_window)
    view.centerOn(100, 0)
    for name, x, y in (("voltage", 0, 0), ("resistor", 100, 0), ("resistor", 200, 0), ("ground", 0, 100), ("ground", 200, 100)):
        window.place_symbol(name)
        click(view, x, y)
        QTest.keyClick(view, Qt.Key.Key_Escape)
    source, first, second = (part(view, name) for name in ("V1", "R1", "R2"))
    grounds = [item for item in view.schematic.sheet.components.values() if item.symbol.name == "ground"]
    wire(view, source.pin_position(1), first.pin_position(1))
    wire(view, first.pin_position(2), second.pin_position(1))
    wire(view, source.pin_position(2), grounds[0].pin_position(1))
    wire(view, second.pin_position(2), grounds[1].pin_position(1))
    for reference, value in (("V1", "DC 10"), ("R1", "1k"), ("R2", "1k")):
        set_value(view, reference, value)
    window.op_action.trigger()
    run(qtbot, window)
    assert {"10 V", "5 V", "5 mA"} <= set(written(window))

    set_value(view, "R2", "4k")
    qtbot.waitUntil(lambda: {"10 V", "8 V", "2 mA"} <= set(written(window)), timeout=20_000)  # without being run
    assert "R2" in "\n".join(window.simulation.netlist().lines) and " 4k" in "\n".join(window.simulation.netlist().lines)
    run(qtbot, window)
    assert {"10 V", "8 V", "2 mA"} <= set(written(window))
    window.op_action.trigger()
    assert not written(window), "the numbers can be put away"

    drawn = wiring(view.schematic.sheet)
    path = tmp_path / "divider.osim"
    window.document.save(path)
    assert wiring(Project.load(path).root_sheet) == drawn
    for item in FORMATS:
        if item.export is None or item.name == "SPICE netlist":
            continue
        from io_parsers.formats import export_file, import_file

        written_files, _ = export_file(window.document.project, tmp_path / f"divider{item.suffixes[0]}", item)
        assert wiring(import_file(written_files[0]).project.root_sheet) == drawn, item.name


def test_an_oscilloscope_follows_a_change(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("scope")
    wired(sheet, "voltage", 0, 0, "in", "0", value="SIN(1 2 1k)")
    wired(sheet, "resistor", 200, 0, "in", "out", value="1k")
    wired(sheet, "resistor", 400, 0, "out", "0", value="1k")
    wired(sheet, "oscilloscope2", 0, 300, "in", "out")
    sheet.add_text(".tran 2u 20m", Point(0, 600))
    view = fill(real_window, sheet)
    run(qtbot, real_window)
    scope = scope_of(real_window)
    for value, share in (("1k", 0.5), ("3k", 0.75)):
        set_value(view, "R2", value)
        run(qtbot, real_window)
        qtbot.waitUntil(lambda share=share: len(curve(scope, 2)[1]) > 0 and math.isclose(  # type: ignore[misc]
            np.ptp(curve(scope, 2)[1]) / np.ptp(curve(scope, 1)[1]), share, rel_tol=0.02), timeout=5000)  # fmt: skip


def test_the_voltages_follow_an_unfinished_drawing(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("steady")
    wired(sheet, "voltage", 0, 0, "in", "0", value="DC 9")
    wired(sheet, "resistor", 200, 0, "in", "0", value="3k")
    view = fill(real_window, sheet)
    real_window.op_action.trigger()
    qtbot.waitUntil(lambda: {"9 V", "3 mA"} <= set(written(real_window)), timeout=20_000)
    set_value(view, "R1", "nonsense")
    qtbot.wait(1000)
    assert not written(real_window), "old numbers would mislead"
    set_value(view, "R1", "1k")
    qtbot.waitUntil(lambda: "9 mA" in written(real_window), timeout=20_000)


def test_a_hundred_steps_can_be_undone(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("undo")
    wired(sheet, "resistor", 0, 0, "a", "0", value="1")
    view = fill(window, sheet)
    before = window.document.project.to_dict()
    for number in range(2, 102):
        set_value(view, "R1", str(number))
    after = window.document.project.to_dict()
    for _ in range(100):
        window.undo_action.trigger()
    assert window.document.project.to_dict() == before
    for _ in range(100):
        window.redo_action.trigger()
    assert window.document.project.to_dict() == after


def test_a_source_of_alternating_voltage_only_has_no_steady_voltage(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("ac")
    wired(sheet, "voltage", 0, 0, "in", "0", value="AC 1")
    wired(sheet, "resistor", 200, 0, "in", "0", value="1k")
    fill(real_window, sheet)
    real_window.op_action.trigger()
    run(qtbot, real_window)
    texts = written(real_window)
    assert "0 V" in texts and not any("nan" in text.lower() for text in texts)


def simulate(folder: Path, *lines: str) -> Circuit:
    path = folder / "circuit.cir"
    path.write_text("\n".join(["test", *lines, ".end"]) + "\n", encoding="utf-8")
    return Circuit.open(path)


@pytest.mark.parametrize("directive", ['.include "my models.lib"', '.lib "{folder}/my models.lib"', '.lib\n+ "{folder}/my models.lib"'])
def test_libraries_are_found_in_folders_with_any_name(tmp_path: Path, directive: str) -> None:
    folder = tmp_path / ("deep" * 15) / "mine kredsløb æøå"  # too long for one line of a netlist
    folder.mkdir(parents=True)
    (folder / "my models.lib").write_text(".subckt half a b\nR1 a b 1k\nR2 b 0 1k\n.ends\n")
    results = simulate(folder, directive.format(folder=folder.as_posix()), "V1 a 0 4", "X1 a b half", ".op").run()
    assert results["V(b)"][-1] == pytest.approx(2)


def test_the_traps_of_spice_numbers(tmp_path: Path) -> None:
    results = simulate(tmp_path, "V1 a 0 1", "R1 a 0 1Meg", "R2 a 0 1M", "R3 a 0 4k7", ".op").run()
    assert [results[f"I(R{number})"][-1] for number in (1, 2, 3)] == pytest.approx([1e-6, 1e3, 1 / 4700])


def test_a_hundred_runs_spread_as_the_tolerance_says(tmp_path: Path) -> None:
    circuit = simulate(tmp_path, "V1 a 0 10", "R1 a b 1k", "R2 b 0 1k", ".op", ".mc 300 seed=1")
    circuit["R1"].tolerance = circuit["R2"].tolerance = "5%"
    results = circuit.run()
    values = np.array([results.values("V(b)", run)[-1] for run in range(len(results.runs))])
    # The tolerance is three standard deviations; half of the voltage is lost over each resistor.
    assert values.std() == pytest.approx(10 / 4 * math.sqrt(2) * 0.05 / 3, rel=0.15)
    assert 4.87 < values.min() < values.max() < 5.13 or abs(values - 5).max() < 0.26


def test_what_is_wrong_with_a_file_is_told(tmp_path: Path) -> None:
    results = simulate(tmp_path, "V1 a 0 1", "R1 a 0 1k", "R1 a 0 2k", ".op").run()
    assert "R1 is used more than once" in " ".join(results.messages)
