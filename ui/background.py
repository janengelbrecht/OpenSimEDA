"""Runs short analyses in another process, without waiting for them."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from numpy.typing import NDArray
from PySide6.QtCore import QObject, QProcess, QProcessEnvironment

from core.code.security import approved
from core.engine.background import parse_answer

Data = dict[str, NDArray[Any]]
Receiver = Callable[[Data, str], None]
"""Gets the vectors, and an error message that is empty if all went well."""

_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class _Request:
    lines: tuple[str, ...]
    vectors: tuple[str, ...]
    receiver: Receiver


def make_process(parent: QObject) -> QProcess:
    """Return a process that can run the modules of this program."""
    process = QProcess(parent)
    environment = QProcessEnvironment.systemEnvironment()
    others = environment.value("PYTHONPATH")
    environment.insert("PYTHONPATH", os.pathsep.join(filter(None, (str(_ROOT), others))))
    process.setProcessEnvironment(environment)
    return process


class BackgroundAnalysis(QObject):
    """Sends decks to :mod:`core.engine.background`, one at a time.

    Requests that come faster than they can be answered are dropped, except
    for the latest one of each key. So a curve follows a knob being turned
    without falling behind.
    """

    def __init__(self, parent: QObject | None = None, command: Sequence[str] = ()) -> None:
        super().__init__(parent)
        self._command = tuple(command) or (sys.executable, "-m", "core.engine.background")
        self._process: QProcess | None = None
        self._waiting: dict[str, _Request] = {}
        self._current: tuple[int, str, _Request] | None = None
        self._count = 0
        self._output = b""

    @property
    def is_busy(self) -> bool:
        """Whether an answer is still to come."""
        return self._current is not None or bool(self._waiting)

    def request(self, key: str, lines: Sequence[str], vectors: Sequence[str], receiver: Receiver) -> None:
        """Run a deck and pass its vectors to ``receiver``."""
        self._waiting[key] = _Request(tuple(lines), tuple(vectors), receiver)
        self._send()

    def cancel(self, key: str) -> None:
        """Forget the requests of a key."""
        self._waiting.pop(key, None)
        if self._current is not None and self._current[1] == key:
            number, _, request = self._current
            self._current = number, "", _Request(request.lines, request.vectors, lambda _data, _error: None)

    def _send(self) -> None:
        if self._current is not None or not self._waiting:
            return
        key = next(iter(self._waiting))
        request = self._waiting.pop(key)
        self._count += 1
        self._current = self._count, key, request
        message = {"id": self._count, "lines": request.lines, "vectors": request.vectors, "approved": approved()}
        if self._process is None:
            self._start()
        if self._process is None:
            return  # it could not be started, which has been reported
        self._process.write(json.dumps(message).encode() + b"\n")

    def _start(self) -> None:
        self._output = b""
        self._process = make_process(self)
        self._process.readyReadStandardOutput.connect(self._read)
        self._process.readyReadStandardError.connect(self._drain)
        self._process.finished.connect(self._on_ended)
        self._process.errorOccurred.connect(self._on_ended)
        self._process.start(self._command[0], list(self._command[1:]))

    def _drain(self) -> None:
        if self._process is not None:
            self._process.readAllStandardError()  # a full pipe would block the process

    def _read(self) -> None:
        if self._process is None:
            return
        self._output += bytes(self._process.readAllStandardOutput().data())
        *lines, self._output = self._output.split(b"\n")
        for line in lines:
            answer = parse_answer(line.decode(errors="replace").strip())
            if answer is not None and self._current is not None and answer[0] == self._current[0]:
                self._finish(answer[1], answer[2])

    def _finish(self, data: Data, error: str) -> None:
        if self._current is None:
            return
        receiver, self._current = self._current[2].receiver, None
        receiver(data, error)
        self._send()

    def _on_ended(self, *_reason: object) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.blockSignals(True)
            process.kill()
            process.deleteLater()
            self._finish({}, "The process for background analyses has stopped.")

    def close(self) -> None:
        """End the process."""
        self._waiting.clear()
        self._current = None
        process, self._process = self._process, None
        if process is not None:
            process.blockSignals(True)
            process.closeWriteChannel()
            if not process.waitForFinished(2000):
                process.kill()
                process.waitForFinished(2000)
