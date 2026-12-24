"""The script API and the search for component values."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import numpy as np
import pytest

from core.api import Circuit, ScriptError, table
from core.engine.bindings import NgspiceError, load_library
from core.models import Point, Project, Schematic, TextKind
from core.optimize import Goal, GoalKind, OptimizeError, Trial, Variable, nearest, optimize, series_values
from core.symbols import BUILTIN_SYMBOLS as S


@pytest.fixture
def engine() -> Iterator[None]:
    """Skip without ngspice, and leave none behind."""
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


def low_pass(*directives: str) -> Project:
    """Return R1 and C1 as a filter from ``in`` to ``out``."""
    sheet = Schematic("Main")
    source = sheet.place(S["voltage"], Point(0, 0), value="1 AC 1", reference="V1")
    resistor = sheet.place(S["resistor"], Point(200, 0), value="1k", reference="R1")
    capacitor = sheet.place(S["capacitor"], Point(300, 0), value="100n", reference="C1")
    for part, names in ((source, ("in", "0")), (resistor, ("in", "out")), (capacitor, ("out", "0"))):
        for number, name in enumerate(names, start=1):
            sheet.add_label(name, part.pin_position(number))
    for index, text in enumerate(directives):
        sheet.add_text(text, Point(0, 200 + 20 * index), TextKind.DIRECTIVE)
    return Project.single(sheet)


# -- preferred values ----------------------------------------------------------- #


def test_series_have_the_standard_values() -> None:
    assert series_values("E6", 1, 9.9) == (1, 1.5, 2.2, 3.3, 4.7, 6.8)
    assert len(series_values("e12", 1e3, 9.99e3)) == 12
    assert len(series_values("E24", 1e-9, 9.99e-7)) == 72
    assert {1.02, 2.49, 4.99, 8.06, 9.76} <= set(series_values("E96", 1, 9.99))
    assert series_values("E48", 1, 9.99) == series_values("E96", 1, 9.99)[::2]
    assert 4.7e-9 in series_values("E24", 1e-9, 1e-8)
    assert series_values("E12", 1000, 1000) == (1000,)


@pytest.mark.parametrize(("value", "series", "expected"), [(5000, "E24", 5100), (5000, "E12", 4700), (9.9e-9, "E6", 1e-8), (980, "E6", 1000)])
def test_nearest(value: float, series: str, expected: float) -> None:
    assert nearest(value, series) == expected


def test_mistakes_in_ranges_are_told() -> None:
    for call in (lambda: series_values("E13", 1, 2), lambda: series_values("E24", 0, 2), lambda: nearest(-1),
                 lambda: Variable("R1", 10, 1), lambda: Variable("R1", 1010, 1050), lambda: Goal("x", weight=0)):  # fmt: skip
        with pytest.raises(OptimizeError):
            call()


# -- the search on its own --------------------------------------------------------- #


def test_divider_gets_the_best_pair_there_is() -> None:
    def ratio(values: Mapping[str, float]) -> Sequence[float]:
        return [values["R2"] / (values["R1"] + values["R2"])]

    names = [Variable("R1", 1e3, 1e5), Variable("R2", 1e3, 1e5)]
    outcome = optimize(ratio, names, [Goal("v", target=0.3)], {"R1": 1e4, "R2": 1e4})
    values = series_values("E24", 1e3, 1e5)
    least = min(abs(b / (a + b) - 0.3) / 0.3 for a in values for b in values)
    assert set(outcome.best.values.values()) <= set(values)
    assert outcome.misses[0] <= max(2 * least, 1e-3)
    assert outcome.start is not None and outcome.start.figures == (0.5,)
    assert outcome.runs <= 200


def test_limits_hold_while_something_is_minimized() -> None:
    def figures(values: Mapping[str, float]) -> Sequence[float]:
        return [1 / (2 * math.pi * values["R"] * values["C"]), 1 / values["R"]]

    goals = [Goal("fc", GoalKind.AT_LEAST, 1e3), Goal("i", GoalKind.MINIMIZE)]
    outcome = optimize(figures, [Variable("R", 1e2, 1e5), Variable("C", 1e-9, 1e-6)], goals, {"R": 1e3, "C": 1e-7})
    assert outcome.best.figures[0] > 0.98e3
    assert outcome.best.values["R"] == pytest.approx(1e5)


def test_any_value_may_be_allowed() -> None:
    outcome = optimize(lambda v: [v["x"] ** 2], [Variable("x", -1, 5, "")], [Goal("y", target=2)], {"x": 0}, budget=80)
    assert outcome.best.figures[0] == pytest.approx(2, rel=1e-3)


def test_failed_simulations_are_passed_over() -> None:
    def fragile(values: Mapping[str, float]) -> Sequence[float]:
        if values["x"] < 50:
            raise ScriptError("no convergence")
        return [values["x"]]

    outcome = optimize(fragile, [Variable("x", 1, 1000)], [Goal("x", GoalKind.MINIMIZE)], {"x": 10})
    assert outcome.start is None and outcome.best.values["x"] == 51

    def broken(_values: Mapping[str, float]) -> Sequence[float]:
        raise ScriptError("never")

    with pytest.raises(OptimizeError, match="no simulation"):
        optimize(broken, [Variable("x", 1, 1000)], [Goal("x")], {"x": 10})


def test_budget_is_kept_and_progress_told() -> None:
    seen: list[tuple[int, Trial | None]] = []
    names = [Variable(name, 1, 100) for name in "abc"]
    outcome = optimize(
        lambda v: [sum(v.values())], names, [Goal("sum", target=77.7)], dict.fromkeys("abc", 10.0), 30,
        lambda runs, best: seen.append((runs, best)),
    )  # fmt: skip
    assert outcome.runs <= 30 and seen[-1][0] <= 30 and seen[-1][1] == outcome.best
    for variables, goals, budget in (([], [Goal("x")], 50), (names, [], 50), (names, [Goal("x")], 3), (names * 2, [Goal("x")], 50)):
        with pytest.raises(OptimizeError):
            optimize(lambda _v: [0], variables, goals, {}, budget)


# -- circuits --------------------------------------------------------------------------- #


def test_parts_can_be_read_and_changed() -> None:
    circuit = Circuit(low_pass())
    assert [part.reference for part in circuit] == ["V1", "R1", "C1"]
    assert "r1" in circuit and circuit["r1"].number == 1000
    circuit["R1"].value = 4700
    circuit["C1"].value = "10n"
    circuit["C1"].params["ic"] = "1"
    circuit["R1"].tolerance = "5%"
    text = circuit.netlist().text
    assert "R1 in out 4.7k" in text and "ic=1" in text
    assert circuit["R1"].tolerance == "5%"
    circuit["R1"].enabled = False
    assert "R1" not in circuit.netlist().text and not circuit["R1"].enabled
    with pytest.raises(ScriptError, match="R9"):
        circuit["R9"]
    with pytest.raises(ScriptError, match="not a number"):
        circuit["V1"].number


def test_directives_and_parameters() -> None:
    circuit = Circuit(low_pass(".param Rx=1k Cx={2*Rx}\n.tran 1u 1m"))
    assert circuit.parameter("cx") == "{2*Rx}"
    circuit.set_parameter("RX", 2200)
    circuit.set_parameter("new", 5)
    assert circuit.directives == [".param Rx=2.2k Cx={2*Rx}", ".tran 1u 1m", ".param new=5"]
    assert circuit.value_of("rx") == 2200
    assert circuit.remove_directive(".TRAN") == 1 and circuit.remove_directive(".param new") == 1
    assert circuit.directives == [".param Rx=2.2k Cx={2*Rx}"]
    with pytest.raises(ScriptError):
        circuit.parameter("nothing")
    with pytest.raises(ScriptError, match="not a number"):
        circuit.value_of("Cx")


def test_a_circuit_with_mistakes_is_not_run() -> None:
    with pytest.raises(ScriptError, match="nothing to simulate"):
        Circuit(Project.single(Schematic("Main"))).run()
    with pytest.raises(ScriptError, match="not an analysis"):
        Circuit(low_pass()).run("V(out)")


@pytest.mark.ngspice
def test_run_and_measure(engine: None) -> None:
    circuit = Circuit(low_pass(".ac dec 20 10 100k", ".meas ac fc WHEN mag(V(out))=0.70711"))
    results = circuit.run()
    assert results.measurements["fc"] == pytest.approx(1591.5, rel=5e-3)
    assert results.figure("FC") == results.measurements["fc"]
    assert results.x_name("V(out)") == "frequency" and len(results.x()) == len(results["V(out)"])
    assert results["db(V(out))"][0] == pytest.approx(0, abs=0.01)
    assert abs(results["I(R1)"][-1]) == pytest.approx(1e-3, rel=0.01)
    assert results.measure("MAX mag(V(out))") == pytest.approx(1, rel=1e-3)
    assert "V(out)" in results.names() and "fc = 159" in repr(results)
    for wrong in ("V(nowhere)", "V(out"):
        with pytest.raises(ScriptError):
            results[wrong]
    for wrong in ("nothing", "MAX V(nowhere)", "SILLY V(out)"):
        with pytest.raises(ScriptError):
            results.figure(wrong)
    with pytest.raises(ScriptError, match="no run 7"):
        results.values("V(out)", run=7)


@pytest.mark.ngspice
def test_other_analyses_leave_the_sheet_alone(engine: None) -> None:
    circuit = Circuit(low_pass(".ac dec 20 10 100k"))
    before = circuit.project.to_dict()
    assert circuit.run(".op")["V(out)"][-1] == pytest.approx(1)
    assert circuit.run(".tran 1u 1m").x_name() == "time"
    with pytest.raises(ScriptError):
        circuit.run(".step param")
    assert circuit.project.to_dict() == before


@pytest.mark.ngspice
def test_steps_give_a_run_each(engine: None) -> None:
    results = Circuit(low_pass(".ac dec 20 10 100k", ".step R1 list 1k 2k", ".meas ac fc WHEN mag(V(out))=0.70711")).run()
    figures = results.measurements["fc"]
    assert isinstance(figures, list) and figures[0] / figures[1] == pytest.approx(2, rel=0.01)
    assert results.runs[1].step == {"R1": 2000}
    assert abs(results.values("V(out)", run=1)[-1]) < abs(results.values("V(out)", run=0)[-1])


@pytest.mark.ngspice
def test_wrong_circuits_and_the_next_one(engine: None) -> None:
    circuit = Circuit(low_pass(".op"))
    circuit["R1"].value = "{unknown}"
    with pytest.raises(ScriptError):
        circuit.run()
    circuit["R1"].value = "1k"
    assert circuit.run()["V(out)"][-1] == pytest.approx(1)


@pytest.mark.ngspice
def test_optimize_a_filter(engine: None) -> None:
    circuit = Circuit(low_pass(".ac dec 20 10 1meg", ".meas ac fc WHEN mag(V(out))=0.70711"))
    outcome = circuit.optimize([Variable("R1", 1e2, 1e5), Variable("C1", 1e-9, 1e-6, "E6")], [Goal("fc", target=10e3)], budget=80)
    r, c = circuit["R1"].number, circuit["C1"].number
    assert r in series_values("E24", 1e2, 1e5) and c in series_values("E6", 1e-9, 1e-6)
    assert 1 / (2 * math.pi * r * c) == pytest.approx(10e3, rel=0.02)
    assert outcome.misses[0] < 0.02


@pytest.mark.ngspice
def test_a_failed_search_restores_the_circuit(engine: None) -> None:
    circuit = Circuit(low_pass(".op", ".param x=5k"))
    before = circuit.project.to_dict()
    with pytest.raises(OptimizeError):
        circuit.optimize([Variable("R1", 1e2, 1e5), Variable("x", 1e3, 1e4)], [Goal("nothing")], budget=10)
    assert circuit.project.to_dict() == before


@pytest.mark.ngspice
def test_open_and_save(engine: None, tmp_path: Path) -> None:
    path = tmp_path / "filter.osim"
    circuit = Circuit(low_pass(".op"))
    circuit.project.scripts["sweep"] = "print(1)"
    circuit.save(path)
    again = Circuit.open(path)
    assert again.project.scripts == {"sweep": "print(1)"}
    assert again.run()["V(out)"][-1] == pytest.approx(1)
    deck = tmp_path / "divider.cir"
    deck.write_text("divider\nV1 a 0 6\nR1 a b 1k\nR2 b 0 2k\n.op\n.end\n", "utf-8")
    assert Circuit.open(deck).run()["V(b)"][-1] == pytest.approx(4)


def test_tables_for_the_viewer() -> None:
    data = table("gain", "frequency", [10, 1], {"gain": [1j, 2]})
    assert data.is_complex and data.x_unit == "Hz"
    assert np.array_equal(data.read("gain"), [2, 1j])
    for x, y in (([1, 2], [1]), ([], [])):
        with pytest.raises(ScriptError):
            table("t", "x", x, {"y": y})