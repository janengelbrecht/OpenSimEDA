"""Synchronous control of ngspice, independent of Qt.

:class:`NgspiceSession` is driven from one controlling thread. The simulation
itself runs in ngspice's own background thread, which calls back into
:class:`_Callbacks` for every accepted time point.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import math
import re
import threading
import time
import weakref
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.code.blocks import CodeError
from core.code.runtime import CodeRunner
from core.code.security import BLOCK_MARK, harmless, require_approval
from core.engine import bindings, tuning
from core.engine.bindings import NgspiceError, NgspiceLibrary, decode, decode_list, ngspice_path
from core.engine.buffers import DEFAULT_RAM_LIMIT, FloatArray, RingBuffer, SampleBuffer, SampleStore
from core.engine.resources import StorageError
from core.engine.waveforms import continued

logger = logging.getLogger(__name__)

REALTIME_STOP = 1e6
"""End time in seconds of a "continuous" simulation, about eleven days."""

_MAX_LAG = 0.25
ANALYSES = frozenset(".tran .ac .dc .op .noise .tf .disto .pz .sens .sp .pss .hb .fra".split())
_OUTPUT_CARDS = frozenset(".wave .mc .wc .step .four .meas .measure .print .plot .save .probe".split())


class SimulationState(str, Enum):
    """What the simulator is doing."""

    IDLE = "idle"  # no circuit loaded
    READY = "ready"  # circuit loaded, nothing run yet
    RUNNING = "running"
    PAUSED = "paused"
    FINISHED = "finished"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Alteration:
    """A change to a device or model that keeps the simulation state.

    Args:
        target: Element name as in the netlist, or a model name.
        value: A number, or a sequence for vectors such as the ``sin``
            parameters of a source.
        parameter: Parameter to change; the element's main value if empty.
        is_model: Whether ``target`` is a ``.model``.
        origin: The drawn parameters of a waveform before the change. If
            given, a new frequency does not make the signal jump.
    """

    target: str
    value: float | tuple[float, ...]
    parameter: str = ""
    is_model: bool = False
    origin: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        for name in (self.target, self.parameter):
            if re.search(r"[\s\[\]=@;]", name):
                raise ValueError(f"invalid name: {name!r}")
        if not self.target or (self.is_model and not self.parameter):
            raise ValueError("an alteration needs a target, and for models a parameter")
        if not np.all(np.isfinite(self.value)):
            raise ValueError(f"cannot set {self.target} to a non-finite value")

    @property
    def key(self) -> tuple[str, str, bool]:
        """Identifies what is changed; a later change replaces an earlier one."""
        return self.target.casefold(), self.parameter.casefold(), self.is_model

    def command(self) -> str:
        """Return the ngspice command."""
        if isinstance(self.value, tuple):
            value = f"[ {' '.join(repr(float(item)) for item in self.value)} ]"
        else:
            value = repr(float(self.value))
        target = self.target.lower()
        if self.is_model:
            return f"altermod {target} {self.parameter.lower()} = {value}"
        if self.parameter:
            return f"alter @{target}[{self.parameter.lower()}] = {value}"
        return f"alter {target} = {value}"


@dataclass(frozen=True, slots=True)
class RunOptions:
    """How to run a circuit and what to keep.

    Attributes:
        speed: Simulated seconds per real second, or None for full speed.
        ring_rows: Keep only this many of the latest rows; None keeps all.
        save: Extra vectors to record, e.g. ``@r1[i]``.
        ram_limit: Bytes per plot before data goes to memory-mapped files.
        keep: Vectors to record, if not all. Patterns such as ``x1.*`` are
            allowed. The time or frequency is always kept, and so is everything
            if nothing matches.
    """

    speed: float | None = None
    ring_rows: int | None = None
    save: tuple[str, ...] = ()
    ram_limit: int = DEFAULT_RAM_LIMIT
    keep: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.speed is not None and not self.speed > 0:
            raise ValueError("speed must be positive")


def _plain(vector: str) -> str:
    """Return the name of a vector. ngspice calls node 5 "V(5)", but node out "out"."""
    return re.sub(r"^V\((\d+)\)$", r"\1", vector)


def is_scale(vector: str) -> bool:
    """Tell whether a vector is the horizontal axis."""
    return vector in ("time", "frequency") or vector.endswith("-sweep")


def _selected(vectors: Sequence[str], keep: Sequence[str]) -> list[int]:
    """Return the indices of the vectors to record."""
    patterns = [name.casefold() for name in keep]
    names = [vector.casefold() for vector in vectors]
    exact = set(patterns)
    # Square brackets belong to names such as @r1[i].
    loose = [re.compile(re.escape(text).replace(r"\*", ".*").replace(r"\?", ".")) for text in patterns if "*" in text or "?" in text]
    found = [i for i, name in enumerate(names) if name in exact or any(pattern.fullmatch(name) for pattern in loose)]
    if not found:
        return list(range(len(vectors)))
    return [i for i, name in enumerate(names) if i in set(found) or is_scale(name)]


class PlotData:
    """The vectors of one analysis, readable while the simulation runs."""

    def __init__(self, name: str, title: str, vectors: Sequence[str], is_complex: bool, buffer: SampleBuffer) -> None:
        self.name = name
        self.title = title
        self.vectors = tuple(map(_plain, vectors))
        self.is_complex = is_complex
        self.buffer = buffer
        self.digital: dict[str, DigitalEvents] = {}  # filled in when the run has finished
        self.is_kept = False  # set by an owner that will call close() itself
        self._columns = {vector.casefold(): index for index, vector in enumerate(self.vectors)}
        self.scale = next(filter(is_scale, reversed(self.vectors)), None)

    def __len__(self) -> int:
        """Return the number of points ever recorded."""
        return len(self.buffer)

    def resolve(self, name: str) -> str:
        """Return the ngspice name for ``out``, ``V(out)`` or ``I(R1)``.

        Raises:
            KeyError: if the plot does not contain it.
        """
        text = name.strip().casefold()
        candidates = [text]
        if match := re.fullmatch(r"([vi])\(\s*([^(),]+?)\s*\)", text):
            inner = match.group(2)
            candidates = [inner] if match.group(1) == "v" else [f"{inner}#branch", f"@{inner}[i]", f"@{inner}[id]"]
        for candidate in candidates:
            if candidate in self._columns:
                return self.vectors[self._columns[candidate]]
        raise KeyError(name)

    def __contains__(self, name: str) -> bool:
        try:
            self.resolve(name)
        except KeyError:
            return False
        return True

    def read(self, name: str, start: int = 0, stop: int | None = None) -> NDArray[Any]:
        """Return a copy of a vector; complex for AC analyses.

        ``start`` and ``stop`` are absolute row numbers. While a ring buffer is
        being written, separate calls may see different rows: use
        :meth:`latest` to get matching vectors.
        """
        column = self._columns[self.resolve(name).casefold()]
        if not self.is_complex:
            return self.buffer.read(column, start, stop)
        return self.buffer.read(2 * column, start, stop) + 1j * self.buffer.read(2 * column + 1, start, stop)

    def latest(self, names: Sequence[str], start: int = 0) -> tuple[int, dict[str, FloatArray]]:
        """Return the index of the first row and matching parts of real vectors."""
        if self.is_complex:
            raise ValueError("latest() is for real plots")
        columns = {name: self._columns[self.resolve(name).casefold()] for name in names}
        if isinstance(self.buffer, RingBuffer):
            first, rows = self.buffer.snapshot(start)
            return first, {name: rows[:, column] for name, column in columns.items()}
        stop = len(self.buffer)
        first = min(max(start, 0), stop)
        return first, {name: self.buffer.read(column, first, stop) for name, column in columns.items()}

    def window(self, names: Sequence[str], span: float, end: float | None = None) -> tuple[FloatArray, dict[str, FloatArray]]:
        """Return the times and values of the last ``span`` seconds up to ``end``.

        Only that part is copied, so this is fast even while a long simulation
        runs. One more point is included on each side if there is one.
        """
        if self.scale != "time" or self.is_complex:
            raise ValueError("window() is for transient results")
        total = len(self)
        if total == self.buffer.first:
            return np.empty(0), {name: np.empty(0) for name in names}
        stop = total if end is None else min(self._row_at(end, total) + 1, total)
        last = self._time_at(stop - 1) if end is None else end
        start = max(self._row_at(last - span, stop) - 1, self.buffer.first)
        columns = [self.read("time", start, stop), *(self.read(name, start, stop) for name in names)]
        rows = min(map(len, columns))  # a ring buffer may have lost some meanwhile
        times, *values = (column[len(column) - rows :] for column in columns)
        return times, dict(zip(names, values))

    def _time_at(self, row: int) -> float:
        found = self.read("time", row, row + 1)
        return float(found[0]) if len(found) else -math.inf

    def _row_at(self, time: float, stop: int) -> int:
        """Return the first row at or after a time, or ``stop``."""
        low, high = self.buffer.first, stop
        while low < high:
            middle = (low + high) // 2
            if self._time_at(middle) < time:
                low = middle + 1
            else:
                high = middle
        return low

    def is_continued_by(self, name: str, vectors: tuple[str, ...]) -> bool:
        """Return whether a plot announced on resuming is this one."""
        if vectors != self.vectors:
            return False
        # A transient paused at time zero starts over, under a new name.
        return name == self.name or (self.scale == "time" and not self.read("time", len(self) - 1).any())

    def close(self) -> None:
        """Release the data."""
        self.buffer.close()


@dataclass(frozen=True, slots=True)
class DigitalEvents:
    """Value changes of an XSPICE digital node, e.g. ``0s``, ``1s``, ``Uu``."""

    times: FloatArray
    values: tuple[str, ...]


class SessionListener:
    """Receives session events; override what you need.

    Methods are called from the simulation thread or the controlling thread,
    must return quickly and must not call back into the session.
    """

    def on_log(self, text: str, is_error: bool) -> None:
        """ngspice printed a line."""

    def on_progress(self, percent: float) -> None:
        """The simulation has come this far."""

    def on_plot(self, plot: PlotData) -> None:
        """An analysis is about to deliver data."""

    def on_state(self, state: SimulationState) -> None:
        """The state changed."""


@dataclass
class _Run:
    """Bookkeeping for one run, from start to completion."""

    options: RunOptions
    plots: list[PlotData] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    interrupted: bool = False
    aborted: bool = False
    resuming: bool = False


class _Callbacks:
    """The C callbacks. Exceptions must not escape into ngspice."""

    def __init__(self, listener: SessionListener) -> None:
        self.listener = listener
        self.control_thread = threading.get_ident()
        self.run: _Run | None = None
        self.captured: list[tuple[str, bool]] | None = None
        self.exit_requested = False
        self.failure: Exception | None = None
        self.started = threading.Event()
        self.stopped = threading.Event()
        self.stopped.set()
        self.halting = threading.Event()
        self._pin: int | None = None
        self._buffer: SampleBuffer | None = None
        self._pointers = b""
        self._view: FloatArray = np.empty(0)
        self._indices: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._kept: NDArray[np.intp] = self._indices  # of those, what is recorded
        self._chosen: list[int] | None = None  # the vectors to record; None: all
        self._parts = 1  # numbers for each vector
        self._row: FloatArray = np.empty(0)  # all values, for code blocks when not all are recorded
        self._scale_column = -1
        self._speed: float | None = None
        self._anchor: tuple[float, float] | None = None
        self.code: CodeRunner | None = None
        """The code blocks of the circuit, if they take part in the simulation."""
        self._is_coded = False  # whether they do in the present analysis

    def c_functions(self) -> tuple[Any, ...]:
        """Return the callbacks in the order ``ngSpice_Init`` expects."""
        return (
            bindings.SendChar(self._send_char),
            bindings.SendStat(self._send_stat),
            bindings.ControlledExit(self._controlled_exit),
            bindings.SendData(self._send_data),
            bindings.SendInitData(self._send_init_data),
            bindings.BGThreadRunning(self._thread_flag),
        )

    def sync_functions(self) -> tuple[Any, ...]:
        """Return the callbacks in the order ``ngSpice_Init_Sync`` expects."""
        return bindings.GetVoltage(self._get_voltage), bindings.GetVoltage(), bindings.GetSync(self._get_step)

    def _fail(self, exc: Exception) -> None:
        """Record the first failure; the run is halted by the session."""
        if self.failure is None:
            self.failure = exc
            is_plain = isinstance(exc, (CodeError, StorageError))
            if not is_plain:
                logger.error("error in an ngspice callback", exc_info=exc)
            if self.run is not None:
                text = str(exc) if is_plain else f"internal error: {exc}"
                self.run.errors.append(text)
                if is_plain:
                    self.listener.on_log(f"Error: {text}", True)

    # -- text ---------------------------------------------------------------- #

    def _send_char(self, data: bytes | None, _ident: int, _user: int | None) -> int:
        try:
            stream, _, text = decode(data).rstrip().partition(" ")
            if stream not in ("stdout", "stderr") or not text.strip():
                return 0  # blank lines and the "Reference value" ticker
            is_error = stream == "stderr"
            if self.captured is not None and threading.get_ident() == self.control_thread:
                self.captured.append((text, is_error))
            if self.run is not None and is_error:
                self._interpret(self.run, text)
            self.listener.on_log(text, is_error)
        except Exception as exc:
            self._fail(exc)
        return 0

    @staticmethod
    def _interpret(run: _Run, text: str) -> None:
        lowered = text.lower()
        if "simulation interrupted" in lowered:
            run.interrupted = True
        elif any(mark in lowered for mark in ("simulation(s) aborted", "simulation not started", "not parsed")):
            run.aborted = True
        if is_error_message(text) or lowered.startswith("doanalyses:") and "pause requested" not in lowered:
            run.errors.append(text)

    def _send_stat(self, data: bytes | None, _ident: int, _user: int | None) -> int:
        try:
            if match := re.search(r"([\d.]+)%", decode(data)):
                self.listener.on_progress(float(match.group(1)))
        except Exception as exc:
            self._fail(exc)
        return 0

    def _controlled_exit(self, status: int, _immediate: bool, _on_quit: bool, _ident: int, _user: int | None) -> int:
        self.exit_requested = True
        logger.warning("ngspice asked to be unloaded, status %d", status)
        return 0

    # -- threads --------------------------------------------------------------- #

    def _thread_flag(self, stopped: bool, _ident: int, _user: int | None) -> int:
        # ngspice also reports from the controlling thread, on a reset.
        if threading.get_ident() == self.control_thread:
            return 0
        if not stopped:
            if self._pin is None:
                self._pin = bindings.pin_thread_state()
            self.started.set()
            return 0
        self._buffer = None
        if self._pin is not None:
            token, self._pin = self._pin, None
            bindings.unpin_thread_state(token)
        self.started.set()
        self.stopped.set()
        return 0

    # -- data ------------------------------------------------------------------ #

    def _send_init_data(self, pointer: Any, _ident: int, _user: int | None) -> int:
        try:
            self._buffer = None
            self._pointers = b""
            info, run = pointer[0], self.run
            if run is None or info.count < 1:
                return 0
            vectors = [info.vectors[i][0] for i in range(info.count)]
            every = tuple(_plain(decode(vector.name)) for vector in vectors)
            self._chosen = None if run.options.keep is None else _selected(every, run.options.keep)
            names = every if self._chosen is None else tuple(every[index] for index in self._chosen)
            self._parts = 1 if all(vector.is_real for vector in vectors) else 2
            name = decode(info.type)
            is_continued = run.resuming and bool(run.plots) and run.plots[-1].is_continued_by(name, names)
            if is_continued:
                run.plots[-1].name = name
            else:
                width = len(names) * self._parts
                rows = run.options.ring_rows
                buffer = RingBuffer(width, rows) if rows else SampleStore(width, run.options.ram_limit)
                run.plots.append(PlotData(name, decode(info.name), names, self._parts == 2, buffer))
                self.listener.on_plot(run.plots[-1])
            run.resuming = False
            plot = run.plots[-1]
            self._scale_column = names.index("time") if plot.scale == "time" else -1
            self._speed = run.options.speed if self._scale_column >= 0 else None
            self._anchor = None
            self._is_coded = self.code is not None and self._scale_column >= 0
            if self.code is not None and self._is_coded and not is_continued:
                self.code.begin(every)
            self._row = np.empty(len(every))
            self._buffer = plot.buffer
        except Exception as exc:
            self._fail(exc)
        return 0

    def _send_data(self, pointer: Any, count: int, _ident: int, _user: int | None) -> int:
        # The hot path: called for every accepted time point.
        buffer = self._buffer
        if buffer is None:
            return 0
        try:
            pointers = ctypes.string_at(pointer[0].vectors, count * ctypes.sizeof(ctypes.c_void_p))
            if pointers != self._pointers:
                self._map_values(pointers)
            row = buffer.slot()
            self._view.take(self._kept, out=row)
            if self._is_coded and self.code is not None:
                time_now = float(row[self._scale_column])
                everything = row if self._chosen is None else self._view.take(self._indices, out=self._row)
                self.code.accept(time_now, everything)
                if time_now < self.code.start:
                    return 0
            buffer.commit()
            if self._speed is not None:
                self._keep_pace(float(row[self._scale_column]), self._speed)
        except Exception as exc:
            self._buffer = None
            self._fail(exc)
        return 0

    def _get_voltage(self, result: Any, time_now: float, name: bytes, _ident: int, _user: int | None) -> int:
        try:
            result[0] = self.code.voltage(name, time_now) if self.code is not None and self._is_coded else 0.0
        except Exception as exc:
            self._fail(exc)
        return 0

    def _get_step(
        self, time_now: float, step: Any, _last: float, is_repeated: int, _ident: int, place: int, _user: int | None
    ) -> int:
        try:
            if place == 0 and not is_repeated and self._is_coded and self.code is not None:
                step[0] = self.code.limit(time_now, step[0])
        except Exception as exc:
            self._fail(exc)
        return 0

    def _map_values(self, pointers: bytes) -> None:
        """Prepare to gather all values with a single NumPy call.

        ngspice allocates one ``vecvalues`` per vector and reuses it for the
        whole run. The view spans them all, but only the values are touched.
        """
        addresses = np.frombuffer(pointers, dtype=np.uintp).astype(np.int64) + bindings.VecValues.creal.offset
        base = int(np.min(addresses))
        offsets, remainder = np.divmod(addresses - base, 8)
        if remainder.any():
            raise NgspiceError("ngspice returned misaligned data")
        places = offsets[:, np.newaxis] + np.arange(self._parts)
        indices = places.ravel()
        span = int(np.max(indices)) + 1
        self._view = np.ctypeslib.as_array((ctypes.c_double * span).from_address(base))
        self._indices = indices.astype(np.intp)
        self._kept = self._indices if self._chosen is None else places[self._chosen].ravel().astype(np.intp)
        self._pointers = pointers

    def _keep_pace(self, simulated: float, speed: float) -> None:
        """Wait until real time has caught up with simulated time."""
        now = time.perf_counter()
        if self._anchor is None:
            self._anchor = (now, simulated)
        lead = (simulated - self._anchor[1]) / speed - (now - self._anchor[0])
        if lead < -_MAX_LAG:
            # Too far behind, so do not try to make up for all of it.
            self._anchor = (now - _MAX_LAG, simulated)
        while lead > 0.002 and not self.halting.wait(min(lead, 0.1)):
            lead = (simulated - self._anchor[1]) / speed - (time.perf_counter() - self._anchor[0])


def is_error_message(text: str) -> bool:
    """Return whether a line from ngspice reports an error."""
    return re.match(r"\s*(fatal\s+|MIF-)?error\b", text, re.IGNORECASE) is not None


# ngspice 47 keeps these for all circuits that follow, and no command takes them back.
_LASTING_RE = re.compile(r"\s*(?:\.opt|\+).*\b(?:cshunt|interp)\b", re.IGNORECASE)


def _has_only_current_sources(lines: Iterable[str]) -> bool:
    """Tell if the matrix would be empty. ngspice 47 then damages its memory, and later crashes."""
    elements = [line.strip().lower() for line in lines if line.strip()[:1].isalpha()]
    plain = [line for line in elements if line[0] in "ix" or line[0] == "b" and re.search(r"\si\s*=", line)]
    return bool(elements) and len(plain) == len(elements) and any(line[0] != "x" for line in elements)


def analysis_cards(lines: Iterable[str]) -> list[str]:
    """Return the analyses a deck asks for, such as ``[".op", ".tran"]``."""
    cards = (line.split()[0].lower() for line in lines if line.strip())
    return [card for card in cards if card in ANALYSES]


def realtime_deck(lines: Iterable[str], step: float) -> list[str]:
    """Return the circuit with its analyses replaced by an endless transient.

    ``step`` is also the largest time step, and so sets the resolution.
    """
    if not step > 0:
        raise ValueError("step must be positive")
    source = list(lines)
    result = source[:1]
    dropping = in_control = False
    for line in source[1:]:
        words = line.split()
        card = words[0].lower() if words else ""
        if card == ".end":
            break
        if card == ".control":
            in_control = True
        if not card.startswith("+"):
            dropping = card in ANALYSES or card in _OUTPUT_CARDS
        if not (dropping or in_control):
            result.append(line)
        if card == ".endc":
            in_control = False
    return [*result, f".tran {step!r} {REALTIME_STOP!r} 0 {step!r}", ".end"]


class NgspiceSession:
    """Loads circuits into ngspice and runs, pauses and alters them.

    All methods must be called from the thread that created the session.

    Args:
        library: The ngspice library to use.
        listener: Receives log lines, new plots and state changes.
        compatibility: Value for ngspice's ``ngbehavior``, e.g. ``ltpsa``.
    """

    def __init__(
        self,
        library: NgspiceLibrary | None = None,
        listener: SessionListener | None = None,
        compatibility: str = "",
    ) -> None:
        self._library = library or bindings.load_library()
        self._listener = listener or SessionListener()
        self._compatibility = compatibility
        self._callbacks = _Callbacks(self._listener)
        self._state = SimulationState.IDLE
        self._run: _Run | None = None
        self._leaves_traces = False
        self._has_circuit = False
        self._is_synchronized = False  # until ngspice is loaded again
        self._can_resume = False
        self._has_digital_parts = False
        self._threads = 0  # as told to ngspice
        self._waveforms: dict[tuple[str, str, bool], tuple[float, ...]] = {}  # as altered
        self._modules: set[str] = set()  # of Verilog-A, which ngspice has loaded
        self._initialize()
        # Python must not exit while ngspice may still call back into it.
        self._finalizer = _halt_at_exit(self)

    # -- properties ---------------------------------------------------------- #

    @property
    def state(self) -> SimulationState:
        """The current state. Call :meth:`wait` or :meth:`poll` to update it."""
        return self._state

    @property
    def plots(self) -> tuple[PlotData, ...]:
        """The plots of the current or latest run."""
        return tuple(self._run.plots) if self._run else ()

    @property
    def errors(self) -> tuple[str, ...]:
        """Error messages of the current or latest run."""
        return tuple(self._run.errors) if self._run else ()

    def _set_state(self, state: SimulationState) -> None:
        if state is not self._state:
            self._state = state
            self._listener.on_state(state)

    # -- set-up -------------------------------------------------------------- #

    def _initialize(self) -> None:
        functions = self._callbacks.c_functions()
        # Kept before the call: ngspice stores the pointers even if it fails, and
        # may use the old ones until then.
        self._library.callbacks = (*self._library.callbacks, *functions)
        if self._library.call("ngSpice_Init", *functions, None) != 0:
            raise NgspiceError("ngspice could not be initialized")
        self._library.callbacks = functions
        self._library.owner = self._callbacks
        self._callbacks.exit_requested = False
        self._modules.clear()
        self._threads = 0
        if self._compatibility:
            self.command(f"set ngbehavior={self._compatibility}")
        for codemodel in self._library.codemodels:
            if (path := ngspice_path(codemodel)) is None:
                message = f"Warning: XSPICE models are unavailable: ngspice cannot open the path {codemodel}"
                self._listener.on_log(message, True)
                break
            self.command(f"codemodel {path}")

    def command(self, text: str) -> list[str]:
        """Run a command and return its output.

        Raises:
            NgspiceError: if ngspice reports an error or is busy.
        """
        if not self._callbacks.stopped.is_set():
            raise NgspiceError(f"cannot run {text!r} while a simulation is running")
        output = self._capture("ngSpice_Command", text.encode())
        errors = [line for line, is_error in output if is_error and _is_command_error(line)]
        if errors:
            raise NgspiceError("\n".join(errors))
        return [line for line, _ in output]

    def _capture(self, function: str, *arguments: Any) -> list[tuple[str, bool]]:
        output: list[tuple[str, bool]] = []
        self._callbacks.captured = output
        try:
            status = self._library.call(function, *arguments)
        finally:
            self._callbacks.captured = None
        if status != 0:
            text = "\n".join(line for line, is_error in output if is_error)
            raise NgspiceError(text or f"{function} failed with status {status}")
        return output

    def load(self, lines: Sequence[str]) -> None:
        """Replace the circuit; ``lines`` is a deck as in ``Netlist.lines``.

        Raises:
            NotApprovedError: if it contains code or commands that have not
                been approved; see :mod:`core.code.security`.
            NgspiceError: with ngspice's messages, if the circuit is invalid.
        """
        self.stop()
        self._recover()
        self._discard_circuit()
        deck = [part for line in lines for part in line.splitlines()]
        if len(deck) < 2 or deck[-1].strip().lower() != ".end":
            raise NgspiceError("a netlist must have a title and end with .end")
        if _has_only_current_sources(deck[1:]):
            raise NgspiceError("the circuit has only current sources, so no voltage is defined; add a resistor")
        deck = harmless(deck)
        require_approval(deck)
        deck, threads = tuning.tune(self._load_code(deck))
        if threads != self._threads:
            self.command(f"set num_threads={threads}")
            self._threads = threads
        # ngspice may give up on a bad circuit without saying so, and then refuse all later ones.
        self._leaves_traces = True
        array = (ctypes.c_char_p * (len(deck) + 1))(*(line.encode() for line in deck), None)
        output = self._capture("ngSpice_Circ", array)
        self._has_circuit = True
        self._can_resume = len(analysis_cards(deck[1:])) == 1
        # Asking for digital nodes when there are none is an error in ngspice.
        self._has_digital_parts = any(line.lstrip()[:1].lower() == "a" for line in deck[1:])
        # ngspice reports success even when lines were rejected.
        start = next((i for i, (line, is_err) in enumerate(output) if is_err and is_error_message(line)), None)
        if start is not None:
            self._discard_circuit()
            raise NgspiceError("\n".join(line for line, is_error in output[start:] if is_error))
        self._leaves_traces = self._is_synchronized or any(map(_LASTING_RE.match, deck[1:]))
        self._set_state(SimulationState.READY)

    def _load_code(self, deck: list[str]) -> list[str]:
        """Prepare the code blocks of a deck; returns the deck for ngspice."""
        callbacks = self._callbacks
        if callbacks.code is not None:
            callbacks.code.close()
            callbacks.code = None
        if not any(line.startswith(BLOCK_MARK) for line in deck):
            return deck
        code = CodeRunner(deck, lambda text: self._listener.on_log(text, False))
        for module, path in code.modules.items():
            if module not in self._modules:
                if (name := ngspice_path(path)) is None:
                    raise NgspiceError(f"ngspice cannot open the path {path}")
                self.command(f"osdi {name}")
                self._modules.add(module)
        if code.is_needed:
            # Only now, as ngspice handles the time step differently from here on.
            functions, ident = callbacks.sync_functions(), ctypes.c_int(0)
            self._library.callbacks = (*self._library.callbacks[:6], *functions, ident)
            self._library.call("ngSpice_Init_Sync", *functions, ctypes.byref(ident), None)
            callbacks.code = code
            self._is_synchronized = True
        return code.deck

    @property
    def _is_owner(self) -> bool:
        """Whether ngspice reports to this session. It has one circuit, and reports to the latest session only."""
        return self._library.owner is self._callbacks

    def _recover(self) -> None:
        """Start ngspice afresh if it has given up, if the last circuit left something behind, or if another session had it."""
        owner = self._library.owner
        if not self._is_owner and isinstance(owner, _Callbacks) and not owner.stopped.is_set():
            raise NgspiceError("ngspice is busy with another simulation")
        if self._callbacks.exit_requested or self._leaves_traces or not self._is_owner:
            self._leaves_traces = self._is_synchronized = False
            self._release_plots()
            self._has_circuit = False
            self._library.reload()
            self._initialize()

    def _discard_circuit(self) -> None:
        self._release_plots()
        if self._has_circuit:
            self._has_circuit = False
            self.command("destroy all")
            self.command("remcirc")
        self._set_state(SimulationState.IDLE)

    def _release_plots(self) -> None:
        run, self._run, self._callbacks.run = self._run, None, None
        for plot in run.plots if run else ():
            if not plot.is_kept:
                plot.close()

    # -- running --------------------------------------------------------------- #

    def run(self, options: RunOptions = RunOptions()) -> None:
        """Start all analyses of the circuit in the background.

        The data of the previous run is released.
        """
        if not self._has_circuit or not self._is_owner:
            raise NgspiceError("no circuit is loaded")
        self.stop()
        self._release_plots()
        try:
            self._prepare_run(options)
        except NgspiceError:
            self._set_state(SimulationState.FAILED)
            raise
        self._waveforms.clear()
        self._run = self._callbacks.run = _Run(options)
        self._start("bg_run")

    def _prepare_run(self, options: RunOptions) -> None:
        self.command("destroy all")
        # Our buffers keep the data. Otherwise ngspice would hold a second copy
        # in RAM, and refuse long runs because of the memory they would need.
        # "save none" cannot be undone, not even by ngSpice_Reset.
        self.command("save none")
        self.command("set no_mem_check")
        for vector in options.save:
            self.command(f"save {vector}")

    def _start(self, command: str) -> None:
        callbacks = self._callbacks
        assert self._run is not None
        self._run.interrupted = self._run.aborted = False
        callbacks.failure = None
        callbacks.halting.clear()
        callbacks.started.clear()
        callbacks.stopped.clear()
        try:
            self._capture("ngSpice_Command", command.encode())
            if not callbacks.started.wait(10):
                raise NgspiceError("ngspice did not start the simulation")
        except NgspiceError:
            callbacks.stopped.set()
            self._set_state(SimulationState.FAILED)
            raise
        self._set_state(SimulationState.RUNNING)

    def poll(self) -> SimulationState:
        """Update and return the state without blocking for long."""
        if self._state is SimulationState.RUNNING:
            if self._callbacks.failure is not None and not self._callbacks.stopped.is_set():
                self._halt()
            if self._callbacks.stopped.is_set():
                self._conclude()
        return self._state

    def _conclude(self) -> None:
        run = self._run
        assert run is not None
        if run.aborted or self._callbacks.failure is not None or self._callbacks.exit_requested:
            self._set_state(SimulationState.FAILED)
        elif run.interrupted:
            self._set_state(SimulationState.PAUSED)
        else:
            self._collect_events(run)
            self._trim(run)
            self._set_state(SimulationState.FINISHED)

    @staticmethod
    def _trim(run: _Run) -> None:
        for plot in run.plots:
            if isinstance(plot.buffer, SampleStore):
                plot.buffer.trim()

    def _collect_events(self, run: _Run) -> None:
        """Attach the events of digital nodes to the transient they belong to."""
        plot = next((plot for plot in reversed(run.plots) if plot.scale == "time"), None)
        if plot is not None and self._has_digital_parts:
            plot.digital = {node.casefold(): self.digital_events(node) for node in self.digital_nodes()}

    def wait(self, timeout: float | None = None) -> SimulationState:
        """Wait until the simulation is no longer running, or for ``timeout``."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is SimulationState.RUNNING:
            remaining = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if remaining <= 0:
                break
            self._callbacks.stopped.wait(remaining)
        return self._state

    def halt(self) -> SimulationState:
        """Pause at the next time point.

        Returns:
            ``PAUSED``, or how the simulation ended if it was just completing.
        """
        if self._state is SimulationState.RUNNING:
            self._halt()
            self._conclude()
        return self._state

    def _halt(self, timeout: float = 30.0) -> None:
        self._callbacks.halting.set()  # ends any wait in _keep_pace
        deadline = time.monotonic() + timeout
        # ngspice gives up after a while if a time point takes very long.
        while not self._callbacks.stopped.is_set():
            self._capture("ngSpice_Command", b"bg_halt")
            if not self._callbacks.stopped.wait(0.5) and time.monotonic() > deadline:
                raise NgspiceError("ngspice does not respond")

    def resume(self) -> None:
        """Continue a paused simulation where it stopped."""
        # On a finished run, ngspice would silently start all over.
        if self._state is not SimulationState.PAUSED or self._run is None:
            raise NgspiceError("there is no paused simulation")
        self._require_single_analysis()
        self._run.resuming = True
        self._start("bg_resume")

    def _require_single_analysis(self) -> None:
        # See the notes in core.engine.bindings on what ngspice does otherwise.
        if not self._can_resume:
            raise NgspiceError("a circuit with several analyses cannot be resumed or altered while running")

    def alter(self, changes: Iterable[Alteration]) -> list[str]:
        """Change values, pausing and resuming a running simulation.

        All changes take effect at the same simulated time.

        Returns:
            Messages for changes that ngspice rejected; the rest are applied.

        Raises:
            NgspiceError: if running a circuit with more than one analysis.
        """
        if not self._has_circuit:
            raise NgspiceError("no circuit is loaded")
        was_running = self.poll() is SimulationState.RUNNING
        if was_running:
            self._require_single_analysis()
        self.halt()
        errors: list[str] = []
        for change in changes:
            try:
                self.command(self._without_jump(change).command())
            except NgspiceError as exc:
                errors.append(str(exc))
        if was_running and self._state is SimulationState.PAUSED:
            self.resume()
        return errors

    def _without_jump(self, change: Alteration) -> Alteration:
        """Adjust a changed waveform so that it continues where it is."""
        if not change.origin or not isinstance(change.value, tuple):
            return change
        plot = next((plot for plot in reversed(self.plots) if plot.scale == "time" and len(plot)), None)
        if plot is None:
            return change
        time_now = float(plot.read("time", len(plot) - 1)[-1])
        present = self._waveforms.get(change.key, change.origin)
        value = continued(change.parameter, change.origin, present, change.value, time_now)
        self._waveforms[change.key] = value
        return replace(change, value=value)

    def stop(self) -> None:
        """End the simulation, keeping the data recorded so far."""
        self.halt()
        if self._state is SimulationState.PAUSED:
            if self._run is not None:
                self._collect_events(self._run)
                self._trim(self._run)
            self._set_state(SimulationState.FINISHED)

    def close(self) -> None:
        """Stop, and release the circuit and all data."""
        self._finalizer()
        self.stop()
        if self._is_owner:
            self._recover()  # for the next session
        else:
            self._has_circuit = False  # ngspice has that of another session
        self._discard_circuit()
        if self._callbacks.code is not None:
            self._callbacks.code.close()
            self._callbacks.code = None

    # -- values held by ngspice ------------------------------------------------- #

    def vector(self, name: str) -> NDArray[Any]:
        """Return a copy of a vector held by ngspice itself.

        Simulation vectors contain the latest point only: use :attr:`plots`.
        """
        self._require_stopped()
        pointer = self._library.call("ngGet_Vec_Info", name.encode())
        if not pointer or pointer[0].length < 1:
            raise NgspiceError(f"ngspice has no vector {name!r}")
        info = pointer[0]
        if info.real_data:
            return np.ctypeslib.as_array(info.real_data, (info.length,)).copy()
        parts = np.ctypeslib.as_array(ctypes.cast(info.complex_data, ctypes.POINTER(ctypes.c_double)), (info.length, 2))
        return np.asarray(parts[:, 0] + 1j * parts[:, 1])

    def vector_names(self) -> list[str]:
        """Return the names of the vectors in ngspice's current plot."""
        self._require_stopped()
        return decode_list(self._library.call("ngSpice_AllVecs", self._library.call("ngSpice_CurPlot")))

    def digital_nodes(self) -> list[str]:
        """Return the names of the XSPICE event nodes."""
        self._require_stopped()
        return decode_list(self._library.call("ngSpice_AllEvtNodes")) if self._library.has_xspice else []

    def digital_events(self, node: str) -> DigitalEvents:
        """Return the value changes of an XSPICE event node."""
        self._require_stopped()
        pointer = self._library.call("ngGet_Evt_NodeInfo", node.encode())
        if not pointer:
            raise NgspiceError(f"ngspice has no digital node {node!r}")
        points = [pointer[0].points[i][0] for i in range(pointer[0].count)]
        return DigitalEvents(np.array([p.time for p in points], dtype=float), tuple(decode(p.value) for p in points))

    def _require_stopped(self) -> None:
        if not self._callbacks.stopped.is_set():
            raise NgspiceError("not available while a simulation is running")


def _is_command_error(line: str) -> bool:
    return is_error_message(line) or "no such command" in line or "too many args" in line or "cannot execute" in line


def _halt_at_exit(session: NgspiceSession) -> Any:
    """Halt the simulation if Python exits first; returns a cancel function."""
    reference = weakref.ref(session)

    def halt() -> None:
        if (alive := reference()) is not None:
            try:
                alive.halt()
            except NgspiceError:
                logger.exception("could not halt ngspice at exit")

    atexit.register(halt)
    return lambda: atexit.unregister(halt)
