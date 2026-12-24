"""A stand-in for ngspice.dll, for machines without it.

The functions are real C function pointers with the same signatures as in the
DLL, and data is passed in real C structures from a separate thread. The engine
therefore runs exactly the same ctypes code as with the real library. The fake
simulates circuits of R, C, E and V (DC, SIN or external) with .tran, .op and .ac, and
imitates the quirks listed in ``core.engine.bindings``.

``tests/test_engine.py`` runs the same tests on both, which keeps it honest.
"""

from __future__ import annotations

import ctypes
import math
import re
import threading
import time
from collections.abc import Callable
from ctypes import CFUNCTYPE, POINTER, c_char_p, c_double, c_int, c_void_p, pointer
from typing import Any

import numpy as np

from core.engine import bindings as b
from core.models import parse_spice_value

Emit = Callable[[list[complex]], bool]


class FakeCircuit:
    """Nodal analysis of a small linear circuit."""

    def __init__(self, lines: list[str]) -> None:
        self.title = lines[0]
        self.analyses: list[list[str]] = []
        self.errors: list[str] = []
        self.missing_include = ""
        self.resistors: dict[str, tuple[str, str, float]] = {}
        self.capacitors: dict[str, tuple[str, str, float]] = {}
        self.sources: dict[str, tuple[str, str, list[float]]] = {}
        self.controlled: dict[str, tuple[str, str, str, str, float]] = {}
        self.external: Callable[[str, float], float] | None = None
        for number, line in enumerate(lines[1:], start=2):
            self._parse(number, line.lower().split())
        self.nodes = sorted(
            ({n for part in (self.resistors, self.capacitors, self.sources) for item in part.values() for n in item[:2]}
            | {n for item in self.controlled.values() for n in item[:4]})
            - {"0"}
        )

    def _parse(self, number: int, words: list[str]) -> None:
        if not words or words[0] in (".end", ".save") or words[0].startswith("*"):
            return
        name = words[0]
        if name == ".include":
            self.missing_include = words[1]
        elif name in (".tran", ".op", ".ac"):
            self.analyses.append(words)
        elif name[0] in "rc":
            table = self.resistors if name[0] == "r" else self.capacitors
            table[name] = (words[1], words[2], parse_spice_value(words[3]))
        elif name[0] == "e":
            self.controlled[name] = (words[1], words[2], words[3], words[4], parse_spice_value(words[5]))
        elif name[0] == "v" and words[-1] == "external":
            self.sources[name] = (words[1], words[2], [])
        elif name[0] == "v":
            text = " ".join(words[3:])
            if match := re.search(r"sin\s*\(([^)]*)\)", text):
                values = [parse_spice_value(item) for item in match.group(1).split()]
            else:
                values = [parse_spice_value(text.removeprefix("dc ").split()[0])]
            self.sources[name] = (words[1], words[2], values)
        else:
            kind = "unimplemented dot command" if name[0] == "." else "unknown device type"
            self.errors.append(f"Error on line {number} or its substitute:\n  {' '.join(words)}\n{kind} '{name}'")

    @property
    def vectors(self) -> list[str]:
        """Names in the order ngspice uses: branches first, nodes last."""
        return [f"{name}#branch" for name in (*self.sources, *self.controlled)] + self.nodes[::-1]

    def solve(self, t: float, step: float | None, before: dict[str, float]) -> list[complex]:
        """Solve one point: a backward Euler step, or DC if ``step`` is None."""
        rhs_c = {name: value / step * before[name] if step else 0.0 for name, (_, _, value) in self.capacitors.items()}
        conductance = {name: value / step if step else 0.0 for name, (_, _, value) in self.capacitors.items()}
        ask = self.external or (lambda _name, _time: 0.0)
        levels = [self._level(values, t) if values else ask(name, t) for name, (_, _, values) in self.sources.items()]
        return self._solve(conductance, rhs_c, levels)

    def solve_ac(self, frequency: float) -> list[complex]:
        """Solve one frequency, with every source at 1 V AC."""
        admittance = {name: 2j * math.pi * frequency * value for name, (_, _, value) in self.capacitors.items()}
        return self._solve(admittance, dict.fromkeys(self.capacitors, 0.0), [1.0] * len(self.sources))

    def _solve(self, admittance: Any, injected: dict[str, float], levels: list[float]) -> list[complex]:
        index = {node: i for i, node in enumerate(self.nodes)}
        size = len(index) + len(self.sources) + len(self.controlled)
        matrix, rhs = np.zeros((size + 1, size + 1), complex), np.zeros(size + 1, complex)
        row = lambda node: index.get(node, size)  # noqa: E731  ground goes to a spare row
        parts = [(a, z, 1 / value, 0.0) for a, z, value in self.resistors.values()]
        parts += [(a, z, admittance[name], injected[name]) for name, (a, z, _) in self.capacitors.items()]
        for a, z, y, current in parts:
            for p, q in ((a, z), (z, a)):
                matrix[row(p), row(p)] += y
                matrix[row(p), row(q)] -= y
            rhs[row(a)] += current
            rhs[row(z)] -= current
        for k, (a, z, _) in enumerate(self.sources.values(), start=len(index)):
            matrix[row(a), k] = matrix[k, row(a)] = 1
            matrix[row(z), k] = matrix[k, row(z)] = -1
            rhs[k] = levels[k - len(index)]
        for k, (a, z, p, q, gain) in enumerate(self.controlled.values(), start=len(index) + len(self.sources)):
            for node, sign in ((a, 1), (z, -1)):
                matrix[row(node), k] += sign
                matrix[k, row(node)] += sign
            matrix[k, row(p)] -= gain
            matrix[k, row(q)] += gain
        solution = np.linalg.solve(matrix[:size, :size], rhs[:size])
        branches = [complex(solution[k]) for k in range(len(index), size)]
        return branches + [complex(solution[index[node]]) for node in reversed(self.nodes)]

    @staticmethod
    def _level(values: list[float], t: float) -> float:
        if len(values) == 1:
            return values[0]
        return values[0] + values[1] * math.sin(2 * math.pi * values[2] * t)

    def capacitor_voltages(self, solution: list[complex]) -> dict[str, float]:
        """Extract the state that carries over to the next step."""
        level = dict(zip(self.vectors, solution)) | {"0": 0j}
        return {name: (level[a] - level[z]).real for name, (a, z, _) in self.capacitors.items()}


class FakeNgspice:
    """Pass an instance to :class:`NgspiceLibrary` in place of a ``CDLL``."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.initializations = 0
        self.circuit: FakeCircuit | None = None
        self._callbacks: tuple[Any, ...] = ()
        self._sync: tuple[Any, ...] = ()
        self._thread: threading.Thread | None = None
        self._busy = False
        self._interrupt = False
        self._state: tuple[float, dict[str, float], int, str] | None = None
        self._stored = True
        self._memory_check = True
        self._history: dict[str, list[complex]] = {}
        self._plots = 0
        self._keep: list[Any] = []
        for name, (result, arguments) in b.PROTOTYPES.items():
            # A C callback can only return simple types; pointers are one size.
            simple = c_int if result is c_int else c_void_p
            arguments = tuple(POINTER(c_char_p) if a == POINTER(c_char_p) else a for a in arguments)
            setattr(self, name, CFUNCTYPE(simple, *arguments)(getattr(self, f"_{name}")))

    # -- exported functions --------------------------------------------------- #

    def _ngSpice_Init(self, *arguments: Any) -> int:
        self.initializations += 1
        self._sync = ()  # the real library has been loaded again
        # Copies, as the library would hold plain function addresses.
        self._callbacks = tuple(type(f)(ctypes.cast(f, c_void_p).value or 0) for f in arguments[:6])
        self._say("** ngspice-fake shared library", "stdout")
        return 0

    def _ngSpice_Init_Sync(self, *arguments: Any) -> int:
        self._sync = tuple(type(f)(ctypes.cast(f, c_void_p).value or 0) for f in arguments[:3])
        return 0

    def _ask_voltage(self, name: str, time_now: float) -> float:
        value = c_double()
        self._sync[0](pointer(value), time_now, name.encode(), 0, None)
        return value.value

    def _ngSpice_Circ(self, array: Any) -> int:
        self.circuit = circuit = FakeCircuit(b.decode_list(array))
        self._state = None
        if self._sync:
            circuit.external = self._ask_voltage
        if circuit.missing_include:
            self.circuit = None
            self._say(f"Error: Could not find include file {circuit.missing_include}")
            self._callbacks[2](1, False, False, 0, None)
            return 1
        self._say(f"Circuit: {circuit.title}", "stdout")
        for text in circuit.errors:
            for line in text.splitlines():
                self._say(line)
        return 0

    def _ngSpice_Command(self, data: bytes) -> int:
        text = data.decode()
        self.commands.append(text)
        words = text.split()
        if words[0] == "bg_halt":
            self._halt()
        elif self._busy:
            self._say(f'Warning: cannot execute "{text}", type "bg_halt" first')
        elif words[0] in ("bg_run", "bg_resume"):
            self._begin(resume=words[0] == "bg_resume")
        elif words[0] == "alter":
            self._alter(text)
        elif words[0] == "save":
            self._stored = self._stored and "none" not in words
        elif words[0] == "remcirc":
            self.circuit = None
        elif text == "set no_mem_check":
            self._memory_check = False
        elif words[0] not in ("destroy", "set", "codemodel"):
            self._say(f"{words[0]}: no such command available in ngspice")
        return 0

    def _ngGet_Vec_Info(self, name: bytes) -> int | None:
        values = self._history.get(name.decode())
        if not values:
            return None
        array = (c_double * len(values))(*(value.real for value in values))
        info = b.VectorInfo(name, 1, 1, ctypes.cast(array, POINTER(c_double)), None, len(values))
        self._keep = [array, info]
        return ctypes.addressof(info)

    def _ngSpice_CurPlot(self) -> int | None:
        self._keep = [ctypes.create_string_buffer(f"tran{self._plots}".encode())]
        return ctypes.addressof(self._keep[0])

    def _ngSpice_AllPlots(self) -> int | None:
        return self._string_list([f"tran{self._plots}"])

    def _ngSpice_AllVecs(self, _plot: bytes) -> int | None:
        return self._string_list(list(self._history))

    def _ngGet_Evt_NodeInfo(self, name: bytes) -> int | None:
        if name != b"clk":
            return None
        events = [b.EventData(0, 1e-6 * i, value) for i, value in enumerate((b"0s", b"1s", b"Uu"))]
        array = (POINTER(b.EventData) * len(events))(*(pointer(event) for event in events))
        node = b.EventNodeData(array, len(events))
        self._keep = [events, array, node]
        return ctypes.addressof(node)

    def _ngSpice_AllEvtNodes(self) -> int | None:
        return self._string_list(["clk"])

    def _string_list(self, names: list[str]) -> int:
        self._keep = [(c_char_p * (len(names) + 1))(*(name.encode() for name in names), None)]
        return ctypes.addressof(self._keep[0])

    # -- behaviour --------------------------------------------------------------- #

    def _say(self, text: str, stream: str = "stderr") -> None:
        self._callbacks[0](f"{stream} {text}\n".encode(), 0, None)

    def _halt(self) -> None:
        if self._thread is not None and self._busy:
            self._interrupt = True
            self._thread.join()
            time.sleep(0.02)  # the real one polls slowly
        self._say("Background thread stopped with timeout = 0", "stdout")

    def _begin(self, resume: bool) -> None:
        self._busy, self._interrupt = True, False
        self._thread = threading.Thread(target=self._simulate, args=(resume,), daemon=True)
        self._thread.start()

    def _alter(self, text: str) -> None:
        match = re.fullmatch(r"alter @?([\w.]+)(?:\[(\w+)\])? = (?:\[ (.*) \]|(\S+))", text)
        circuit = self.circuit
        assert match and circuit
        name, _, vector, scalar = match.groups()
        for table in (circuit.resistors, circuit.capacitors):
            if name in table:
                table[name] = (*table[name][:2], float(scalar))
                return
        if name in circuit.sources:
            values = [float(item) for item in (vector or scalar).split()]
            circuit.sources[name] = (*circuit.sources[name][:2], values)
            return
        self._say(f"Error: no such device or model name {name}")

    def _simulate(self, resume: bool) -> None:
        time.sleep(0.005)  # the real thread takes a moment to start, too
        self._callbacks[5](False, 0, None)
        try:
            self._run_analyses(resume)
        finally:
            self._busy = False
            self._callbacks[5](True, 0, None)

    def _run_analyses(self, resume: bool) -> None:
        circuit = self.circuit
        if circuit is None or circuit.errors:
            self._say("Error: circuit not parsed.")
            return
        if not circuit.analyses:
            self._say("Warning: No job (tran, ac, op etc.) defined:")
            self._say("run simulation not started")
            return
        try:
            for words in circuit.analyses:
                if words[0] == ".op":
                    self._emit_plot("op", "Operating Point", circuit.vectors, False)([*circuit.solve(0, None, {})])
                elif words[0] == ".ac":
                    emit = self._emit_plot("ac", "AC Analysis", [*circuit.vectors, "frequency"], True)
                    start, stop = parse_spice_value(words[3]), parse_spice_value(words[4])
                    count = round(math.log10(stop / start) * int(words[2])) + 1
                    for frequency in np.geomspace(start, stop, count):
                        emit([*circuit.solve_ac(frequency), complex(frequency)])
                elif not self._transient(circuit, words, resume):
                    self._say("doAnalyses: pause requested")
                    self._say("run simulation interrupted")
                    return
        except np.linalg.LinAlgError:
            self._say("Warning: singular matrix:  check node")
            self._say("doAnalyses: TRAN:  Timestep too small; initial timepoint: cause unrecorded.")
            self._say("run simulation(s) aborted")

    def _transient(self, circuit: FakeCircuit, words: list[str], resume: bool) -> bool:
        step, stop = parse_spice_value(words[1]), parse_spice_value(words[2])
        if self._memory_check and stop / step * 8 * (len(circuit.vectors) + 1) > 1e9:
            self._say("Error: memory required (29.802 GB), made of")
            self._callbacks[2](1, False, False, 0, None)
            self._say("run simulation(s) aborted")
            return True
        resume = resume and self._state is not None
        if resume and self._state is not None:
            t, charge, index, name = self._state
        else:
            index, name = 0, ""
            if "uic" in words:
                t, charge = 0.0, dict.fromkeys(circuit.capacitors, 0.0)
            else:
                t, charge = 0.0, circuit.capacitor_voltages(circuit.solve(0, None, {}))
        emit = self._emit_plot("tran", "Transient Analysis", [*circuit.vectors, "time"], False, index, name)
        name = name or f"tran{self._plots}"
        largest = step
        while t < stop * (1 - 1e-12):
            if self._sync:
                offered = c_double(largest)
                self._sync[2](t, pointer(offered), step, 0, 0, 0, None)
                step = offered.value
            t += step
            values = circuit.solve(t, step, charge)
            charge = circuit.capacitor_voltages(values)
            index += 1
            self._state = (t, charge, index, name)
            emit([*values, complex(t)])
            if index % 100 == 0:
                self._callbacks[1](f"tran: {min(100.0, 100 * t / stop):.1f}%".encode(), 0, None)
            if self._interrupt:
                return False
        self._state = None
        return True

    def _emit_plot(
        self, kind: str, title: str, names: list[str], is_complex: bool, index: int = 0, name: str = ""
    ) -> Emit:
        """Announce a plot and return a function that sends one point."""
        if not name:
            self._plots += 1
            self._history = {}
        plot = name or f"{kind}{self._plots}"
        encoded = [item.encode() for item in names]
        infos = [b.VecInfo(i, item, not is_complex, None, None) for i, item in enumerate(encoded)]
        info_array = (POINTER(b.VecInfo) * len(infos))(*(pointer(item) for item in infos))
        everything = b.VecInfoAll(title.encode(), b"fake", b"today", plot.encode(), len(infos), info_array)
        self._callbacks[4](pointer(everything), 0, None)

        values = [b.VecValues(item, 0, 0, item == encoded[-1], is_complex) for item in encoded]
        value_array = (POINTER(b.VecValues) * len(values))(*(pointer(item) for item in values))
        message = b.VecValuesAll(len(values), index, value_array)

        def emit(point: list[complex]) -> bool:
            for item, vector_name, value in zip(values, names, point, strict=True):
                item.creal, item.cimag = value.real, value.imag
                if not self._stored:
                    self._history[vector_name] = []
                self._history.setdefault(vector_name, []).append(value)
            self._callbacks[3](pointer(message), len(values), 0, None)
            message.index += 1
            return True

        return emit
