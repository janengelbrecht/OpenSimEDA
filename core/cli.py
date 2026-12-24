"""Simulates a circuit from the command line, without a window.

``python main.py -b filter.cir -o filter.raw`` is for test pipelines and
scripts in other languages. Figures go to the standard output and everything
else to the standard error, so that the output can be read by a program.

Exit codes: 0 if all went well, 1 if the simulation failed, 2 if the command
was wrong, and 3 if the circuit has program code that was not allowed to run.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from core.analysis.csv_export import DECIMAL_COMMA, PLAIN, curves, write_curves
from core.analysis.dataset import Dataset, TableDataset
from core.analysis.deck import AnalysisError, without_commands
from core.analysis.expression import ExpressionError, parse_expression
from core.analysis.raw_file import write_raw
from core.api import Circuit, Results, ScriptError
from core.code.security import approved, findings
from core.engine import resources
from core.engine.bindings import NgspiceError
from core.models import ModelError

OK, FAILED, WRONG, NOT_ALLOWED = 0, 1, 2, 3


def make_parser() -> argparse.ArgumentParser:
    """Return the options that are understood."""
    parser = argparse.ArgumentParser(
        prog="OpenSimEDA -b", description="Simulates a circuit without a window.",
        epilog="Example: -b filter.cir --set R1=4k7 --measure \"MAX V(out)\" -o filter.raw",
    )  # fmt: skip
    add = parser.add_argument
    add("circuit", type=Path, help="a project, or a circuit of any program that OpenSimEDA can open")
    add("-o", "--output", type=Path, action="append", default=[], metavar="FILE",
        help="where to write the results: .raw, .csv or .json. Can be given more than once")  # fmt: skip
    add("-s", "--set", action="append", default=[], metavar="NAME=VALUE", help="change the value of a part, such as R1=4k7")
    add("-p", "--param", action="append", default=[], metavar="NAME=VALUE", help="change or add a .param")
    add("-a", "--analysis", action="append", default=[], metavar="DIRECTIVE",
        help="use this, such as \".tran 1u 5m\", in place of the analyses in the circuit")  # fmt: skip
    add("-m", "--measure", action="append", default=[], metavar="TEXT", help="a figure to print, such as \"RMS V(out)\"")
    add("--signals", metavar="LIST", help="what to write, such as \"V(out),V(out)*I(R1)\"; all signals if omitted")
    add("--threads", type=int, metavar="N", help="processor cores to use at most")
    add("--decimal-comma", action="store_true", help="write CSV for spreadsheets where the comma is the decimal sign")
    add("--allow-code", action="store_true", help="let program code in the circuit run. Only for circuits that you trust")
    add("-q", "--quiet", action="store_true", help="do not tell about progress and warnings")
    return parser


def main(arguments: Sequence[str] | None = None) -> int:
    """Carry out a command, and return its exit code."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        options = make_parser().parse_args(arguments)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else WRONG
    try:
        return _run(options)
    except _UsageError as exc:
        _tell(f"error: {exc}")
        return WRONG
    except (ModelError, NgspiceError, ExpressionError, AnalysisError, OSError) as exc:
        _tell(f"error: {exc}")
        return FAILED
    except KeyboardInterrupt:
        _tell("stopped")
        return FAILED
    finally:
        Circuit.release()


class _UsageError(Exception):
    """The command asks for something that makes no sense."""


def _tell(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _pairs(texts: Sequence[str]) -> list[tuple[str, str]]:
    pairs = [text.partition("=")[::2] for text in texts]
    if wrong := [text for text, (name, value) in zip(texts, pairs) if not name.strip() or not value.strip()]:
        raise _UsageError(f"{wrong[0]!r} should be NAME=VALUE")
    return [(name.strip(), value.strip()) for name, value in pairs]


def _split(text: str) -> list[str]:
    """Split at commas, but not at those inside parentheses."""
    parts, depth = [""], 0
    for letter in text:
        depth += (letter == "(") - (letter == ")")
        if letter == "," and depth == 0:
            parts.append("")
        else:
            parts[-1] += letter
    return [part.strip() for part in parts if part.strip()]


def _run(options: argparse.Namespace) -> int:
    if not options.circuit.is_file():
        raise _UsageError(f"there is no file {options.circuit}")
    if options.threads is not None:
        if options.threads < 1:
            raise _UsageError("--threads must be at least 1")
        resources.set_processors(options.threads)
    for path in options.output:
        if path.suffix.lower() not in _WRITERS:
            raise _UsageError(f"{path}: the name must end with {', '.join(_WRITERS)}")
        if path.resolve() == options.circuit.resolve():
            raise _UsageError(f"{path} is the circuit itself")
    settings, parameters = _pairs(options.set), _pairs(options.param)

    circuit = Circuit.open(options.circuit)
    for name, value in settings:
        circuit[name].value = value
    for name, value in parameters:
        circuit.set_parameter(name, value)
    if options.allow_code:
        circuit.allow_code()
    elif waiting := [item.title for item in findings(without_commands(circuit.netlist().lines)) if item.mark not in approved()]:
        _tell("error: the circuit has program code, which can do anything that you can:")
        for title in waiting:
            _tell(f"  {title}")
        _tell("Add --allow-code if you trust it.")
        return NOT_ALLOWED

    if not options.quiet and sys.stderr.isatty():
        circuit.progress = lambda done, runs: print(f"\r{done} of {runs} runs", end="" if done < runs else "\n", file=sys.stderr, flush=True)
    results = circuit.run(*options.analysis)
    if not options.quiet:
        for message in results.messages:
            _tell(f"warning: {message}")

    figures = dict(results.measurements)
    for text in options.measure:
        figures[text] = results.measure(text)
    for name, figure in figures.items():
        values = figure if isinstance(figure, list) else [figure]
        print(f"{name} = {', '.join(f'{item:.9g}' for item in values)}")
    signals = _split(options.signals) if options.signals else None
    for path in options.output:
        _WRITERS[path.suffix.lower()](path, results, figures, signals, options)
        if not options.quiet:
            _tell(f"wrote {path}")
    return OK


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def _write_raw(path: Path, results: Results, _figures: dict[str, Any], signals: list[str] | None, options: argparse.Namespace) -> None:
    write_raw(path, results.runs, options.circuit.stem, signals)


def _plottable(results: Results, signals: list[str] | None) -> list[tuple[Dataset, list[str]]]:
    """Return each result with the signals that it has."""
    found = []
    for data in results.runs:
        if isinstance(data, TableDataset):
            continue
        names = []
        problem = ""
        for name in signals or data.names():
            try:
                parse_expression(name).evaluate(data, data.first, data.first + 1)
                names.append(name)
            except ExpressionError as exc:
                problem = f"{name}: {exc}"
        if names:
            found.append((data, names))
        elif problem and signals:
            _tell(f"warning: {data.analysis}: {problem}")
    if not found:
        raise ScriptError("none of the signals can be written")
    return found


def _write_csv(path: Path, results: Results, _figures: dict[str, Any], signals: list[str] | None, options: argparse.Namespace) -> None:
    blocks = [block for data, names in _plottable(results, signals) for block in curves([data], list(map(parse_expression, names)))]
    write_curves(path, blocks, DECIMAL_COMMA if options.decimal_comma else PLAIN)


def _write_json(path: Path, results: Results, figures: dict[str, Any], signals: list[str] | None, _options: argparse.Namespace) -> None:
    runs = []
    for data, names in _plottable(results, signals):
        columns: dict[str, Any] = {}
        for name in names:
            values = np.asarray(parse_expression(name).evaluate(data, data.first, len(data)))
            if np.iscomplexobj(values):
                columns[name] = {"real": _finite(values.real), "imaginary": _finite(values.imag)}
            else:
                columns[name] = _finite(values)
        axis = {data.x_name: _finite(data.x(data.first, len(data)))} if data.x_name != "point" else {}
        runs.append({"analysis": data.analysis, "step": data.step, "x": data.x_name, "signals": {**axis, **columns}})
    content = {
        "measurements": {name: _finite(value) if isinstance(value, list) else _finite([value])[0] for name, value in figures.items()},
        "messages": list(results.messages),
        "runs": runs,
    }
    path.write_text(json.dumps(content, allow_nan=False), encoding="utf-8")


def _finite(values: Any) -> list[float | None]:
    # JSON has no way to write infinity, or that there is no number.
    return [value if math.isfinite(value) else None for value in np.asarray(values, dtype=float).tolist()]


_WRITERS = {".raw": _write_raw, ".csv": _write_csv, ".json": _write_json}


if __name__ == "__main__":
    sys.exit(main())
