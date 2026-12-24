"""Waveform arithmetic, such as ``V(out)*I(R1)`` or ``db(V(out)/V(in))``."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from core.models import parse_spice_value

Array = NDArray[Any]
Dimension = tuple[int, int, int]
"""Exponents of volt, ampere and second."""

NONE: Dimension = (0, 0, 0)
_UNITS: dict[Dimension, str] = {
    NONE: "",
    (1, 0, 0): "V",
    (0, 1, 0): "A",
    (1, 1, 0): "W",
    (1, -1, 0): "\u03a9",
    (-1, 1, 0): "S",
    (0, 0, 1): "s",
    (0, 0, -1): "Hz",
    (1, 1, 1): "J",
    (0, 1, 1): "C",
    (1, 0, 1): "Wb",
    (1, 0, -1): "V/s",
    (0, 1, -1): "A/s",
    (2, 0, 0): "V\u00b2",
    (0, 2, 0): "A\u00b2",
}


class ExpressionError(ValueError):
    """A mistake in an expression, or a signal that does not exist."""


class Signals(Protocol):
    """Where an expression gets its data."""

    def read(self, name: str, start: int, stop: int) -> Array:
        """Return rows of a signal, or raise :class:`KeyError`."""

    def x(self, start: int, stop: int) -> Array:
        """Return rows of the horizontal axis: time, frequency or sweep."""

    @property
    def x_dimension(self) -> Dimension:
        """The dimension of the horizontal axis."""


@dataclass(frozen=True)
class _Rows:
    signals: Signals
    start: int
    stop: int


Evaluate = Callable[[_Rows], Any]


@dataclass(frozen=True)
class _Node:
    evaluate: Evaluate
    dimension: Callable[[Dimension], Dimension | None]  # of the x axis -> of the result
    is_local: bool = True  # each row depends only on the same row of the signals
    unit: str = ""  # overrides the dimension, for dB and degrees


@dataclass(frozen=True)
class Expression:
    """A parsed expression.

    Attributes:
        text: The source.
        is_local: Whether parts of the data can be evaluated separately.
        names: The signals used, such as ``V(out)``.
    """

    text: str
    _root: _Node
    names: tuple[str, ...]

    @property
    def is_local(self) -> bool:
        return self._root.is_local

    def unit(self, signals: Signals) -> str:
        """Return the unit of the result, or an empty string if unknown."""
        if self._root.unit:
            return self._root.unit
        dimension = self._root.dimension(signals.x_dimension)
        return "" if dimension is None else _UNITS.get(dimension, "")

    def evaluate(self, signals: Signals, start: int, stop: int) -> Array:
        """Return rows ``start`` to ``stop`` of the result.

        Raises:
            ExpressionError: if a signal does not exist.
        """
        try:
            with np.errstate(all="ignore"):
                value = np.asarray(self._root.evaluate(_Rows(signals, start, stop)))
        except KeyError as exc:
            raise ExpressionError(f"there is no signal {exc.args[0]}") from exc
        if value.dtype == bool:
            value = value.astype(float)
        return np.broadcast_to(value, (stop - start,)) if value.ndim == 0 else value


# --------------------------------------------------------------------------- #
# Functions
# --------------------------------------------------------------------------- #


def _widths(x: Array) -> Array:
    return np.diff(x) if len(x) > 1 else np.zeros(0)


def _mean(x: Array, y: Array) -> Any:
    span = float(np.real(x[-1] - x[0])) if len(x) else 0.0
    if span == 0:
        return np.mean(y) if len(y) else math.nan
    return np.sum((y[1:] + y[:-1]) / 2 * _widths(x)) / span


def _integral(x: Array, y: Array) -> Array:
    if len(y) < 2:
        return np.zeros_like(y)
    return np.concatenate(([0], np.cumsum((y[1:] + y[:-1]) / 2 * _widths(x))))


def _derivative(x: Array, y: Array) -> Array:
    if len(y) < 2:
        return np.zeros_like(y)
    slope = np.diff(y) / _widths(x)
    # A discontinuity can put two points at the same time.
    slope[~np.isfinite(slope)] = 0
    return np.concatenate((slope[:1], (slope[1:] + slope[:-1]) / 2, slope[-1:]))


def _decibel(y: Array) -> Array:
    return np.asarray(20 * np.log10(np.abs(y)))


def _phase(y: Array) -> Array:
    return np.asarray(np.degrees(np.angle(y)))


def _real_power(a: Array, b: Array) -> Array:
    if np.isrealobj(a) and np.any(np.asarray(a) < 0) and np.any(np.asarray(b) % 1 != 0):
        return np.asarray(np.sign(a) * np.abs(a) ** b)
    return np.asarray(np.asarray(a, dtype=np.result_type(a, float)) ** b)


# name: (function, smallest and largest number of arguments)
_KEEPING: dict[str, tuple[Callable[..., Any], int, int]] = {
    "abs": (np.abs, 1, 1),
    "mag": (np.abs, 1, 1),
    "re": (np.real, 1, 1),
    "im": (np.imag, 1, 1),
    "conj": (np.conj, 1, 1),
    "min": (lambda *a: np.min(np.stack(np.broadcast_arrays(*a)), axis=0), 2, 9),
    "max": (lambda *a: np.max(np.stack(np.broadcast_arrays(*a)), axis=0), 2, 9),
    "limit": (lambda y, a, b: np.clip(y, np.minimum(a, b), np.maximum(a, b)), 3, 3),
    "hypot": (np.hypot, 2, 2),
    "round": (np.round, 1, 1),
    "floor": (np.floor, 1, 1),
    "ceil": (np.ceil, 1, 1),
    "int": (np.trunc, 1, 1),
    "uramp": (lambda y: np.maximum(y, 0), 1, 1),
}
_PURE: dict[str, tuple[Callable[..., Any], int, int]] = {
    "exp": (np.exp, 1, 1),
    "ln": (lambda y: np.log(np.abs(y)), 1, 1),
    "log": (lambda y: np.log(np.abs(y)), 1, 1),
    "log10": (lambda y: np.log10(np.abs(y)), 1, 1),
    "sin": (np.sin, 1, 1),
    "cos": (np.cos, 1, 1),
    "tan": (np.tan, 1, 1),
    "asin": (np.arcsin, 1, 1),
    "acos": (np.arccos, 1, 1),
    "atan": (np.arctan, 1, 1),
    "atan2": (np.arctan2, 2, 2),
    "sinh": (np.sinh, 1, 1),
    "cosh": (np.cosh, 1, 1),
    "tanh": (np.tanh, 1, 1),
    "sgn": (np.sign, 1, 1),
    "u": (lambda y: np.where(np.real(y) > 0, 1.0, 0.0), 1, 1),
}
_WHOLE: dict[str, Callable[[Array, Array], Any]] = {
    "avg": _mean,
    "rms": lambda x, y: np.sqrt(np.real(_mean(x, np.abs(y) ** 2))),
    "pp": lambda _x, y: np.max(np.real(y)) - np.min(np.real(y)) if len(y) else math.nan,
}
_CONSTANTS = {"pi": math.pi, "e": math.e}

FUNCTIONS = tuple(sorted([*_KEEPING, *_PURE, *_WHOLE, "d", "db", "integ", "ph", "phase", "sqrt", "pow", "if", "dig"]))
"""Names of the functions, for completion in the UI."""


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #

_TOKENS = re.compile(
    r"\s*(?:"
    r"(?P<signal>(?:v|i[cbedgs]?|dig)\s*\([^()]*\))"
    r"|(?P<part>(?:v(?:db|m|p|r|i)|i(?:db|p|r|i))\s*\([^()]*\))"
    r"|(?P<vector>@[^\s\[\]]+\[\w+\])"
    r"|(?P<number>(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?(?:meg|mil|[tgkmunpf\u00b5])?(?![\w]))"
    r"|(?P<name>[a-z_][\w.#:]*(?:-sweep)?)"
    r"|(?P<operator>\*\*|<=|>=|==|!=|[-+*/^(),<>&|!])"
    r")",
    re.IGNORECASE,
)
_PARTS = {"db": "db", "m": "mag", "p": "ph", "r": "re", "i": "im"}
_PRECEDENCE = {"|": 1, "&": 2, "==": 3, "!=": 3, "<": 4, ">": 4, "<=": 4, ">=": 4, "+": 5, "-": 5, "*": 6, "/": 6}
_POWERS = ("^", "**")


def parse_expression(text: str) -> Expression:
    """Parse an expression; raises ExpressionError with a readable message."""
    return _Parser(text).parse()


class _Parser:
    def __init__(self, text: str) -> None:
        self._text = text.strip()
        self._tokens = self._split(self._text)
        self._next = 0
        self._names: list[str] = []

    @staticmethod
    def _split(text: str) -> list[tuple[str, str]]:
        tokens: list[tuple[str, str]] = []
        position = 0
        while position < len(text):
            match = _TOKENS.match(text, position)
            if match is None or match.lastgroup is None:
                raise ExpressionError(f"unexpected {text[position:].strip()[:12]!r}")
            tokens.append((match.lastgroup, match.group(match.lastgroup)))
            position = match.end()
        return tokens

    def parse(self) -> Expression:
        if not self._tokens:
            raise ExpressionError("the expression is empty")
        root = self._binary(0)
        if self._next < len(self._tokens):
            raise ExpressionError(f"unexpected {self._tokens[self._next][1]!r}")
        return Expression(self._text, root, tuple(dict.fromkeys(self._names)))

    # -- grammar ----------------------------------------------------------------- #

    def _peek(self) -> str:
        return self._tokens[self._next][1] if self._next < len(self._tokens) else ""

    def _take(self, expected: str = "") -> tuple[str, str]:
        if self._next >= len(self._tokens):
            raise ExpressionError(f"{expected!r} is missing at the end" if expected else "the expression is incomplete")
        token = self._tokens[self._next]
        if expected and token[1] != expected:
            raise ExpressionError(f"expected {expected!r} before {token[1]!r}")
        self._next += 1
        return token

    def _binary(self, lowest: int) -> _Node:
        left = self._unary()
        while (level := _PRECEDENCE.get(self._peek(), 0)) > lowest:
            _, operator = self._take()
            left = _combine(operator, left, self._binary(level))
        return left

    def _unary(self) -> _Node:
        if self._peek() in ("-", "+", "!"):
            _, operator = self._take()
            operand = self._unary()
            if operator == "+":
                return operand
            if operator == "-":
                return _Node(lambda rows: -np.asarray(operand.evaluate(rows)), operand.dimension, operand.is_local)
            return _Node(lambda rows: ~_truth(operand.evaluate(rows)), _pure, operand.is_local)
        return self._power()

    def _power(self) -> _Node:
        base = self._atom()
        if self._peek() not in _POWERS:
            return base
        self._take()
        exponent = self._unary()  # right associative, and 2^-1 is allowed

        def dimension(x: Dimension) -> Dimension | None:
            inner = base.dimension(x)
            if inner == NONE or inner is None:
                return inner
            try:
                power = float(exponent.evaluate(_NO_ROWS))
            except (TypeError, ValueError, KeyError, AttributeError):
                return None
            return _scaled(inner, power)

        return _Node(
            lambda rows: _real_power(base.evaluate(rows), exponent.evaluate(rows)),
            dimension,
            base.is_local and exponent.is_local,
        )

    def _atom(self) -> _Node:
        kind, text = self._take()
        if kind == "number":
            value = parse_spice_value(text)
            return _Node(lambda _rows: value, _pure)
        if kind == "part":
            # As in SPICE: VDB(out) is db(V(out)). Phases are in degrees, like those of ph().
            short, _, rest = text.partition("(")
            return _function(_PARTS[short.strip()[1:].casefold()], [self._signal(f"{short[0]}({rest}")])
        if kind in ("signal", "vector"):
            return self._signal(text)
        if kind == "name":
            return self._call(text) if self._peek() == "(" else self._name(text)
        if text == "(":
            inner = self._binary(0)
            self._take(")")
            return inner
        raise ExpressionError(f"unexpected {text!r}")

    def _signal(self, text: str) -> _Node:
        name = re.sub(r"\s+", "", text)
        function, _, rest = name.partition("(")
        parts = rest[:-1].split(",")
        if function.casefold() == "v" and len(parts) == 2:
            a, b = self._signal(f"V({parts[0]})"), self._signal(f"V({parts[1]})")
            return _combine("-", a, b)
        if not name.startswith("@") and (len(parts) != 1 or not parts[0]):
            raise ExpressionError(f"{text!r} is not a signal")
        self._names.append(name)
        dimension: Dimension = (1, 0, 0) if function.casefold() == "v" else (0, 1, 0)
        if function.casefold() == "dig":
            dimension = NONE
        return _Node(lambda rows: rows.signals.read(name, rows.start, rows.stop), lambda _x: dimension)

    def _name(self, text: str) -> _Node:
        lowered = text.casefold()
        if lowered in ("time", "frequency", "freq", "x"):
            return _Node(lambda rows: rows.signals.x(rows.start, rows.stop), lambda x: x)
        if lowered in _CONSTANTS:
            constant = _CONSTANTS[lowered]
            return _Node(lambda _rows: constant, _pure)
        self._names.append(text)
        return _Node(lambda rows: rows.signals.read(text, rows.start, rows.stop), lambda _x: None)

    def _call(self, text: str) -> _Node:
        name = text.casefold()
        self._take("(")
        arguments = [self._binary(0)]
        while self._peek() == ",":
            self._take()
            arguments.append(self._binary(0))
        self._take(")")
        return _function(name, arguments)


def _pure(_x: Dimension) -> Dimension | None:
    return NONE


class _NoSignals:
    """Lets a constant exponent be evaluated without data."""

    x_dimension = NONE

    def read(self, name: str, start: int, stop: int) -> Array:
        raise KeyError(name)

    def x(self, start: int, stop: int) -> Array:
        raise KeyError("x")


_NO_ROWS = _Rows(_NoSignals(), 0, 0)


def _truth(value: Any) -> Array:
    return np.real(np.asarray(value)) > 0.5


def _scaled(dimension: Dimension, power: float) -> Dimension | None:
    scaled = [exponent * power for exponent in dimension]
    if any(value != round(value) for value in scaled):
        return None
    return round(scaled[0]), round(scaled[1]), round(scaled[2])


_OPERATORS: dict[str, Callable[[Any, Any], Any]] = {
    "+": lambda a, b: np.asarray(a) + b,
    "-": lambda a, b: np.asarray(a) - b,
    "*": lambda a, b: np.asarray(a) * b,
    "/": lambda a, b: np.true_divide(a, b),
    "<": lambda a, b: np.real(a) < np.real(b),
    ">": lambda a, b: np.real(a) > np.real(b),
    "<=": lambda a, b: np.real(a) <= np.real(b),
    ">=": lambda a, b: np.real(a) >= np.real(b),
    "==": lambda a, b: np.asarray(a) == b,
    "!=": lambda a, b: np.asarray(a) != b,
    "&": lambda a, b: _truth(a) & _truth(b),
    "|": lambda a, b: _truth(a) | _truth(b),
}


def _combine(operator: str, left: _Node, right: _Node) -> _Node:
    apply = _OPERATORS[operator]

    def dimension(x: Dimension) -> Dimension | None:
        a, b = left.dimension(x), right.dimension(x)
        if operator in ("+", "-"):
            # A plain number takes on the unit of the other side.
            return b if a == NONE else a if b in (NONE, a) else None
        if operator not in ("*", "/"):
            return NONE
        if a is None or b is None:
            return None
        sign = 1 if operator == "*" else -1
        return a[0] + sign * b[0], a[1] + sign * b[1], a[2] + sign * b[2]

    unit = left.unit if operator in ("+", "-") and left.unit else ""
    return _Node(
        lambda rows: apply(left.evaluate(rows), right.evaluate(rows)), dimension, left.is_local and right.is_local, unit
    )


def _function(name: str, arguments: list[_Node]) -> _Node:
    first = arguments[0]
    local = all(argument.is_local for argument in arguments)

    def require(low: int, high: int) -> None:
        if not low <= len(arguments) <= high:
            wanted = str(low) if low == high else f"{low} or more"
            raise ExpressionError(f"{name}() takes {wanted} argument{'s' if low > 1 else ''}")

    def call(function: Callable[..., Any]) -> Evaluate:
        return lambda rows: function(*(argument.evaluate(rows) for argument in arguments))

    if name in _KEEPING or name in _PURE:
        function, low, high = _KEEPING.get(name) or _PURE[name]
        require(low, high)
        return _Node(call(function), first.dimension if name in _KEEPING else _pure, local)
    if name == "sqrt":
        require(1, 1)
        return _Node(
            call(lambda y: np.sqrt(np.asarray(y) if np.iscomplexobj(y) else np.maximum(y, 0))),
            lambda x: None if (inner := first.dimension(x)) is None else _scaled(inner, 0.5),
            local,
        )
    if name == "pow":
        require(2, 2)
        return _Node(call(_real_power), lambda _x: None, local)
    if name == "db":
        require(1, 1)
        return _Node(call(_decibel), _pure, local, "dB")
    if name in ("ph", "phase"):
        require(1, 1)
        return _Node(call(_phase), _pure, local, "\u00b0")
    if name == "if":
        require(3, 3)
        return _Node(call(lambda c, a, b: np.where(_truth(c), a, b)), arguments[1].dimension, local)
    if name not in _WHOLE and name not in ("d", "integ"):
        raise ExpressionError(f"there is no function {name}()")

    require(1, 1)
    whole = _WHOLE.get(name) or (_derivative if name == "d" else _integral)

    def evaluate(rows: _Rows) -> Any:
        x = np.real(rows.signals.x(rows.start, rows.stop))
        return whole(x, np.broadcast_to(first.evaluate(rows), x.shape))

    def dimension(x: Dimension) -> Dimension | None:
        inner = first.dimension(x)
        if inner is None or name in _WHOLE:
            return inner
        sign = -1 if name == "d" else 1
        return inner[0] + sign * x[0], inner[1] + sign * x[1], inner[2] + sign * x[2]

    return _Node(evaluate, dimension, False)
