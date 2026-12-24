"""The ``.meas`` and ``.four`` directives, computed from recorded data."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset
from core.analysis.deck import AnalysisError
from core.analysis.expression import Expression, ExpressionError, parse_expression
from core.analysis.spectrum import Fourier, fourier
from core.models import parse_spice_value

Array = NDArray[Any]

_ANALYSES = ("tran", "ac", "dc", "op", "noise")
_STATISTICS = ("avg", "max", "min", "pp", "rms", "integ")
_KEYS = ("from", "to", "at", "when", "val", "rise", "fall", "cross", "td", "trig", "targ")
_OPTION_RE = re.compile(rf"\b({'|'.join(_KEYS)})\b\s*=?\s*", re.IGNORECASE)


@dataclass(frozen=True)
class _Event:
    """A crossing: ``expression = level``, the ``count``-th time."""

    expression: Expression | None  # None: a fixed position
    level: Expression | None = None
    position: float = 0.0
    edge: str = "cross"
    count: int = 1  # -1 for the last one
    delay: float = -math.inf

    def locate(self, data: Dataset) -> float:
        if self.expression is None or self.level is None:
            return self.position
        x = data.x(data.first, len(data))
        y = _real(self.expression.evaluate(data, data.first, len(data)) - self.level.evaluate(data, data.first, len(data)))
        found = crossings(x, y, self.edge)
        found = found[found >= self.delay]
        index = self.count - 1 if self.count > 0 else -1
        if len(found) == 0 or index >= len(found):
            verb = {"rise": "rises through", "fall": "falls through"}.get(self.edge, "crosses")
            times = "never" if len(found) == 0 else f"only {len(found)} time{'s' if len(found) > 1 else ''}"
            wanted = f"; number {self.count} was asked for" if self.count > 1 else ""
            raise AnalysisError(f"{self.expression.text} {verb} {self.level.text} {times} within {_span(x)}{wanted}")
        return float(found[index])


@dataclass(frozen=True)
class Measurement:
    """One ``.meas`` directive."""

    name: str
    analysis: str  # empty: any
    kind: str
    expression: Expression | None = None
    low: float | None = None
    high: float | None = None
    events: tuple[_Event, ...] = field(default=())

    def applies_to(self, data: Dataset) -> bool:
        """Return whether the measurement is meant for this analysis."""
        return not self.analysis or data.kind == f".{self.analysis}"

    def evaluate(self, data: Dataset, earlier: Mapping[str, float]) -> float:
        """Return the result.

        Args:
            earlier: Results of other measurements, for ``param`` expressions.

        Raises:
            AnalysisError: if it cannot be determined from the data.
        """
        try:
            return self._evaluate(data, earlier)
        except ExpressionError as exc:
            raise AnalysisError(str(exc)) from exc

    def _evaluate(self, data: Dataset, earlier: Mapping[str, float]) -> float:
        if self.kind == "delay":
            return self.events[1].locate(data) - self.events[0].locate(data)
        if self.kind == "when":
            return self.events[0].locate(data)
        assert self.expression is not None
        if self.kind == "param":
            return float(np.real(self.expression.evaluate(_Constants(earlier), 0, 1)[0]))
        if len(data) == data.first:
            raise AnalysisError("there is no data")
        x = data.x(data.first, len(data))
        y = _real(self.expression.evaluate(data, data.first, len(data)))
        if self.kind == "find":
            position = self.events[0].locate(data)
            slack = 1e-9 * (max(x) - min(x))  # the last step of a sweep is seldom exact
            if not min(x) - slack <= position <= max(x) + slack:
                raise AnalysisError(f"{position:g} is outside the simulated range")
            return float(np.interp(position, x, y))
        return self._statistic(x, y)

    def _statistic(self, x: Array, y: Array) -> float:
        low = x[0] if self.low is None else self.low
        high = x[-1] if self.high is None else self.high
        inside = (x > low) & (x < high)
        if not high >= low or high < x[0] or low > x[-1]:
            raise AnalysisError(f"the interval {low:g} to {high:g} is outside what was simulated, {_span(x)}")
        # Add the ends of the interval, which may lie between two points.
        xs = np.concatenate(([low], x[inside], [high]))
        ys = np.concatenate(([np.interp(low, x, y)], y[inside], [np.interp(high, x, y)]))
        if self.kind == "max":
            return float(ys.max())
        if self.kind == "min":
            return float(ys.min())
        if self.kind == "pp":
            return float(ys.max() - ys.min())
        values = ys**2 if self.kind == "rms" else ys
        area = float(np.sum((values[1:] + values[:-1]) / 2 * np.diff(xs)))
        if self.kind == "integ":
            return area
        mean = area / (high - low) if high > low else float(values[0])
        return math.sqrt(max(mean, 0)) if self.kind == "rms" else mean


class _Constants:
    """Lets an expression refer to earlier results by name."""

    x_dimension = (0, 0, 0)

    def __init__(self, values: Mapping[str, float]) -> None:
        self._values = {name.casefold(): value for name, value in values.items()}

    def read(self, name: str, start: int, stop: int) -> Array:
        if name.casefold() not in self._values:
            raise KeyError(name)
        return np.full(stop - start, self._values[name.casefold()])

    def x(self, start: int, stop: int) -> Array:
        raise KeyError("x")


def _span(x: Array) -> str:
    return f"{x[0]:g} to {x[-1]:g}" if len(x) else "an empty result"


def _real(values: Array) -> Array:
    return np.abs(values) if np.iscomplexobj(values) else np.asarray(values, dtype=float)


def crossings(x: Array, y: Array, edge: str = "cross") -> Array:
    """Return where ``y`` passes zero, interpolated.

    Args:
        edge: ``rise``, ``fall``, or ``cross`` for both.
    """
    above = y >= 0
    changes = np.flatnonzero(above[1:] != above[:-1])
    if edge != "cross":
        changes = changes[above[changes + 1] == (edge == "rise")]
    before, after = y[changes], y[changes + 1]
    return np.asarray(x[changes] + (x[changes + 1] - x[changes]) * before / (before - after))


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def parse_measurement(line: str) -> Measurement:
    """Parse a ``.meas`` line.

    Supported are ``avg``, ``max``, ``min``, ``pp``, ``rms`` and ``integ`` with
    ``from=`` and ``to=``; ``find ... at=`` and ``find ... when``; ``when``;
    ``trig ... targ ...``; and ``param``.

    Raises:
        AnalysisError: if it is malformed.
    """
    words = line.split(maxsplit=1)[1].strip() if len(line.split(maxsplit=1)) > 1 else ""
    first, _, rest = words.partition(" ")
    analysis = ""
    if first.casefold() in _ANALYSES:
        analysis = first.casefold()
        first, _, rest = rest.strip().partition(" ")
    kind, _, tail = rest.strip().partition(" ")
    kind = kind.casefold()
    try:
        if kind.startswith("param"):
            source = re.sub(r"^param\b\s*=?\s*", "", rest.strip(), flags=re.IGNORECASE)
            return Measurement(first, analysis, "param", parse_expression(source.strip("'{}\" ")))
        if kind in _STATISTICS:
            head, options = _options(tail)
            low = parse_spice_value(options["from"]) if "from" in options else None
            high = parse_spice_value(options["to"]) if "to" in options else None
            return Measurement(first, analysis, kind, parse_expression(head), low, high)
        if kind == "find":
            head, options = _options(tail)
            if "at" in options:
                event = _Event(None, position=parse_spice_value(options["at"]))
            else:
                event = _event(options["when"], options)
            return Measurement(first, analysis, "find", parse_expression(head), events=(event,))
        if kind == "when":
            _, options = _options(rest.strip())
            return Measurement(first, analysis, "when", events=(_event(options["when"], options),))
        if kind == "trig":
            split = re.split(r"\btarg\b", rest.strip(), flags=re.IGNORECASE)
            if len(split) == 2:
                events = tuple(_trigger(part) for part in (split[0][4:], split[1]))
                return Measurement(first, analysis, "delay", events=events)
    except (KeyError, ValueError) as exc:
        raise AnalysisError(f"{line.strip()}: {exc}") from exc
    raise AnalysisError(f"{line.strip()}: this form of .meas is not supported")


def _options(text: str) -> tuple[str, dict[str, str]]:
    """Split ``V(out) from=1m to=2m`` into the expression and its options."""
    parts = _OPTION_RE.split(text)
    options = {key.casefold(): value.strip() for key, value in zip(parts[1::2], parts[2::2])}
    return parts[0].strip(), options


def _event(condition: str, options: dict[str, str]) -> _Event:
    left, equals, right = condition.partition("=")
    if not equals:
        raise AnalysisError(f"{condition!r} is not a condition such as V(out)=1")
    edge, count = _edge(options)
    delay = parse_spice_value(options["td"]) if "td" in options else -math.inf
    return _Event(parse_expression(left), parse_expression(right), edge=edge, count=count, delay=delay)


def _trigger(text: str) -> _Event:
    head, options = _options(text)
    if "at" in options:
        return _Event(None, position=parse_spice_value(options["at"]))
    if "=" in head:
        return _event(head, options)
    return _event(f"{head}={options['val']}", options)


def _edge(options: dict[str, str]) -> tuple[str, int]:
    for edge in ("rise", "fall", "cross"):
        if edge in options:
            return edge, -1 if options[edge].casefold() == "last" else int(options[edge])
    return "cross", 1


@dataclass(frozen=True)
class FourierRequest:
    """One ``.four`` directive."""

    fundamental: float
    harmonics: int
    expressions: tuple[Expression, ...]

    def evaluate(self, data: Dataset) -> list[tuple[str, Fourier]]:
        """Analyse each expression; raises AnalysisError if it is impossible."""
        rows = data.first, len(data)
        try:
            return [
                (e.text, fourier(data.x(*rows), _real(e.evaluate(data, *rows)), self.fundamental, self.harmonics))
                for e in self.expressions
            ]
        except ExpressionError as exc:
            raise AnalysisError(str(exc)) from exc


def parse_fourier(line: str) -> FourierRequest:
    """Parse ``.four <frequency> [harmonics] <expression> ...``."""
    words = line.split()[1:]
    try:
        fundamental = parse_spice_value(words[0])
        has_count = len(words) > 1 and words[1].isdigit()
        expressions = tuple(parse_expression(word) for word in words[2 if has_count else 1 :])
        if not expressions:
            raise ValueError("no signal is given")
        return FourierRequest(fundamental, int(words[1]) if has_count else 9, expressions)
    except (IndexError, ValueError) as exc:
        raise AnalysisError(f"{line.strip()}: {exc}") from exc


def describe_fourier(name: str, result: Fourier) -> str:
    """Return a table for the log."""
    lines = [
        f"Fourier analysis of {name} at {result.fundamental:g} Hz",
        f"  DC {result.mean:.5g}   THD {100 * result.distortion:.4g} %",
    ]
    for index, (amplitude, phase) in enumerate(zip(result.amplitudes, result.phases), start=1):
        lines.append(f"  {index:>2}  {index * result.fundamental:>10.4g} Hz  {amplitude:>10.4g}  {phase:>8.2f}\u00b0")
    return "\n".join(lines)
