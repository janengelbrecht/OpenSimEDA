"""Carries out simulation runs, also in a process of its own.

ngspice holds a single circuit per process, so several runs at a time need
several processes. Each of them is this module: it reads requests from its
input, one JSON object per line, and answers in the same way. Recorded data is
not sent, but written to a file that the other side maps into its memory.

A request has ``id``, ``lines`` (a deck), ``save``, ``keep``, ``heals``,
``approved`` and the ``folder`` for data. The answer has the ``id`` and either
``error`` or ``plots`` and ``remarks``. The process ends with its input.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, TextIO

import numpy as np

from core.code.security import approve
from core.doctor import is_convergence_problem, treatments
from core.engine.bindings import NgspiceError, NgspiceLibrary
from core.engine.session import NgspiceSession, PlotData, RunOptions, SessionListener, SimulationState

ANSWER_MARK = "@@run "
"""Precedes each answer, as ngspice may print lines of its own."""

READY = "ready"
_WATCH = 0.05
_ROWS = 1 << 20


class CancelledError(NgspiceError):
    """The user has stopped the simulation."""


class Heard(SessionListener):
    """Remembers what ngspice has said about the present circuit."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def on_log(self, text: str, is_error: bool) -> None:
        self.messages.append(text)


def carry_out(
    session: NgspiceSession,
    heard: Heard,
    lines: Sequence[str],
    options: RunOptions,
    heals: bool = True,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> tuple[tuple[PlotData, ...], list[str]]:
    """Run a deck and wait for it, with other settings if it does not converge.

    Args:
        heard: The listener of the session.
        heals: Whether other settings may be tried.
        is_cancelled: Asked now and then whether to stop.

    Returns:
        The results, which the caller must close, and remarks for the user.

    Raises:
        CancelledError: if it was stopped.
        NgspiceError: if it fails.
    """

    def attempt(deck: Sequence[str]) -> tuple[PlotData, ...]:
        heard.messages.clear()
        session.load(deck)
        session.run(options)
        while session.wait(_WATCH) is SimulationState.RUNNING:
            if is_cancelled():
                session.stop()
                raise CancelledError("the simulation was stopped")
        if session.state is not SimulationState.FINISHED:
            raise NgspiceError("\n".join(session.errors) or "ngspice gave up")
        for plot in session.plots:
            plot.is_kept = True
        return session.plots

    try:
        return attempt(lines), []
    except CancelledError:
        raise
    except NgspiceError as exc:
        said = "\n".join([*heard.messages, str(exc)])
        if not heals or not is_convergence_problem(said):
            raise
        for treatment in treatments(lines, said):
            try:
                return attempt(treatment.lines), [f"The simulation converged only with other settings: {treatment.text}"]
            except CancelledError:
                raise
            except NgspiceError:
                continue
        raise


def write_plot(plot: PlotData, path: Path) -> dict[str, Any]:
    """Write the numbers of a plot, column by column, and return what describes them."""
    rows = len(plot)
    with path.open("wb") as file:
        for column in range(plot.buffer.width):
            for start in range(0, rows, _ROWS):
                file.write(plot.buffer.read(column, start, min(start + _ROWS, rows)).tobytes())
    digital = {node: [events.times.tolist(), list(events.values)] for node, events in plot.digital.items()}
    return {"name": plot.name, "title": plot.title, "vectors": plot.vectors, "is_complex": plot.is_complex,
            "rows": rows, "file": path.name, "digital": digital}  # fmt: skip


def serve(requests: Iterable[str], answers: TextIO, library: NgspiceLibrary | None = None) -> None:
    """Carry out requests until the input ends."""

    def send(answer: dict[str, Any]) -> None:
        answers.write(f"{ANSWER_MARK}{json.dumps(answer)}\n")
        answers.flush()

    heard = Heard()
    try:
        session = NgspiceSession(library, heard)
    except NgspiceError as exc:
        send({"id": READY, "error": str(exc)})
        return
    send({"id": READY})
    for line in requests:
        if not line.strip():
            continue
        request = json.loads(line)
        number = request["id"]
        plots: tuple[PlotData, ...] = ()
        try:
            approve(request["approved"])
            keep = request["keep"]
            options = RunOptions(save=tuple(request["save"]), keep=None if keep is None else tuple(keep))
            plots, remarks = carry_out(session, heard, request["lines"], options, request["heals"])
            folder = Path(request["folder"])
            described = [write_plot(plot, folder / f"{number}-{index}.bin") for index, plot in enumerate(plots)]
            answer = {"id": number, "plots": described, "remarks": remarks}
        except (NgspiceError, OSError) as exc:
            answer = {"id": number, "error": str(exc)}
        finally:
            for plot in plots:
                plot.close()
        send(answer)
    session.close()


def _lines_until_the_end(source: TextIO) -> Iterator[str]:
    """Pass on lines, but end the process at once if the program that started it is gone."""
    waiting: queue.SimpleQueue[str | None] = queue.SimpleQueue()

    def listen() -> None:
        folder = ""
        for line in source:
            if line.strip() == "quit":
                waiting.put(None)
                return
            folder = json.loads(line).get("folder", folder)
            waiting.put(line)
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        os._exit(1)

    threading.Thread(target=listen, daemon=True).start()
    while (line := waiting.get()) is not None:
        yield line


def parse_answer(line: str) -> dict[str, Any] | None:
    """Return an answer, or None for other output."""
    if not line.startswith(ANSWER_MARK):
        return None
    answer: dict[str, Any] = json.loads(line[len(ANSWER_MARK) :])
    return answer


def empty_view() -> np.ndarray[Any, np.dtype[np.float64]]:
    """Return a column without rows, as a file without rows cannot be mapped."""
    return np.empty(0)


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    serve(_lines_until_the_end(sys.stdin), sys.stdout)
