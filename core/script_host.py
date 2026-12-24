"""Runs the user's Python scripts in a process of their own.

A script that never ends, or that brings ngspice down, then does no harm to
the program: the process is stopped, and another one started. It also has an
ngspice of its own, so a simulation in the window goes on undisturbed.

Requests and answers are JSON objects, one per line. A request has ``id``,
``project``, ``folder`` and an ``action``:

``run``
    with ``code`` and the ``name`` to show in error messages. Names that a
    script defines are still there for the next one.
``optimize``
    with ``variables``, ``goals`` and ``budget``.

The answers have the ``id`` and one of ``output`` (and ``is_error``), ``plot``,
``progress`` and ``done``. The last holds the ``error``, or an empty text, and the
``project`` as it is now.
"""

from __future__ import annotations

import ast
import io
import json
import linecache
import sys
import traceback
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

import numpy as np

from core.code.security import approve
from core.api import Circuit, Goal, GoalKind, Results, ScriptError, Variable, nearest, series_values, table
from core.engine.bindings import NgspiceLibrary
from core.models import ModelError, Project
from core.optimize import Trial

ANSWER_MARK = "@@script "
"""Precedes each answer, as ngspice may print lines of its own."""

_MOST_POINTS = 20_000
_MOST_CURVES = 8
_BLOCK = 4000
_MOST_OUTPUT = 500_000

Send = Callable[[Mapping[str, Any]], None]


class _Output(io.TextIOBase):
    """Passes on what a script prints, in pieces that are worth a message."""

    def __init__(self, send: Send, is_error: bool) -> None:
        self._send, self._is_error = send, is_error
        self._waiting: list[str] = []
        self._size = 0
        self._left = _MOST_OUTPUT

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self._waiting.append(text)
        self._size += len(text)
        if self._size > _BLOCK or "\n" in text:
            self.flush()
        return len(text)

    def flush(self) -> None:
        if self._waiting:
            text, self._waiting, self._size = "".join(self._waiting), [], 0
            if self._left > 0:
                rest = "" if len(text) <= self._left else "\n[The rest of the output is left out.]\n"
                self._send({"output": text[: self._left] + rest, "is_error": self._is_error})
            self._left -= len(text)


class Host:
    """Carries out requests.

    Args:
        send: Takes the answers, without their ``id``.
        library: The ngspice to use; the default one if omitted.
    """

    def __init__(self, send: Send, library: NgspiceLibrary | None = None) -> None:
        self._send = send
        self.circuit = Circuit(Project(), library)
        self.names: dict[str, Any] = {
            "__name__": "__main__", "circuit": self.circuit, "plot": self.plot, "np": np, "Circuit": Circuit,
            "Goal": Goal, "GoalKind": GoalKind, "Variable": Variable, "nearest": nearest, "series_values": series_values,
        }  # fmt: skip

    def handle(self, request: Mapping[str, Any]) -> None:
        """Carry out one request and send the answers."""
        output, errors = _Output(self._send, False), _Output(self._send, True)
        present = sys.stdout, sys.stderr, sys.stdin
        # A script that asks for input would otherwise take the next request.
        sys.stdout, sys.stderr, sys.stdin = output, errors, io.StringIO()
        error = ""
        project = Project()
        try:
            approve(request.get("approved", ()))
            project = Project.from_dict(request["project"])
            project.folder = Path(request["folder"]) if request.get("folder") else None
            self.circuit.project = project
            self.names["circuit"] = self.circuit
            if request["action"] == "optimize":
                self._optimize(request)
            else:
                self._run(request["code"], request.get("name") or "script")
        except ModelError as exc:
            error = str(exc)
        except _Reported as exc:
            error = str(exc)
        finally:
            output.flush()
            errors.flush()
            sys.stdout, sys.stderr, sys.stdin = present
        self._send({"done": True, "error": error, "project": self.circuit.project.to_dict() if project.sheets else None})

    # -- scripts --------------------------------------------------------------- #

    def _run(self, code: str, name: str) -> None:
        """Run a script. If its last line is an expression, the value is printed."""
        file = f"<{name}>"
        linecache.cache[file] = (len(code), None, [f"{line}\n" for line in code.splitlines()], file)
        try:
            tree = ast.parse(code, file)
            last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
            exec(compile(tree, file, "exec"), self.names)
            if isinstance(last, ast.Expr):
                value = eval(compile(ast.Expression(last.value), file, "eval"), self.names)
                if value is not None:
                    print(repr(value))
        except SystemExit:
            pass  # a way to end a script early
        except BaseException as exc:
            raise _Reported(_trace(exc, file)) from exc

    def plot(self, *arguments: Any, x: str = "x", title: str = "Script", **curves: Any) -> None:
        """Show curves in the waveform viewer.

        ``plot(results, "V(out)", "V(in)")`` shows signals of a simulation, and
        ``plot(x_values, gain=y_values)`` or ``plot(x_values, y_values)`` numbers.

        Args:
            x: What the horizontal axis is, such as ``frequency``.
            title: Plots with other titles are kept next to each other.
        """
        if arguments and isinstance(arguments[0], Results):
            self._plot_results(arguments[0], [str(text) for text in arguments[1:]], title)
            return
        if not arguments or (len(arguments) < 2 and not curves):
            raise ScriptError('plot needs results and signals, as in plot(results, "V(out)"), or x and y values')
        values, *columns = arguments
        found = {f"y{index}" if len(columns) > 1 else "y": column for index, column in enumerate(columns, start=1)}
        self._send_plot(title, x, values, {**found, **curves})

    def _plot_results(self, results: Results, signals: Sequence[str], title: str) -> None:
        if not signals:
            raise ScriptError(f"name the signals to plot; there are {', '.join(results.names())}")
        x_values = results.x(signals[0])
        columns = {signal: results.values(signal) for signal in signals}
        self._send_plot(title, results.x_name(signals[0]), x_values, columns)

    def _send_plot(self, title: str, x_name: str, x_values: Any, columns: Mapping[str, Any]) -> None:
        if len(columns) > _MOST_CURVES:
            raise ScriptError(f"no more than {_MOST_CURVES} curves can be told apart")
        try:
            x = np.asarray(x_values, dtype=float).ravel()
            arrays = {name: np.asarray(values).ravel() for name, values in columns.items()}
            arrays = {name: y.astype(complex if np.iscomplexobj(y) else float) for name, y in arrays.items()}
        except (TypeError, ValueError) as exc:
            raise ScriptError(f"only numbers can be plotted: {exc}") from exc
        table(title, x_name, x.tolist(), {name: y.tolist() for name, y in arrays.items()})  # finds what is wrong
        step = -(-len(x) // _MOST_POINTS)
        data = {name: [np.real(y[::step]).tolist(), np.imag(y[::step]).tolist() if np.iscomplexobj(y) else None]
                for name, y in arrays.items()}  # fmt: skip
        self._send({"plot": {"title": title, "x_name": x_name, "x": x[::step].tolist(), "columns": data}})

    # -- optimization -------------------------------------------------------------- #

    def _optimize(self, request: Mapping[str, Any]) -> None:
        variables = [Variable(**item) for item in request["variables"]]
        goals = [Goal(**{**item, "kind": GoalKind(item["kind"])}) for item in request["goals"]]

        def report(runs: int, best: Trial | None) -> None:
            self._send({"progress": {"runs": runs, **(_trial(best) if best is not None else {})}})

        outcome = self.circuit.optimize(variables, goals, int(request["budget"]), report)
        result = {"runs": outcome.runs, "misses": outcome.misses, **_trial(outcome.best)}
        result["start"] = outcome.start.figures if outcome.start is not None else None
        self._send({"progress": result})


def _trial(trial: Trial) -> dict[str, Any]:
    return {"values": dict(trial.values), "figures": list(trial.figures)}


class _Reported(Exception):
    """An error of a script, with its trace as text."""


def _trace(exc: BaseException, file: str) -> str:
    """Return the trace from the script on, without what called it."""
    if isinstance(exc, (ScriptError, ModelError)):
        frames = [frame for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == file]
        place = f"line {frames[-1].lineno}: " if frames else ""
        return f"{place}{exc}"
    trace = exc.__traceback__
    while trace is not None and trace.tb_frame.f_code.co_filename != file:
        trace = trace.tb_next
    return "".join(traceback.format_exception(type(exc), exc, trace)).rstrip()


def serve(requests: Iterable[str], answers: TextIO, library: NgspiceLibrary | None = None) -> None:
    """Carry out requests until the input ends."""
    number = 0

    def send(answer: Mapping[str, Any]) -> None:
        # NaN is not JSON, but Python reads it back.
        answers.write(f"{ANSWER_MARK}{json.dumps({'id': number, **answer})}\n")
        answers.flush()

    host = Host(send, library)
    for line in requests:
        if line.strip():
            request = json.loads(line)
            number = request["id"]
            host.handle(request)
    Circuit.release()


def parse_answer(line: str) -> dict[str, Any] | None:
    """Return an answer, or None for other output."""
    if not line.startswith(ANSWER_MARK):
        return None
    answer: dict[str, Any] = json.loads(line[len(ANSWER_MARK) :])
    return answer


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    serve(sys.stdin, sys.stdout)
