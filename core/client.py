"""Controls OpenSimEDA from another Python program, while it simulates.

This file needs nothing but NumPy, so it can be copied into any project::

    from client import Simulator

    with Simulator.launch("filter.cir") as simulator:  # without a window
        simulator["R1"] = 4700
        simulator.run()
        print(simulator.read("V(out)").max(), simulator.measure("RMS V(out)"))

    simulator = Simulator.connect()  # to the program on the screen

To change values during a simulation, start it without waiting for it::

    simulator.realtime(step=1e-6, speed=1e-3)
    while simulator.latest("V(out)")[1] < 5:
        simulator["R1"] = simulator.value("R1") * 1.01
    simulator.stop()

To use a circuit inside your own program, without a socket, see :mod:`core.api`.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Any

import numpy as np

_POLL = 0.01
_SLOWEST_POLL = 0.1
_PROGRAM = Path(__file__).resolve().parent.parent / "main.py"


class SimulatorError(Exception):
    """OpenSimEDA could not do what was asked, or cannot be reached."""


class Simulator:
    """A connection to OpenSimEDA.

    Args:
        port: Where it listens.
        token: The secret that it has told.
        process: The process, if it was started from here. It ends with the connection.
    """

    def __init__(self, port: int, token: str, process: subprocess.Popen[str] | None = None) -> None:
        self._process = process
        try:
            self._socket = socket.create_connection(("127.0.0.1", port), timeout=30)
        except OSError as exc:
            raise SimulatorError(f"OpenSimEDA does not answer: {exc}") from exc
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._file = self._socket.makefile("rb")
        self.title = str(self._request({"token": token})[0]["title"])

    @classmethod
    def connect(cls, note: str | Path | None = None) -> Simulator:
        """Connect to the program on the screen.

        "Allow Programs to Connect" in its Simulate menu must be on.
        """
        root = Path(__file__).resolve().parent.parent
        usual = root / "user" if (root / "portable").exists() else Path.home() / "OpenSimEDA"
        folder = Path(os.environ.get("OPENSIMEDA_LIBRARY") or usual / "library")
        path = folder / "server.json" if note is None else Path(note)
        try:
            details = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SimulatorError("OpenSimEDA is not open, or does not allow programs to connect (see its Simulate menu)") from exc
        return cls(details["port"], details["token"])

    @classmethod
    def launch(cls, circuit: str | Path, allow_code: bool = False, program: str | Path = _PROGRAM, python: str = sys.executable) -> Simulator:
        """Start OpenSimEDA without a window, and open a circuit in it.

        Args:
            allow_code: Whether program code in the circuit may run. Only for circuits that you trust.
            program: The ``main.py`` of OpenSimEDA.
            python: The Python that has what it needs.
        """
        command = [python, str(program), "--serve", str(Path(circuit).resolve()), "--with-parent"]
        process = subprocess.Popen(
            [*command, "--allow-code"] if allow_code else command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )  # fmt: skip
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("{"):
                details = json.loads(line)
                return cls(details["port"], details["token"], process)
        process.wait()
        raise SimulatorError(f"{circuit} could not be opened; see the messages of the program")

    def close(self) -> None:
        """End the connection, and the program if it was started from here."""
        self._file.close()
        self._socket.close()
        process, self._process = self._process, None
        if process is not None:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()  # it ends with its input
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def __enter__(self) -> Simulator:
        return self

    def __exit__(self, _kind: type[BaseException] | None, _error: BaseException | None, _trace: TracebackType | None) -> None:
        self.close()

    def _request(self, request: Mapping[str, Any]) -> tuple[dict[str, Any], bytes]:
        try:
            self._socket.sendall(json.dumps(request).encode() + b"\n")
            line = self._file.readline()
            if not line:
                raise SimulatorError("OpenSimEDA has closed the connection")
            answer: dict[str, Any] = json.loads(line)
            data = self._file.read(answer.get("bytes", 0))
        except (OSError, ValueError) as exc:
            raise SimulatorError(f"the connection failed: {exc}") from exc
        if "error" in answer:
            raise SimulatorError(answer["error"])
        return answer, data

    def _do(self, command: str, **arguments: Any) -> dict[str, Any]:
        return self._request({"command": command, **arguments})[0]

    # -- the circuit ---------------------------------------------------------------- #

    def parts(self) -> dict[str, str]:
        """Return the values of the parts on the top-level sheet, by name."""
        found: dict[str, str] = self._do("parts")["parts"]
        return found

    def directives(self) -> list[str]:
        """Return the SPICE directives on the top-level sheet."""
        found: list[str] = self._do("parts")["directives"]
        return found

    def __getitem__(self, name: str) -> str:
        for reference, value in self.parts().items():
            if reference.casefold() == name.casefold():
                return value
        raise SimulatorError(f"there is no part called {name}")

    def __setitem__(self, name: str, value: str | float) -> None:
        self.set({name: value})

    def value(self, name: str) -> float:
        """Return the value of a part as a number.

        Raises:
            SimulatorError: if it is not one.
        """
        numbers: dict[str, float] = self._do("parts")["numbers"]
        for reference, number in numbers.items():
            if reference.casefold() == name.casefold():
                return number
        raise SimulatorError(f"{name} is {self[name]}, which is not a number")

    def set(self, values: Mapping[str, str | float]) -> bool:
        """Change parts and ``.param`` directives, by name.

        Returns:
            Whether a simulation in progress goes on with the new values.
        """
        return bool(self._do("set", values=dict(values))["is_live"])

    def set_analysis(self, directive: str) -> None:
        """Choose what to simulate, such as ``.tran 1u 5m``. Other analyses are turned off."""
        self._do("analysis", directive=directive)

    # -- the simulation ---------------------------------------------------------------- #

    def run(self, analysis: str = "", wait: bool = True, timeout: float | None = None) -> None:
        """Simulate.

        Args:
            analysis: What to simulate, if not what is on the sheet; see :meth:`set_analysis`.
            wait: Whether to wait for the end.
            timeout: How many seconds to wait at most.
        """
        if analysis:
            self.set_analysis(analysis)
        self._do("run")
        if wait:
            self.wait(timeout)

    def realtime(self, step: float, speed: float) -> None:
        """Simulate until :meth:`stop`; ``speed`` is simulated seconds per second."""
        self._do("realtime", step=repr(float(step)), speed=repr(float(speed)))

    def state(self) -> dict[str, Any]:
        """Return ``state``, ``is_active``, ``progress`` in percent, ``time``, ``runs`` and ``messages``."""
        return self._do("state")

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the end of the simulation.

        Raises:
            SimulatorError: if it fails, or takes too long.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        pause = _POLL
        while (state := self.state())["is_active"]:
            if deadline is not None and time.monotonic() > deadline:
                raise SimulatorError(f"the simulation takes more than {timeout} s")
            time.sleep(pause)
            pause = min(1.2 * pause, _SLOWEST_POLL)
        if state["state"] == "failed" or not state["runs"]:
            raise SimulatorError("the simulation failed: " + ("; ".join(state["messages"]) or "there are no results"))

    def pause(self) -> None:
        """Halt the simulation for now."""
        self._do("pause")
        while self.state()["state"] == "running":  # it ends the present time step first
            time.sleep(_POLL)

    def resume(self) -> None:
        """Go on after :meth:`pause`."""
        self._do("resume")

    def stop(self) -> None:
        """End the simulation. What it has found so far is kept."""
        self._do("stop")
        while self.state()["is_active"]:
            time.sleep(_POLL)

    # -- results --------------------------------------------------------------------------- #

    def results(self) -> list[dict[str, Any]]:
        """Return ``analysis``, ``step``, ``x``, ``points`` and ``signals`` of each run."""
        found: list[dict[str, Any]] = self._do("results")["runs"]
        return found

    def measurements(self) -> list[dict[str, float]]:
        """Return the figures of the ``.meas`` directives, for each run."""
        found: list[dict[str, float]] = self._do("results")["measurements"]
        return found

    def read(self, expression: str, run: int | None = None) -> np.ndarray[Any, np.dtype[Any]]:
        """Return a signal, or an expression such as ``V(out)*I(R1)``, at every point.

        Args:
            run: The number of the run, from 0; the first that has the signal if omitted.
        """
        parts: list[np.ndarray[Any, np.dtype[Any]]] = []
        count = 0
        while True:
            answer, data = self._request({"command": "read", "expression": expression, "run": run, "start": count})
            parts.append(np.frombuffer(data, dtype=np.complex128 if answer["is_complex"] else np.float64))
            run, count = answer["run"], count + len(parts[-1])
            if count >= answer["points"] or not len(parts[-1]):
                return np.concatenate(parts)

    def x(self, run: int = 0) -> np.ndarray[Any, np.dtype[Any]]:
        """Return the time, frequency or swept value of a run."""
        return self.read("", run)

    def latest(self, *expressions: str) -> list[float]:
        """Return the time, and what the expressions are at that moment."""
        found: list[float] = np.frombuffer(self._request({"command": "latest", "expressions": expressions})[1]).tolist()
        return found

    def measure(self, text: str, run: int | None = None) -> float:
        """Measure something in the words of ``.meas``, such as ``MAX V(out)``."""
        return float(self._do("measure", text=text, run=run)["value"])
