"""Wide limits for speed, which only a serious mistake exceeds. ``python -m tools.benchmark`` measures closely."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from core.api import Circuit
from core.engine.bindings import NgspiceError, load_library
from tools.benchmark import BENCHMARKS, measure, slower

# About ten times what a computer of 2026 needs, so that a busy or old one does not fail.
LIMITS = {
    "read and draw 200 parts": 3.0,
    "split 10000 lines": 1.0,
    "netlist of 2000 parts": 3.0,
    "simulate 20 parts": 1.0,
    "simulate 2000 parts": 8.0,
    "12 steps of 200 parts": 10.0,
    "write and read a result": 2.0,
}


@pytest.fixture(scope="module", autouse=True)
def ngspice() -> Iterator[None]:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


def test_all_have_a_limit() -> None:
    assert LIMITS.keys() == BENCHMARKS.keys()


@pytest.mark.parametrize("name", LIMITS)
def test_speed(name: str) -> None:
    assert measure(name, times=2) < LIMITS[name]


def test_a_fifth_slower_gives_a_warning() -> None:
    assert not slower({"a": 1.0, "b": 1.0}, {"a": 1.19, "b": 0.5, "new": 9.0})
    assert [text.split(":")[0] for text in slower({"a": 1.0, "b": 1.0}, {"a": 1.21, "b": 1.0})] == ["a"]
