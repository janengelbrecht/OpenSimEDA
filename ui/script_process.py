"""Talks to the process that runs scripts and searches."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QProcess, Signal

from core.models import Project
from core.code.security import approved
from core.script_host import parse_answer
from ui.background import make_process


class ScriptProcess(QObject):
    """Sends requests to :mod:`core.script_host`, one at a time.

    The process is started when it is first needed, and lives on until it is
    stopped, so that names a script defines are there for the next one.

    Signals:
        output: Text that was printed, and whether it is an error.
        plotted: Numbers to show; see :mod:`core.script_host`.
        progressed: How far a search has come.
        finished: The error or an empty text, and the changed project as a
            dictionary or None.
    """

    output = Signal(str, bool)
    plotted = Signal(dict)
    progressed = Signal(dict)
    finished = Signal(str, object)

    def __init__(self, parent: QObject | None = None, command: Sequence[str] = ()) -> None:
        super().__init__(parent)
        self._command = tuple(command) or (sys.executable, "-m", "core.script_host")
        self._process: QProcess | None = None
        self._count = 0
        self._is_busy = False
        self._received = b""

    @property
    def is_busy(self) -> bool:
        """Whether a request is being carried out."""
        return self._is_busy

    def start(self, project: Project, request: Mapping[str, Any]) -> None:
        """Carry out a request with a copy of the project."""
        if self._is_busy:
            raise RuntimeError("the last request is still being carried out")
        self._count += 1
        folder = str(project.folder) if isinstance(project.folder, Path) else ""
        message = {"id": self._count, "project": project.to_dict(), "folder": folder, "approved": approved(), **request}
        self._is_busy = True
        if self._process is None:
            self._launch()
        if self._process is not None:  # else it could not be started, which has been reported
            self._process.write(json.dumps(message).encode() + b"\n")

    def _launch(self) -> None:
        self._received = b""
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
        self._received += bytes(self._process.readAllStandardOutput().data())
        *lines, self._received = self._received.split(b"\n")
        for line in lines:
            answer = parse_answer(line.decode("utf-8", "replace").strip())
            if answer is not None and answer["id"] == self._count and self._is_busy:
                self._take(answer)

    def _take(self, answer: Mapping[str, Any]) -> None:
        if "output" in answer:
            self.output.emit(answer["output"], answer["is_error"])
        elif "plot" in answer:
            self.plotted.emit(answer["plot"])
        elif "progress" in answer:
            self.progressed.emit(answer["progress"])
        elif answer.get("done"):
            self._is_busy = False
            self.finished.emit(answer["error"], answer["project"])

    def _on_ended(self, *_reason: object) -> None:
        if self._process is None:
            return
        self._read()  # what it said last
        self._forget()
        if self._is_busy:
            self._is_busy = False
            self.finished.emit("The Python process has ended unexpectedly. The next script starts a new one.", None)

    def _forget(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.blockSignals(True)
            process.kill()
            process.waitForFinished(2000)
            process.deleteLater()

    def stop(self) -> None:
        """End whatever is going on. Names that scripts have defined are lost."""
        self._forget()
        if self._is_busy:
            self._is_busy = False
            self.finished.emit("Stopped.", None)

    def close(self) -> None:
        """End the process without telling anyone."""
        self._is_busy = False
        self._forget()
