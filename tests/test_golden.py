"""Compares with LTspice and QSPICE: the circuits in ``tests/golden`` and what those programs say about them.

The files are made by ``python -m tools.build_golden``. Each circuit takes the
whole way through the program: it is read, drawn, turned into a netlist again,
translated and simulated.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from core.api import Circuit
from core.engine.bindings import NgspiceError, load_library
from tools.build_golden import CIRCUITS, FOLDER, at, deck, deviation

TOLERANCE = 1e-3


@pytest.fixture(scope="module", autouse=True)
def ngspice() -> Iterator[None]:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


def facit(name: str) -> dict[str, Any]:
    content: dict[str, Any] = json.loads((FOLDER / f"{name}.json").read_text("utf-8"))
    return content


def array(values: list[Any]) -> np.ndarray[Any, Any]:
    found = np.array(values, dtype=float)
    return found[:, 0] + 1j * found[:, 1] if found.ndim == 2 else found


def test_the_files_belong_to_the_circuits() -> None:
    assert len(CIRCUITS) >= 50
    assert {path.stem for path in FOLDER.glob("*.cir")} == {path.stem for path in FOLDER.glob("*.json")} == {item.name for item in CIRCUITS}
    for item in CIRCUITS:
        assert (FOLDER / f"{item.name}.cir").read_text("utf-8") == deck(item), "run python -m tools.build_golden"
        content = facit(item.name)
        assert set(content["ltspice"]) == set(item.signals)
        assert item.note or set(content["qspice"]) == set(item.signals)


@pytest.mark.parametrize("name", [item.name for item in CIRCUITS])
def test_the_curves_are_those_of_ltspice_and_qspice(name: str) -> None:
    expected = facit(name)
    results = Circuit.open(FOLDER / f"{name}.cir").run()
    axis = np.array(expected["x"])
    for signal in expected["signals"]:
        found = at(axis, np.asarray(results.x(signal), dtype=float), results.values(signal))
        for program in ("ltspice", "qspice"):
            if program in expected:
                assert deviation(found, array(expected[program][signal])) < TOLERANCE, f"{signal} against {program}"


def test_a_wrong_curve_is_noticed() -> None:
    curve = np.linspace(0, 5, 101)
    assert deviation(curve, curve) == 0
    assert deviation(curve * 1.002, curve) > TOLERANCE
    response = 1 / (1 + 1j * np.geomspace(0.01, 1000, 101))
    assert deviation(np.where(np.arange(101) == 100, response * 1.01, response), response) > TOLERANCE, "small values count too"


def test_only_known_circuits_lack_a_program() -> None:
    assert [item.name for item in CIRCUITS if item.note] == ["diode_recovery", "source_exp"]
    assert all((Path(FOLDER) / f"{item.name}.json").stat().st_size < 60_000 for item in CIRCUITS)
