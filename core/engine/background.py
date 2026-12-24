"""Runs short analyses in a process of its own.

ngspice.dll holds a single circuit, so an analysis next to a running transient
needs another copy of it. This module is that other process: it reads requests
from its input, one JSON object per line, and answers in the same way.

A request has ``id``, ``lines`` (a deck) and ``vectors``. The answer has the
``id`` and either ``error`` or ``data``, which maps each vector to the lists of
its real and imaginary parts.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable, Sequence
from typing import Any, TextIO

import numpy as np
from numpy.typing import NDArray

from core.code.security import approve
from core.engine.bindings import NgspiceError, NgspiceLibrary
from core.engine.session import NgspiceSession, SimulationState

ANSWER_MARK = "@@answer "
"""Precedes each answer, as ngspice may print lines of its own."""

_TIMEOUT = 20.0


def analyse(session: NgspiceSession, lines: Sequence[str], vectors: Sequence[str]) -> dict[str, NDArray[Any]]:
    """Run a deck and return some of its vectors, or all if none are named.

    Raises:
        NgspiceError: if the simulation fails or a vector does not exist.
    """
    session.load(lines)
    session.run()
    if session.wait(_TIMEOUT) is SimulationState.RUNNING:
        session.stop()
        raise NgspiceError(f"the analysis took longer than {_TIMEOUT:g} seconds")
    if session.state is not SimulationState.FINISHED or not session.plots:
        raise NgspiceError("\n".join(session.errors) or "the analysis failed")
    plot = session.plots[-1]
    try:
        return {name: plot.read(name) for name in vectors or plot.vectors}
    except KeyError as exc:
        raise NgspiceError(f"there is no signal {exc.args[0]!r}") from exc


def serve(requests: Iterable[str], answers: TextIO, library: NgspiceLibrary | None = None) -> None:
    """Answer requests until the input ends."""
    session: NgspiceSession | None = None
    for line in requests:
        if not line.strip():
            continue
        request = json.loads(line)
        answer: dict[str, Any] = {"id": request["id"]}
        try:
            session = session or NgspiceSession(library)
            approve(request.get("approved", ()))
            found = analyse(session, request["lines"], request["vectors"])
            answer["data"] = {name: [np.real(y).tolist(), np.imag(y).tolist()] for name, y in found.items()}
        except NgspiceError as exc:
            answer["error"] = str(exc)
        answers.write(f"{ANSWER_MARK}{json.dumps(answer)}\n")
        answers.flush()
    if session is not None:
        session.close()


def parse_answer(line: str) -> tuple[int, dict[str, NDArray[Any]], str] | None:
    """Return id, data and error of an answer, or None for other output."""
    if not line.startswith(ANSWER_MARK):
        return None
    answer = json.loads(line[len(ANSWER_MARK) :])
    data = {name: np.array(re, float) + 1j * np.array(im, float) for name, (re, im) in answer.get("data", {}).items()}
    return answer["id"], data, answer.get("error", "")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    serve(sys.stdin, sys.stdout)
