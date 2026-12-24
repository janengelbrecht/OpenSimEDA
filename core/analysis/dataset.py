"""Simulation results as named signals, and their reduction for display."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.expression import NONE, Dimension, Expression
from core.engine.buffers import FileStore, SampleStore
from core.engine.session import DigitalEvents, PlotData
from core.sealed import is_concealed

Array = NDArray[Any]
Terms = tuple[tuple[str, int], ...]

_SIGNAL_RE = re.compile(r"(v|i[cbedgs]?|dig)\(([^()]*)\)", re.IGNORECASE)
_BLOCK = 64
_CHUNK = _BLOCK << 14
_MOST_BLOCKS = 1 << 21  # in the summary of a file; larger files have larger blocks
_SAMPLES = 400


@dataclass(frozen=True)
class SignalNames:
    """Translates names on the drawing to names in ngspice.

    Attributes:
        nets: Net names as drawn, by their lower-case form.
        currents: Currents into component pins, by lower-case
            ``reference`` (two-pin parts) or ``reference:pin``.
        labels: The same names as they should be displayed.
        plain: Lower-case vectors that are neither voltages nor currents.
    """

    nets: Mapping[str, str] = field(default_factory=dict)
    currents: Mapping[str, Terms] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    plain: frozenset[str] = frozenset()


class Dataset:
    """The result of one run of one analysis.

    Args:
        plot: The data. It is kept until :meth:`close`.
        analysis: The directive, such as ``.tran 1u 1m``.
        step: Values of what was varied, by name.
        names: Names of nets and components.
        replacements: Other vectors to use for device currents, with signs.
        nominal: Whether nothing is varied from the drawn circuit.
    """

    unread = 0.0
    """How much of the data still has to be read for an exact drawing, from 0 to 1; see :func:`curve`."""

    source = ""
    """Name of the file that the result comes from, if it was not simulated just now."""

    def __init__(
        self,
        plot: PlotData,
        analysis: str,
        step: Mapping[str, float] | None = None,
        names: SignalNames | None = None,
        replacements: Mapping[str, tuple[str, int]] | None = None,
        nominal: bool = True,
    ) -> None:
        self.plot = plot
        self.analysis = analysis
        self.step = dict(step or {})
        self.nominal = nominal
        self._names = names or SignalNames()
        self._replacements = dict(replacements or {})
        self._columns: dict[str, Array] | None = None
        self._length = 0
        self._envelopes: dict[str, Envelope] = {}

    @property
    def can_be_summarized(self) -> bool:
        """Whether rows never change or disappear once they are written."""
        return not self.is_complex and self._columns is None and isinstance(self.plot.buffer, (SampleStore, FileStore))

    def envelope(self, expression: Expression) -> Envelope:
        """Return the summary of an expression, which is kept for the next time."""
        if (found := self._envelopes.get(expression.text)) is None:
            block = _BLOCK
            while len(self) // block > _MOST_BLOCKS:
                block *= 2
            found = self._envelopes[expression.text] = Envelope(expression, block)
        return found

    # -- shape -------------------------------------------------------------------- #

    def __len__(self) -> int:
        return self._length if self._columns is not None else len(self.plot)

    @property
    def first(self) -> int:
        """The oldest row that is still available."""
        return 0 if self._columns is not None else self.plot.buffer.first

    @property
    def kind(self) -> str:
        """The analysis without its arguments, e.g. ``.ac``."""
        return self.analysis.split(maxsplit=1)[0].lower() if self.analysis else ""

    @property
    def is_complex(self) -> bool:
        return self.plot.is_complex

    @property
    def x_name(self) -> str:
        """Name of the horizontal axis; ``point`` if there is none."""
        return self.plot.scale or "point"

    @property
    def x_unit(self) -> str:
        """Unit of the horizontal axis."""
        return {"time": "s", "frequency": "Hz", "v-sweep": "V", "i-sweep": "A", "temp-sweep": "\u00b0C",
                "r-sweep": "\u03a9"}.get(self.x_name, "")  # fmt: skip

    @property
    def x_dimension(self) -> Dimension:
        return {"s": (0, 0, 1), "Hz": (0, 0, -1), "V": (1, 0, 0), "A": (0, 1, 0), "\u03a9": (1, -1, 0)}.get(
            self.x_unit, NONE
        )

    @property
    def label(self) -> str:
        """The step values, for a legend."""
        return ", ".join(f"{name}={value:.4g}" for name, value in self.step.items())

    # -- data ----------------------------------------------------------------------- #

    def frozen(self, rows: int) -> Dataset:
        """Return a consistent copy of the latest rows of a running simulation."""
        copy = Dataset(self.plot, self.analysis, self.step, self._names, self._replacements, self.nominal)
        _, columns = self.plot.latest(self.plot.vectors, max(0, len(self.plot) - rows))
        copy._columns = {name.casefold(): values for name, values in columns.items()}
        copy._length = min((len(values) for values in columns.values()), default=0)
        return copy

    def _vector(self, name: str, start: int, stop: int) -> Array:
        if is_concealed(name):
            raise KeyError(name)
        if self._columns is not None:
            return self._columns[self.plot.resolve(name).casefold()][start:stop]
        return self.plot.read(name, start, stop)

    def x(self, start: int, stop: int) -> Array:
        """Return rows of the horizontal axis."""
        if self.plot.scale is None:
            return np.arange(start, stop, dtype=float)
        return np.real(self._vector(self.plot.scale, start, stop))

    def read(self, name: str, start: int = 0, stop: int | None = None) -> Array:
        """Return rows of a signal such as ``V(out)``, ``I(R1)`` or ``I(Q1:B)``.

        Raises:
            KeyError: if there is no such signal.
        """
        stop = len(self) if stop is None else min(stop, len(self))
        if (match := _SIGNAL_RE.fullmatch(name.strip())) is None:
            return self._term(name, start, stop)
        function, inner = match.group(1).casefold(), match.group(2).strip()
        if function == "dig":
            return self._digital(name, inner, start, stop)
        if function == "v":
            if inner.casefold() in ("0", "gnd"):
                return np.zeros(max(0, stop - start))
            try:
                return self._vector(f"v({inner})", start, stop)
            except KeyError:
                return self._digital(name, inner, start, stop)
        key = inner.casefold() if len(function) == 1 else f"{inner.casefold()}:{function[1]}"
        terms = self._names.currents.get(key)
        if terms is None:
            return self._vector(name, start, stop)
        parts = [sign * self._term(vector, start, stop) for vector, sign in terms]
        return np.asarray(sum(parts[1:], parts[0])) if parts else np.zeros(max(0, stop - start))

    def _term(self, vector: str, start: int, stop: int) -> Array:
        other, sign = self._replacements.get(vector, (vector, 1))
        return sign * self._vector(other, start, stop)

    def _digital(self, name: str, node: str, start: int, stop: int) -> Array:
        events = None if is_concealed(node) else self.plot.digital.get(node.casefold())
        if events is None:
            raise KeyError(name)
        levels = digital_levels(events)
        index = np.searchsorted(events.times, self.x(start, stop), side="right") - 1
        return levels[np.maximum(index, 0)]

    def names(self) -> list[str]:
        """Return the signals that can be read, as the user would write them."""
        nodes, others = [], []
        for vector in self.plot.vectors:
            if vector == self.plot.scale or vector[0] == "@" or vector.startswith(("auto_adc", "auto_dac")) or "_cb_" in vector:
                continue
            if is_concealed(vector):
                continue
            if vector.casefold() in self._names.plain:
                others.append(vector)
            elif self.kind in (".noise", ".tf", ".sens", ".pz") or (":" in vector and "#" not in vector):
                if ":" not in vector:
                    others.append(vector)
            elif "#" not in vector:
                nodes.append(f"V({self._names.nets.get(vector.casefold(), vector)})")
        currents = []
        for key, terms in self._names.currents.items():
            if all(self._replacements.get(vector, (vector, 1))[0] in self.plot for vector, _ in terms):
                currents.append(f"I({self._names.labels.get(key, key)})")
        if not self._names.currents:
            currents = [f"I({v.split('#')[0]})" for v in self.plot.vectors if v.endswith("#branch") and "_cb_" not in v and not is_concealed(v)]
        if self.kind in (".noise", ".tf", ".sens", ".pz"):
            currents = []
        digital = [f"dig({self._names.nets.get(node, node)})" for node in self.plot.digital if not is_concealed(node)]
        return [*sorted(nodes, key=_natural), *sorted(currents, key=_natural), *digital, *others]

    def close(self) -> None:
        """Release the data."""
        self.plot.close()


def _natural(text: str) -> list[tuple[int, int, str]]:
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.casefold()) for part in re.findall(r"\d+|\D+", text)]


def digital_levels(events: DigitalEvents) -> Array:
    """Return 0 and 1 for the states of a digital node, and 0.5 if unknown."""
    return np.array([{"0": 0.0, "1": 1.0}.get(value[:1], 0.5) for value in events.values] or [0.5])


class TableDataset(Dataset):
    """One number per run, as a function of what was stepped.

    Args:
        analysis: What the numbers come from, such as ``.op``.
        x_name: Name of the stepped quantity, or ``run``.
        x: Its values.
        columns: The numbers, by name.
        units: Units of the columns, as ``V`` or ``A``.
    """

    def __init__(self, analysis: str, x_name: str, x: Sequence[float], columns: Mapping[str, Sequence[complex]]) -> None:
        self.analysis = analysis
        self.step = {}
        self.nominal = True
        self._x_name = x_name
        order = np.argsort(np.asarray(x, dtype=float), kind="stable")
        self._x = np.asarray(x, dtype=float)[order]
        self._table = {name: np.asarray(values)[order] for name, values in columns.items()}
        self._by_key = {_squeeze(name): values for name, values in self._table.items()}
        self._is_complex = any(np.iscomplexobj(values) for values in self._table.values())

    def __len__(self) -> int:
        return len(self._x)

    @property
    def first(self) -> int:
        return 0

    @property
    def is_complex(self) -> bool:
        return self._is_complex

    @property
    def can_be_summarized(self) -> bool:
        return False

    @property
    def x_name(self) -> str:
        return self._x_name

    @property
    def x_unit(self) -> str:
        return {"temp": "\u00b0C", "time": "s", "frequency": "Hz"}.get(self._x_name.casefold(), "")

    @property
    def x_dimension(self) -> Dimension:
        return NONE

    def frozen(self, rows: int) -> Dataset:
        return self

    def x(self, start: int, stop: int) -> Array:
        return self._x[start:stop]

    def read(self, name: str, start: int = 0, stop: int | None = None) -> Array:
        if (values := self._by_key.get(_squeeze(name))) is None:
            raise KeyError(name)
        return values[start:stop]

    def names(self) -> list[str]:
        return list(self._table)

    def close(self) -> None:
        self._table, self._by_key = {}, {}


def _squeeze(name: str) -> str:
    return re.sub(r"\s+", "", name).casefold()


# --------------------------------------------------------------------------- #
# Reduction
# --------------------------------------------------------------------------- #


def curve(
    data: Dataset, expression: Expression, low: float | None = None, high: float | None = None, buckets: int = 2000,
    budget: float = math.inf,
) -> tuple[Array, Array]:
    """Evaluate an expression for drawing.

    If there are many more points than ``buckets``, each bucket is reduced to
    its smallest and largest value, so no peak is lost. For very many points an
    :class:`Envelope` is used, also for data far larger than the memory.

    Args:
        low: Left edge of the visible range; None for all data.
        high: Right edge of the visible range.
        budget: Seconds to spend on reading. If that is not enough, what is
            missing is drawn from samples, and :attr:`Dataset.unread` tells
            how much there is left. Call again to go on.
    """
    start, stop = data.first, len(data)
    if stop <= start:
        return np.empty(0), np.empty(0)
    if low is not None and high is not None and is_monotonic(data):
        start = max(start, _search(data, low, start, stop) - 1)
        stop = min(stop, _search(data, high, start, stop) + 2)
    count = stop - start
    if count > 4 * _BLOCK * buckets and expression.is_local and data.can_be_summarized:
        envelope = data.envelope(expression)
        if count > 4 * envelope.block * buckets:
            data.unread = max(data.unread, envelope.extend(data, stop, budget))
            return envelope.curve(data, start, stop, buckets) if envelope.reaches(stop) else envelope.preview(data, start, stop, buckets)
    # Functions such as integ() need everything from the beginning.
    origin = start if expression.is_local else data.first
    y = expression.evaluate(data, origin, stop)[start - origin :]
    x = data.x(start, stop)
    rows = min(len(x), len(y))
    return _reduce(x[:rows], y[:rows], buckets)


class Envelope:
    """The smallest and largest value of an expression in blocks of rows.

    It is computed once, in pieces that fit in memory, and extended as a
    simulation goes on. Drawing millions of points then costs next to nothing.
    """

    def __init__(self, expression: Expression, block: int = _BLOCK) -> None:
        self._expression = expression
        self.block = block
        self._room: Array = np.empty((5, 0))  # first x, last x, lowest, highest, whether the lowest is first
        self._done = 0  # blocks

    @property
    def _table(self) -> Array:
        return self._room[:, : self._done]

    def reaches(self, stop: int) -> bool:
        """Whether everything before a row has been read."""
        return self._done >= stop // self.block

    def extend(self, data: Dataset, stop: int, budget: float = math.inf) -> float:
        """Read on for some seconds, and return how much is left, from 0 to 1."""
        block = self.block
        end = stop // block * block
        chunk = max(_CHUNK if budget == math.inf else _CHUNK // 8, block)
        began = time.perf_counter()
        for start in range(self._done * block, end, chunk):
            until = min(start + chunk, end)
            x = data.x(start, until)
            y = np.asarray(self._expression.evaluate(data, start, until), dtype=float).reshape(-1, block)
            rising = y.argmin(axis=1) <= y.argmax(axis=1)
            count = len(y)
            if self._done + count > self._room.shape[1]:  # twice as much, so that it is seldom copied
                larger = np.empty((5, max(2 * self._room.shape[1], self._done + count, 1024)))
                larger[:, : self._done] = self._table
                self._room = larger
            self._room[:, self._done : self._done + count] = x[::block], x[block - 1 :: block], y.min(axis=1), y.max(axis=1), rising
            self._done += count
            if time.perf_counter() - began > budget:
                break
        return 1 - self._done * block / end if end else 0.0

    def preview(self, data: Dataset, start: int, stop: int, buckets: int) -> tuple[Array, Array]:
        """Return the points to draw when only the beginning has been read. Peaks may be missing after it."""
        parts: list[tuple[Array, Array]] = []
        begin = min(max(self._done * self.block, start), stop)
        if begin - start > 4 * self.block * buckets:
            parts.append(self.curve(data, start, begin, buckets))
        else:
            begin = start
        size = max((stop - begin) // _SAMPLES, 1)
        for row in range(begin, stop, size):
            until = min(row + min(_BLOCK, size), stop)
            x, y = data.x(row, until), np.asarray(self._expression.evaluate(data, row, until), dtype=float)
            first, second = sorted((int(np.argmin(y)), int(np.argmax(y))))
            parts.append((x[[first, second]], y[[first, second]]))
        xs, ys = zip(*parts)
        return np.concatenate(xs), np.concatenate(ys)

    def curve(self, data: Dataset, start: int, stop: int, buckets: int) -> tuple[Array, Array]:
        """Return the points to draw for a range of many rows."""
        block = self.block
        self.extend(data, stop)
        first, last = -(-start // block), stop // block
        size = (last - first) // buckets
        whole = first + (last - first) // size * size
        x_first, x_last, low, high, rising = self._table[:, first:whole]
        lows, highs = low.reshape(-1, size), high.reshape(-1, size)
        at_low, at_high = lows.argmin(axis=1), highs.argmax(axis=1)
        is_rising = np.where(at_low == at_high, rising.reshape(-1, size)[np.arange(len(lows)), at_low] > 0, at_low < at_high)
        xs, ys = _pairs(x_first[::size], x_last[size - 1 :: size], lows.min(axis=1), highs.max(axis=1), is_rising)
        edges = [(start, first * block), (whole * block, stop)]
        head, tail = ((data.x(a, b), self._expression.evaluate(data, a, b)) for a, b in edges)
        tail = _reduce(*tail, 50)
        return np.concatenate((head[0], xs, tail[0])), np.concatenate((head[1], ys, tail[1]))


def _search(data: Dataset, value: float, start: int, stop: int) -> int:
    """Return the first row at or after ``value``, reading as little as possible."""
    if stop - start <= _CHUNK:
        return start + int(np.searchsorted(data.x(start, stop), value))
    while start < stop:
        middle = (start + stop) // 2
        if float(data.x(middle, middle + 1)[0]) < value:
            start = middle + 1
        else:
            stop = middle
    return start


def is_monotonic(data: Dataset) -> bool:
    """Return whether the horizontal axis only grows. Nested sweeps restart it."""
    if data.x_name in ("time", "frequency", "point"):
        return True
    return bool(np.all(np.diff(data.x(data.first, len(data))) >= 0))


def _reduce(x: Array, y: Array, buckets: int) -> tuple[Array, Array]:
    size = len(y) // buckets
    if size < 3:
        return x, y
    if np.iscomplexobj(y):
        return x[::size], y[::size]
    whole = len(y) // size * size
    table = y[:whole].reshape(-1, size)
    low, high = table.min(axis=1), table.max(axis=1)
    rising = table.argmin(axis=1) <= table.argmax(axis=1)
    xs, ys = _pairs(x[:whole:size], x[size - 1 : whole : size], low, high, rising)
    # The end counts, as the last value is often what one looks for.
    return np.append(xs, x[-1]), np.append(ys, y[-1])


def _pairs(first: Array, last: Array, low: Array, high: Array, rising: Array) -> tuple[Array, Array]:
    """Return two points per bucket, with the extremes in the order they came."""
    xs, ys = np.empty(2 * len(low)), np.empty(2 * len(low))
    xs[::2], xs[1::2] = first, last
    ys[::2], ys[1::2] = np.where(rising, low, high), np.where(rising, high, low)
    return xs, ys
