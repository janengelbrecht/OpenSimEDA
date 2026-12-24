"""Runs code blocks in step with a transient simulation.

ngspice hands over every time point that it accepts. The blocks then calculate
their outputs, which hold until the next one, so there is a delay of one time
step from input to output. Changes of logic outputs, and of blocks with a fixed
sample time, are edges of a given duration, and the time step is limited so
that edges and events are met exactly.
"""

from __future__ import annotations

import _ctypes
import atexit
import ctypes
import itertools
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Mapping, Sequence
from ctypes import POINTER, c_char, c_double, c_int
from pathlib import Path
from types import CodeType
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from core.code import blocks
from core.code.blocks import NODE_RE, BlockSpec, CodeError, Interface, interface
from core.code.compilers import compile_c, compile_verilog_a, home
from core.code.security import digest, is_approved, require_approval
from core.code.verilog import Design, Running, VerilogError
from core.models import parse_spice_value

logger = logging.getLogger(__name__)

Log = Callable[[str], None]
FloatArray = NDArray[np.float64]

_TRIAL_TIME = 15.0
_MOST_MESSAGES = 200
_NEVER = math.inf
_PROJECT = Path(__file__).resolve().parents[2]


class _Program(Protocol):
    """A block that has been started."""

    next_time: float

    def step(self, time: float, inputs: Sequence[float], parameters: Sequence[float] | None) -> Sequence[float]:
        """Calculate the outputs. ``parameters`` is None if they are as before."""

    def close(self) -> None:
        """Release what it uses."""


# --------------------------------------------------------------------------- #
# Languages
# --------------------------------------------------------------------------- #


class _PythonProgram:
    next_time = _NEVER

    def __init__(self, spec: BlockSpec, found: Interface, code: CodeType, log: Log) -> None:
        self._file, self._names, self._count = code.co_filename, spec.parameters, len(found.outputs)
        self._space: dict[str, Any] = {"__name__": spec.reference, "math": math, "np": np}
        self._space["print"] = lambda *items, **_: log(f"{spec.reference}: {' '.join(map(str, items))}")
        self._run(exec, code, self._space)
        self._space |= {name: float(text) for name, text in found.parameters.items()}
        self._step = self._space["step"]

    def _run(self, function: Callable[..., Any], *arguments: Any) -> Any:
        try:
            return function(*arguments)
        except Exception as exc:
            lines = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == self._file]
            raise CodeError(f"{type(exc).__name__}: {exc}", lines[-1] or 0 if lines else 0) from exc

    def step(self, time: float, inputs: Sequence[float], parameters: Sequence[float] | None) -> Sequence[float]:
        if parameters is not None:
            self._space |= dict(zip(self._names, parameters))
        found = self._run(self._step, time, *inputs)
        try:
            values = [float(item) for item in found] if isinstance(found, (tuple, list)) else [float(found)]
        except (TypeError, ValueError) as exc:
            raise CodeError(f"step must return numbers, not {found!r}") from exc
        if len(values) != self._count:
            raise CodeError(f"step returned {len(values)} values, but there are {self._count} outputs")
        return values

    def close(self) -> None:
        self._space.clear()


_copies: Path | None = None
_copy_numbers = itertools.count()


def _own_copy(path: Path) -> Path:
    """Copy a library, so that each block has variables of its own."""
    global _copies
    if _copies is None:
        _copies = Path(tempfile.mkdtemp(prefix="opensimeda_"))
        atexit.register(shutil.rmtree, _copies, True)
    return Path(shutil.copyfile(path, _copies / f"block{next(_copy_numbers)}{path.suffix}"))


class _CProgram:
    def __init__(self, spec: BlockSpec, found: Interface, path: Path, log: Log) -> None:
        self.next_time = _NEVER
        self._reference, self._log = spec.reference, log
        self._copy = _own_copy(path)
        self._library = ctypes.CDLL(str(self._copy))
        self._step = self._library.opensim_step
        self._step.argtypes, self._step.restype = [c_double, POINTER(c_double), POINTER(c_double)], c_int
        self._in = (c_double * max(1, len(found.inputs)))()
        self._out = (c_double * max(1, len(found.outputs)))()
        self._text = (c_char * 4096).in_dll(self._library, "opensim_text")
        self._limit = c_double.in_dll(self._library, "opensim_limit")
        self._places = []
        for name in spec.parameters:
            place = getattr(self._library, f"opensim_param_{name}")
            place.restype = POINTER(c_double)
            self._places.append(place())

    def step(self, time: float, inputs: Sequence[float], parameters: Sequence[float] | None) -> Sequence[float]:
        if parameters is not None:
            for place, value in zip(self._places, parameters):
                place[0] = value
        self._in[: len(inputs)] = list(inputs)
        try:
            has_text = self._step(time, self._in, self._out)
        except OSError as exc:  # Windows reports a bad memory access this way
            raise CodeError(f"the code has crashed: {exc}") from exc
        if has_text:
            self._log(f"{self._reference}: {self._text.value.decode('utf-8', 'replace').strip()}")
            self._text.value = b""
        limit = self._limit.value
        self.next_time = time + limit if limit > 0 else _NEVER
        return self._out[:]

    def close(self) -> None:
        self._places.clear()
        handle = self._library._handle
        if sys.platform == "win32":
            _ctypes.FreeLibrary(handle)
        else:
            _ctypes.dlclose(handle)
        self._copy.unlink(missing_ok=True)


class _VerilogProgram:
    def __init__(self, spec: BlockSpec, source: str, log: Log) -> None:
        self.next_time = _NEVER
        self._spec, self._source, self._log = spec, source, log
        self._running: Running | None = None
        self._ports: tuple[tuple[int, int, bool], ...] = ()  # index, width and whether it is a real number
        self._outputs: tuple[tuple[int, int, bool], ...] = ()

    def _start(self, parameters: Sequence[float]) -> Running:
        design = Design(self._source, parameters=dict(zip(self._spec.parameters, parameters)))
        shapes = [(index, port.width, port.is_real, port.is_input) for index, port in enumerate(design.ports)]
        self._ports = tuple(item[:3] for item in shapes if item[3])
        self._outputs = tuple(item[:3] for item in shapes if not item[3])
        return design.start(lambda text: self._log(f"{self._spec.reference}: {text}"))

    def step(self, time: float, inputs: Sequence[float], parameters: Sequence[float] | None) -> Sequence[float]:
        try:
            if self._running is None:  # parameters give the number of bits and the like, so they count only once
                self._running = self._start(parameters or ())
            running = self._running
            values: dict[int, float] = {}
            place = 0
            for index, width, is_real in self._ports:
                if is_real:
                    values[index] = inputs[place]
                else:
                    number = 0
                    for value in inputs[place : place + width]:
                        number = number << 1 | (value != 0)
                    values[index] = number
                place += width
            running.advance(time, values)
        except VerilogError as exc:
            raise CodeError(str(exc), exc.line) from exc
        except (ArithmeticError, RuntimeError, ValueError) as exc:
            raise CodeError(str(exc)) from exc
        found: list[float] = []
        for index, width, is_real in self._outputs:
            value = running.get(index)
            found += [value] if is_real else [int(value) >> bit & 1 for bit in reversed(range(width))]
        self.next_time = running.next_time
        return found

    def close(self) -> None:
        self._running = None


class PreparedBlock:
    """A block that is ready to be started, as often as needed.

    Raises:
        CodeError: if the source has a mistake, or the code hangs.
    """

    def __init__(self, spec: BlockSpec, log: Log, is_trial: bool = False) -> None:
        self.spec = spec
        self.interface = interface(spec.language, spec.source)
        self._log = log
        self._code: CodeType | None = None
        self._path: Path | None = None
        if spec.language == "python":
            try:
                self._code = compile(spec.source, f"<{spec.reference}>", "exec")
            except (SyntaxError, ValueError) as exc:
                raise CodeError(getattr(exc, "msg", None) or str(exc), getattr(exc, "lineno", 0) or 0) from exc
        elif spec.language in ("c", "cpp"):
            self._path = compile_c(spec.source, spec.language, log)
        if not is_trial and spec.language in ("c", "cpp", "python"):
            _try_out(spec)

    def start(self) -> _Program:
        """Return a new copy with all variables as at the beginning."""
        if self._code is not None:
            return _PythonProgram(self.spec, self.interface, self._code, self._log)
        if self._path is not None:
            return _CProgram(self.spec, self.interface, self._path, self._log)
        return _VerilogProgram(self.spec, self.spec.source, self._log)


# --------------------------------------------------------------------------- #
# Trial
# --------------------------------------------------------------------------- #


def _try_out(spec: BlockSpec) -> None:
    """Run new code in another process first, where a crash or an endless loop does no harm."""
    mark = digest(spec.language, spec.source)
    passed = home() / "code" / f"{mark[:24]}.ok"
    if passed.is_file():
        return
    command = [sys.executable, "-m", "core.code.runtime"]
    try:
        done = subprocess.run(
            command, input=spec.text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=_TRIAL_TIME,
            cwd=_PROJECT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired as exc:
        raise CodeError(f"{spec.reference}: the code does not finish; is there an endless loop?") from exc
    except OSError as exc:
        logger.warning("code could not be tried out: %s", exc)
        return
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise CodeError(f"{spec.reference}: the code crashes when it runs{f': {said[-1]}' if said else ''}")
    try:
        passed.parent.mkdir(parents=True, exist_ok=True)
        passed.touch()
    except OSError:
        logger.warning("the result of a trial could not be saved")


def _trial(text: str) -> None:
    """Run a block for some time with all kinds of inputs. Mistakes that are reported properly are no concern here."""
    spec = BlockSpec.parse(text)
    block = PreparedBlock(spec, lambda _text: None, is_trial=True)
    defaults = [parse_spice_value(block.interface.parameters[name]) for name in spec.parameters if name in block.interface.parameters]
    levels = (0.0, 1.0, 0.0, -1.0, 2.5, 5.0, -12.0, 1e3)
    try:
        program = block.start()
        for number in range(400):
            inputs = [
                float((number + place) % 2) if port.is_digital else levels[(number // 3 + place) % len(levels)]
                for place, port in enumerate(block.interface.inputs)
            ]
            program.step(number * max(spec.sample, 1e-6), inputs, defaults if number == 0 and len(defaults) == len(spec.parameters) else None)
    except CodeError as exc:
        if "has crashed" in str(exc):
            raise SystemExit(str(exc)) from exc


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #


class _Active:
    """A block in a running simulation."""

    def __init__(self, block: PreparedBlock, inputs: Sequence[int], parameters: Sequence[int]) -> None:
        self.block, self.spec = block, block.spec
        self._inputs, self._parameters = list(inputs), list(parameters)
        self._program = block.start()
        ports = block.interface
        self._levels = [port.is_digital for port in ports.inputs]
        self._scale = [self.spec.vdd if port.is_digital else 1.0 for port in ports.outputs]
        # Logic changes in edges; the rest follows from step to step.
        self._has_edge = [port.is_digital or self.spec.sample > 0 for port in ports.outputs]
        self._bits = [0.0] * len(ports.inputs)
        self._known: list[float] | None = None
        self._old = [0.0] * len(ports.outputs)
        self._new = list(self._old)
        self._changed = -_NEVER
        self._calls = 0
        self.next_time = 0.0

    def accept(self, time: float, row: FloatArray) -> None:
        """Calculate the outputs for what follows this time point."""
        spec = self.spec
        if spec.sample > 0:
            if time < self.next_time * (1 - 1e-12):
                return
            self._calls = max(self._calls + 1, math.floor(time / spec.sample * (1 + 1e-12)) + 1)
            self.next_time = self._calls * spec.sample
        values = []
        for index, column in enumerate(self._inputs):
            value = float(row[column])
            if self._levels[index]:
                # A little hysteresis, so that a slow edge counts once.
                limit = 0.45 if self._bits[index] else 0.55
                self._bits[index] = value = 1.0 if value > limit * spec.vdd else 0.0
            values.append(value)
        parameters: list[float] | None = [float(row[column]) for column in self._parameters]
        if parameters == self._known:
            parameters = None
        else:
            self._known = parameters
        try:
            found = self._program.step(time, values, parameters)
        except CodeError as exc:
            place = f", line {exc.line}" if exc.line else ""
            raise CodeError(f"{spec.reference}{place}: {exc}", exc.line) from exc
        if spec.sample <= 0:
            self.next_time = self._program.next_time
        result = [value * scale for value, scale in zip(found, self._scale)]
        if not all(map(math.isfinite, result)):
            raise CodeError(f"{spec.reference}: an output is not a finite number at {time:g} s")
        if any(edge and new != old for edge, new, old in zip(self._has_edge, result, self._new)):
            self._old = [self.output(index, time) for index in range(len(result))]
            self._changed = time
        self._new = result

    def output(self, index: int, time: float) -> float:
        """Return the voltage of an output."""
        new = self._new[index]
        if not self._has_edge[index]:
            return new
        part = (time - self._changed) / self.spec.edge
        if part >= 1:
            return new
        old = self._old[index]
        return old + (new - old) * max(part, 0.0)

    def limit(self, time: float) -> float:
        """Return the next time that must be met."""
        end = self._changed + self.spec.edge
        return min(end, self.next_time) if time < end * (1 - 1e-13) else self.next_time

    def close(self) -> None:
        self._program.close()


class CodeRunner:
    """The blocks of a deck.

    ``deck`` is what ngspice should get: an analysis that starts to record late
    begins at once, as the blocks need to follow it, and :attr:`start` tells
    from when on the results count.

    Args:
        log: Takes messages for the user.

    Raises:
        CodeError: if code has a mistake.
        NotApprovedError: if the user has not allowed it.
    """

    def __init__(self, deck: Sequence[str], log: Log) -> None:
        self._shown = 0
        self._log = log
        found = blocks.specs(deck)
        require_approval(deck)
        self.modules: dict[str, Path] = {}
        self._prepared: dict[str, PreparedBlock] = {}
        for key, spec in found.items():
            try:
                if spec.language == "veriloga":
                    self.modules[spec.module] = compile_verilog_a(spec.source, spec.module)
                else:
                    self._prepared[key] = PreparedBlock(spec, self._say)
            except CodeError as exc:
                place = f", line {exc.line}" if exc.line else ""
                text = str(exc)
                raise CodeError(text if text.startswith(f"{spec.reference}:") else f"{spec.reference}{place}: {text}", exc.line) from exc
        self.deck = list(deck)
        self.start = 0.0
        self.stop = _NEVER
        if self._prepared:
            self._adapt()
        self._active: list[_Active] = []
        self._sources: dict[bytes, tuple[_Active, int]] = {}
        self._columns: tuple[str, ...] = ()
        self._time = -1.0

    @property
    def is_needed(self) -> bool:
        """Whether there are blocks that take part in every time step."""
        return bool(self._prepared)

    def _say(self, text: str) -> None:
        self._shown += 1
        if self._shown <= _MOST_MESSAGES:
            self._log(text)
            if self._shown == _MOST_MESSAGES:
                self._log("Further messages from the code are left out.")

    def _adapt(self) -> None:
        """Find out when the transient ends, and let it start at once."""
        kinds = []
        for number, line in enumerate(self.deck):
            words = line.split()
            if not words or words[0].lower() not in (".tran", ".ac", ".dc", ".op", ".noise"):
                continue
            kinds.append(words[0].lower())
            if words[0].lower() != ".tran" or len(words) < 3:
                continue
            try:
                self.stop = parse_spice_value(words[2])
                if len(words) > 3 and re.match(r"[\d.]", words[3]):
                    self.start = parse_spice_value(words[3])
                    if self.start > 0:
                        # The largest step otherwise depends on the start.
                        if len(words) < 5 or not re.match(r"[\d.]", words[4]):
                            words.insert(4, f"{min(parse_spice_value(words[1]), (self.stop - self.start) / 50)!r}")
                        words[3] = "0"
                        self.deck[number] = " ".join(words)
            except ValueError as exc:
                raise CodeError("with code blocks, the times of .tran must be plain numbers") from exc
        if kinds and ".tran" not in kinds:
            self._log("Code blocks only run in a transient analysis. In this one, their outputs are 0 V.")

    # -- called by ngspice, through the session ---------------------------------- #

    def begin(self, names: Sequence[str]) -> None:
        """Start all blocks, for a transient with these vectors."""
        self.close()
        self._columns = tuple(name.casefold() for name in names)
        self._time = -1.0
        places: dict[tuple[str, str, str], dict[str, dict[int, int]]] = {}
        for column, name in enumerate(self._columns):
            if (match := NODE_RE.fullmatch(name)) is not None and match[2] in self._prepared:
                kinds = places.setdefault((match[1] or "", match[2], match[3]), {"i": {}, "o": {}, "k": {}})
                kinds[match[4]][int(match[5])] = column
        for (path, key, part), kinds in places.items():
            active = _Active(self._prepared[key], *([kinds[kind][index] for index in sorted(kinds[kind])] for kind in "ik"))
            self._active.append(active)
            inside = f"v.{path}." if path else ""
            for index in kinds["o"]:
                self._sources[f"{inside}v_cb_{key}_{part}_o{index}".encode()] = active, index

    def accept(self, time: float, row: FloatArray) -> None:
        """Let all blocks calculate. ``row`` has the values of all vectors."""
        if time < self._time:  # ngspice started over
            self.begin(self._columns)
        elif time == self._time:
            return
        self._time = time
        for active in self._active:
            active.accept(time, row)

    def voltage(self, name: bytes, time: float) -> float:
        """Return the voltage of a source."""
        found = self._sources.get(name)
        return found[0].output(found[1], time) if found is not None else 0.0

    def limit(self, time: float, delta: float) -> float:
        """Return a time step that misses nothing."""
        end = time + delta
        for active in self._active:
            if time < (event := active.limit(time)) < end:
                end = event
        if end >= self.stop * (1 - 1e-9):
            # ngspice 47 stops just short of the end when it is synchronized, and
            # then creeps with steps of nothing. This is as good as the end to it.
            end = self.stop * (1 - 4e-15)
        return end - time if end != time + delta else delta

    def close(self) -> None:
        """Stop all blocks."""
        active, self._active, self._sources = self._active, [], {}
        for item in active:
            item.close()


def check(language: str, source: str, reference: str = "code", parameters: Mapping[str, str] | None = None) -> Interface:
    """Compile a source to find its mistakes. Only code that is approved also runs, on trial.

    Raises:
        CodeError: if there are any; a CompileError has all of them.
    """
    spec = BlockSpec(reference, language, source, parameters=tuple(parameters or ()))
    if language == "veriloga":
        found = interface(language, source)
        compile_verilog_a(source, spec.module)
        return found
    return PreparedBlock(spec, lambda _text: None, is_trial=not is_approved(digest(language, source))).interface


if __name__ == "__main__":
    data = sys.stdin.buffer.read().decode()
    json.loads(data)
    _trial(data)
