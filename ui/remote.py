"""Lets other programs on this computer control the simulation, through a socket.

:mod:`core.client` is the other end. Each request is a line of JSON with a
``command``, and is answered by a line of JSON. If the answer has ``bytes``,
that many bytes follow, which are numbers in double precision. So results never
have to be written as text.

Only programs on the same computer can connect, and they must know a secret
that is new each time. It is in a file that belongs to the user. No command
reads or writes files, and program code in a circuit needs the same approval
as always.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QHostAddress, QTcpServer, QTcpSocket

from core.analysis.dataset import Dataset
from core.analysis.deck import AnalysisError
from core.analysis.expression import ExpressionError, parse_expression
from core.analysis.measure import parse_measurement
from core.api import Circuit
from core.engine.session import SimulationState, analysis_cards
from core.models import ModelError, Severity, TextKind, parse_spice_value
from ui.dialogs import write_directive
from ui.document import Document
from ui.simulation import SimulationController

PROTOCOL = 1
MOST_ROWS = 1 << 19
"""How many points an answer has at most."""

_LONGEST_LINE = 1 << 20
_LONGEST_GREETING = 1 << 10
_MOST_MESSAGES = 200
_ENDED = (SimulationState.FINISHED, SimulationState.FAILED, SimulationState.IDLE)

Reply = tuple[dict[str, Any], bytes]


class RemoteControl(QObject):
    """Answers other programs on behalf of an open project.

    Args:
        document: The project.
        simulation: What simulates it.

    Signals:
        connected: A program has connected.
    """

    connected = Signal()

    def __init__(self, document: Document, simulation: SimulationController, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._document = document
        self._simulation = simulation
        self._server = QTcpServer(self)
        self._server.newConnection.connect(self._on_connection)
        self._token = ""
        self._note: Path | None = None
        self._clients: dict[QTcpSocket, bool] = {}  # whether they have told the secret
        self._messages: list[str] = []
        self._is_starting = False
        self._progress = 0.0
        simulation.log.connect(self._on_log)
        simulation.state_changed.connect(self._on_state)
        simulation.progress.connect(self._on_progress)
        self._commands: dict[str, Callable[[dict[str, Any]], Reply | dict[str, Any]]] = {
            "parts": self._parts, "set": self._set, "analysis": self._analysis, "run": self._run, "realtime": self._realtime,
            "pause": self._pause, "resume": self._resume, "stop": self._stop, "state": self._state, "results": self._results,
            "read": self._read, "latest": self._latest, "measure": self._measure,
        }  # fmt: skip

    # -- connections --------------------------------------------------------------- #

    @property
    def is_open(self) -> bool:
        """Whether programs can connect."""
        return self._server.isListening()

    def open(self, note: Path | None = None) -> dict[str, Any]:
        """Let programs connect.

        Args:
            note: A file in which to write how to connect.

        Returns:
            The same: ``port`` and ``token``.

        Raises:
            OSError: if there is no port, or the file cannot be written.
        """
        if not self._server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0):
            raise OSError(self._server.errorString())
        self._token = secrets.token_urlsafe(32)
        details = {"port": self._server.serverPort(), "token": self._token, "process": os.getpid()}
        if note is not None:
            try:
                note.parent.mkdir(parents=True, exist_ok=True)
                note.unlink(missing_ok=True)
                # Readable by this user only, also where home folders are open to others.
                with os.fdopen(os.open(note, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
                    json.dump(details, file)
            except OSError:
                self._server.close()
                raise
            self._note = note
        return details

    def close(self) -> None:
        """Disconnect everyone."""
        self._server.close()
        for client in list(self._clients):
            client.abort()
        self._clients.clear()
        note, self._note = self._note, None
        if note is not None:
            try:
                if json.loads(note.read_text(encoding="utf-8")).get("process") == os.getpid():
                    note.unlink()
            except (OSError, ValueError):
                return  # another window has written its own, or it is gone

    def _on_connection(self) -> None:
        while (client := self._server.nextPendingConnection()) is not None:
            self._clients[client] = False
            client.readyRead.connect(lambda client=client: self._on_data(client))
            client.disconnected.connect(lambda client=client: self._forget(client))
            self._on_data(client)

    def _forget(self, client: QTcpSocket) -> None:
        self._clients.pop(client, None)
        client.deleteLater()

    def _on_data(self, client: QTcpSocket) -> None:
        while client in self._clients and client.canReadLine():
            line = bytes(client.readLine().data())
            if not self._clients[client] and not self._greet(client, line):
                return
            elif line.strip() and self._clients.get(client) is True:
                self._answer(client, line)
        longest = _LONGEST_LINE if self._clients.get(client) else _LONGEST_GREETING
        if client in self._clients and client.bytesAvailable() > longest and not client.canReadLine():
            client.abort()

    def _greet(self, client: QTcpSocket, line: bytes) -> bool:
        try:
            token = str(json.loads(line)["token"])
        except (ValueError, KeyError, TypeError):
            token = ""
        if not hmac.compare_digest(token.encode(), self._token.encode()):
            client.abort()
            return False
        self._clients[client] = True
        self.connected.emit()
        return True

    def _answer(self, client: QTcpSocket, line: bytes) -> None:
        data = b""
        try:
            request = json.loads(line)
            command = "greet" if "token" in request else str(request["command"])
            if command == "greet":
                answer: dict[str, Any] = {"protocol": PROTOCOL, "title": self._document.title}
            elif (action := self._commands.get(command)) is None:
                raise ModelError(f"there is no command {command!r}")
            else:
                reply = action(request)
                answer, data = reply if isinstance(reply, tuple) else (reply, b"")
        except (ModelError, ExpressionError, AnalysisError) as exc:
            answer = {"error": str(exc)}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            answer = {"error": f"the request is malformed: {exc!r}"}
        if data:
            answer["bytes"] = len(data)
        client.write(json.dumps(answer).encode() + b"\n" + data)

    # -- the circuit --------------------------------------------------------------- #

    def _parts(self, _request: dict[str, Any]) -> dict[str, Any]:
        circuit = Circuit(self._document.project)
        numbers = {}
        for part in circuit:
            try:
                numbers[part.reference] = part.number
            except ModelError:
                continue  # it is a model or a formula
        return {"parts": {part.reference: part.value for part in circuit}, "numbers": numbers, "directives": circuit.directives}

    def _set(self, request: dict[str, Any]) -> dict[str, Any]:
        values = {str(name): value if isinstance(value, str) else float(value) for name, value in request["values"].items()}
        circuit = Circuit(self._document.project)
        for name in values:
            if name not in circuit:
                circuit.parameter(name)  # tells if there is no such thing, before anything is changed
        with self._document.edit(self._document.project.root, f"Set {', '.join(list(values)[:3])}"):
            for name, value in values.items():
                if name in circuit:
                    circuit[name].value = value
                else:
                    circuit.set_parameter(name, value)
        return {"is_live": self._simulation.is_active and self._simulation.has_valid_results}

    def _analysis(self, request: dict[str, Any]) -> dict[str, Any]:
        directive = " ".join(str(request["directive"]).split())
        if not analysis_cards([directive]):
            raise ModelError(f"{directive!r} is not an analysis")
        root = self._document.project.root
        texts = [text for text in self._document.project.root_sheet.texts.values() if text.kind is TextKind.DIRECTIVE]
        written = write_directive([text.text for text in texts], directive.split()[0].casefold(), directive, is_alone=True)
        with self._document.edit(root, "Set up analysis"):
            if written is None:
                Circuit(self._document.project).add_directive(directive)
            else:
                for text, new in zip(texts, written):
                    text.text = new
        return {}

    # -- the simulation -------------------------------------------------------------- #

    def _on_log(self, text: str, severity: Severity) -> None:
        if severity is not Severity.INFO and len(self._messages) < _MOST_MESSAGES:
            self._messages.append(text)

    def _on_state(self, state: SimulationState) -> None:
        if state in _ENDED and not self._simulation.is_starting:  # otherwise it is about the run before
            self._is_starting = False

    def _on_progress(self, percent: float) -> None:
        self._progress = percent

    def _start(self, start: Callable[[], bool]) -> dict[str, Any]:
        self._messages.clear()
        self._progress, self._is_starting = 0.0, True
        if not start():
            self._is_starting = False
            raise ModelError("; ".join(self._messages) or "the simulation could not be started")
        return {}

    def _run(self, _request: dict[str, Any]) -> dict[str, Any]:
        return self._start(self._simulation.run)

    def _realtime(self, request: dict[str, Any]) -> dict[str, Any]:
        step, speed = (float(parse_spice_value(str(request[name]))) for name in ("step", "speed"))
        return self._start(lambda: self._simulation.start_realtime(step, speed))

    def _pause(self, _request: dict[str, Any]) -> dict[str, Any]:
        if self._simulation.state is SimulationState.RUNNING:
            self._simulation.toggle_pause()
        return {}

    def _resume(self, _request: dict[str, Any]) -> dict[str, Any]:
        if self._simulation.state is SimulationState.PAUSED:
            self._simulation.toggle_pause()
        return {}

    def _stop(self, _request: dict[str, Any]) -> dict[str, Any]:
        self._simulation.stop()
        self._is_starting = False
        return {}

    def _state(self, _request: dict[str, Any]) -> dict[str, Any]:
        simulation = self._simulation
        self._on_state(simulation.state)
        return {
            "state": simulation.state.value, "is_active": simulation.is_active or self._is_starting, "progress": self._progress,
            "time": simulation.simulated_time, "runs": len(simulation.datasets), "messages": self._messages,
        }  # fmt: skip

    # -- results ----------------------------------------------------------------------- #

    def _results(self, _request: dict[str, Any]) -> dict[str, Any]:
        runs = [
            {"analysis": data.analysis, "step": data.step, "x": data.x_name, "points": len(data) - data.first, "signals": data.names()}
            for data in self._simulation.datasets
        ]
        return {"runs": runs, "measurements": self._simulation.measured}

    def _chosen(self, run: int | None) -> Sequence[tuple[int, Dataset]]:
        numbered = list(enumerate(self._simulation.datasets))
        if run is None:
            return numbered
        if not 0 <= run < len(numbered):
            raise ModelError(f"there is no run {run}; there are {len(numbered)}")
        return [numbered[run]]

    def _read(self, request: dict[str, Any]) -> Reply:
        """Return a part of an expression, or of the axis if there is none."""
        text, problem = str(request.get("expression", "")), "there are no results"
        expression = parse_expression(text) if text else None
        for number, data in self._chosen(request.get("run")):
            first, stop = data.first, len(data)
            start = min(first + max(0, int(request.get("start", 0))), stop)
            end = min(start + MOST_ROWS, stop)
            try:
                if expression is None:
                    values = data.x(start, end)
                elif expression.is_local:
                    values = np.asarray(expression.evaluate(data, start, end))
                else:
                    values = np.asarray(expression.evaluate(data, first, stop))[start - first : end - first]
            except ExpressionError as exc:
                problem = str(exc)
                continue
            is_complex = bool(np.iscomplexobj(values))
            answer = {"run": number, "points": stop - first, "is_complex": is_complex}
            return answer, values.astype(np.complex128 if is_complex else np.float64).tobytes()
        raise ModelError(f"{text}: {problem}" if text else problem)

    def _latest(self, request: dict[str, Any]) -> Reply:
        """Return the last value of expressions, with the time first."""
        chosen = self._chosen(None)
        if not chosen or len(chosen[-1][1]) == 0:
            raise ModelError("there are no results yet")
        data = chosen[-1][1].frozen(1)  # so that all are from the same moment
        values = [float(data.x(0, 1)[0])]
        values += [float(np.real(np.asarray(parse_expression(str(text)).evaluate(data, 0, 1)))[0]) for text in request["expressions"]]
        return {}, np.array(values).tobytes()

    def _measure(self, request: dict[str, Any]) -> dict[str, Any]:
        text, problem = str(request["text"]), "there are no results"
        measurement = parse_measurement(f".meas result {text}")
        for number, data in self._chosen(request.get("run")):
            try:
                return {"value": float(measurement.evaluate(data, {})), "run": number}
            except (ModelError, ValueError) as exc:
                problem = str(exc)
        raise ModelError(f"{text}: {problem}")


class _Input(QObject):
    ended = Signal()

    def watch(self) -> None:
        """Wait for the end of the input, in a thread."""

        def wait() -> None:
            for _ in sys.stdin:
                continue
            self.ended.emit()

        threading.Thread(target=wait, daemon=True).start()


def serve(circuit: Path, allow_code: bool = False, with_parent: bool = False) -> int:
    """Open a circuit without a window, print how to connect, and answer until told to stop.

    Args:
        allow_code: Whether program code in the circuit may run.
        with_parent: Whether to stop when the input ends, as it does when the program that started this one ends.
    """
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from core.analysis.deck import without_commands
    from core.code.security import approve, approved, findings
    from core.engine.engine import SimulationEngine

    application = QApplication.instance() or QApplication(sys.argv[:1])
    opened = Circuit.open(circuit)
    if allow_code:
        opened.allow_code()
    document = Document()
    document.import_project(opened.project, circuit.stem)
    engine = SimulationEngine()
    simulation = SimulationController(document, engine)

    def may_run(deck: Sequence[str]) -> bool:
        found = findings(without_commands(deck))
        if allow_code:
            approve(item.mark for item in found)
        return all(item.mark in approved() for item in found)

    simulation.may_run = may_run
    control = RemoteControl(document, simulation)
    source = _Input()
    source.ended.connect(application.quit)
    print(json.dumps(control.open()), flush=True)
    if with_parent:
        source.watch()
    code = application.exec()
    control.close()
    simulation.close()
    return code
