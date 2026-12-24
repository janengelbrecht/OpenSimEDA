"""Measures how fast the program is, and warns if it has become slower.

    python -m tools.benchmark            compare with the last figures that were kept
    python -m tools.benchmark --keep     keep the figures as what later ones are compared with

The figures belong to the computer, so they are kept in the user's folder and
not with the program. Close other programs first: the best of several runs is
used, but that only helps against short disturbances.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from core.analysis.raw_file import read_raw, write_raw
from core.api import Circuit
from core.library import user_folder
from core.models import NetlistGenerator, Project
from core.spice_text import split_tokens
from io_parsers.spice import parse_spice, to_project

SLOWER = 0.20
"""What is worth a warning, as a part of the old time."""


def ladder(count: int) -> str:
    """Return a chain of low-pass filters."""
    parts = [f"R{i} n{i} n{i + 1} 1k\nC{i} n{i + 1} 0 1n" for i in range(count)]
    return "\n".join(["ladder", "V1 n0 0 SIN(0 1 10k)", *parts, ".tran 1u 1m 0 1u", ".save V(n1)", ".end"])


def _project(count: int) -> Project:
    return to_project(parse_spice(ladder(count)), "ladder").project


def _simulation(count: int) -> Callable[[], object]:
    circuit = Circuit(_project(count))
    return circuit.run


def _steps() -> Callable[[], object]:
    text = ladder(100).replace("R0 n0 n1 1k", "R0 n0 n1 {r}").replace(".save", ".step param r 1k 12k 1k\n.save")
    return Circuit(to_project(parse_spice(text), "steps").project).run


def _results() -> Callable[[], object]:
    results = Circuit(_project(5)).run(".tran 1u 100m 0 1u")
    folder = tempfile.TemporaryDirectory()
    path = Path(folder.name) / "result.raw"

    def work(_keep: object = folder) -> None:
        write_raw(path, results.runs, "result")
        for data in read_raw(path):
            data.close()

    return work


def _netlist() -> Callable[[], object]:
    project = _project(1000)
    return lambda: NetlistGenerator(project).generate()


def _text() -> Callable[[], object]:
    lines = ladder(5000).splitlines()
    return lambda: [split_tokens(line) for line in lines]


BENCHMARKS: dict[str, Callable[[], Callable[[], object]]] = {
    "read and draw 200 parts": lambda: lambda: _project(100),
    "split 10000 lines": _text,
    "netlist of 2000 parts": _netlist,
    "simulate 20 parts": lambda: _simulation(10),
    "simulate 2000 parts": lambda: _simulation(1000),
    "12 steps of 200 parts": _steps,
    "write and read a result": _results,
}


def measure(name: str, times: int = 5) -> float:
    """Return the shortest time of several, in seconds."""
    work = BENCHMARKS[name]()
    work()  # what is only slow the first time does not count
    best = float("inf")
    for _ in range(times):
        started = time.perf_counter()
        work()
        best = min(best, time.perf_counter() - started)
    return best


def slower(old: dict[str, float], new: dict[str, float]) -> list[str]:
    """Return a warning for each figure that has become worse."""
    return [
        f"{name}: {old[name] * 1e3:.1f} -> {value * 1e3:.1f} ms ({value / old[name] - 1:+.0%})"
        for name, value in new.items()
        if name in old and value > old[name] * (1 + SLOWER)
    ]


def main() -> int:
    """Measure, compare and tell; the exit code is 1 if something has become slower."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="keep the figures")
    options = parser.parse_args()
    path = user_folder() / "benchmarks.json"
    old: dict[str, float] = json.loads(path.read_text("utf-8")) if path.is_file() else {}
    new = {}
    for name in BENCHMARKS:
        new[name] = measure(name)
        print(f"{name:28}{new[name] * 1e3:10.1f} ms" + (f"   was {old[name] * 1e3:.1f}" if name in old else ""), flush=True)
    Circuit.release()
    if options.keep or not old:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(new, indent=1), "utf-8")
        print(f"kept in {path}")
        return 0
    warnings = slower(old, new)
    for text in warnings:
        print(f"SLOWER  {text}")
    return 1 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
