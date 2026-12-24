"""Turns a transfer function such as ``1/(1+s*R*C)`` into a circuit.

The circuit is a chain of integrators with real capacitors. Unlike the
``s_xfer`` model of ngspice it also has the right operating point.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.spice_text import closing, split_arguments

_TOKEN = re.compile(r"\s*(\*\*|[-+*/^()]|(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?[a-z]*|[a-z_][\w.]*)", re.IGNORECASE)
_MAX_ORDER = 30
_ONE = "1"

Polynomial = list[str]
"""Coefficients, that of 1 first. They are expressions; an empty one is zero."""


class LaplaceError(ValueError):
    """An expression that is not a ratio of polynomials in s."""


def _sum(a: str, b: str) -> str:
    return f"({a}+{b})" if a and b else a or b


def _product(a: str, b: str) -> str:
    if not a or not b:
        return ""
    return b if a == _ONE else a if b == _ONE else f"{a}*{b}"


def _add(p: Polynomial, q: Polynomial) -> Polynomial:
    size = max(len(p), len(q))
    return [_sum(a, b) for a, b in zip(p + [""] * (size - len(p)), q + [""] * (size - len(q)))]


def _multiply(p: Polynomial, q: Polynomial) -> Polynomial:
    if len(p) + len(q) - 2 > _MAX_ORDER:
        raise LaplaceError(f"the order is above {_MAX_ORDER}")
    result = [""] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            result[i + j] = _sum(result[i + j], _product(a, b))
    return result


@dataclass(frozen=True)
class Transfer:
    """A ratio of polynomials with a delay."""

    top: Polynomial
    bottom: Polynomial
    delay: str = ""

    @property
    def is_constant(self) -> bool:
        return len(self.top) == len(self.bottom) == 1 and not self.delay

    def times(self, other: Transfer) -> Transfer:
        return Transfer(
            _multiply(self.top, other.top), _multiply(self.bottom, other.bottom), _sum(self.delay, other.delay)
        )

    def inverse(self) -> Transfer:
        return Transfer(self.bottom, self.top, f"(-{self.delay})" if self.delay else "")

    def plus(self, other: Transfer) -> Transfer:
        if self.delay != other.delay:
            raise LaplaceError("terms with different delays cannot be added")
        if self.bottom == other.bottom:
            return Transfer(_add(self.top, other.top), self.bottom, self.delay)
        top = _add(_multiply(self.top, other.bottom), _multiply(other.top, self.bottom))
        return Transfer(top, _multiply(self.bottom, other.bottom), self.delay)


class _Parser:
    def __init__(self, text: str) -> None:
        self._text = text.replace("{", "(").replace("}", ")")
        self._place = 0

    def _peek(self) -> str:
        match = _TOKEN.match(self._text, self._place)
        if match is None:
            if self._text[self._place :].strip():
                raise LaplaceError(f"unexpected {self._text[self._place :].strip()[:10]!r}")
            return ""
        return match.group(1)

    def _take(self) -> str:
        token = self._peek()
        if match := _TOKEN.match(self._text, self._place):
            self._place = match.end()
        return token

    def parse(self) -> Transfer:
        result = self._sum()
        if rest := self._peek():
            raise LaplaceError(f"unexpected {rest!r}")
        return result

    def _sum(self) -> Transfer:
        result = self._product()
        while self._peek() in ("+", "-"):
            sign = self._take()
            term = self._product()
            result = result.plus(term if sign == "+" else term.times(Transfer(["(-1)"], [_ONE])))
        return result

    def _product(self) -> Transfer:
        result = self._factor()
        while self._peek() in ("*", "/"):
            operator = self._take()
            factor = self._factor()
            result = result.times(factor if operator == "*" else factor.inverse())
        return result

    def _factor(self) -> Transfer:
        if self._peek() in ("+", "-"):
            sign = self._take()
            factor = self._factor()
            return factor if sign == "+" else factor.times(Transfer(["(-1)"], [_ONE]))
        base = self._atom()
        if self._peek() not in ("**", "^"):
            return base
        self._take()
        power = self._factor()
        if not power.is_constant:
            raise LaplaceError("s cannot be in a power")
        text = power.top[0] or "0"
        if base.is_constant:
            return Transfer([f"(({base.top[0] or '0'}/{base.bottom[0]})**({text}/{power.bottom[0]}))"], [_ONE])
        parts = re.sub(r"[()]", "", text).split("*")
        is_negative = parts.count("-1") % 2 == 1
        count = [part for part in parts if part != "-1"] or [_ONE]
        if len(count) != 1 or not count[0].isdigit() or power.bottom != [_ONE]:
            raise LaplaceError("s can only be raised to a whole number")
        result = Transfer([_ONE], [_ONE])
        for _ in range(int(count[0])):
            result = result.times(base)
        return result.inverse() if is_negative else result

    def _atom(self) -> Transfer:
        token = self._take()
        if token == "(":
            result = self._sum()
            if self._take() != ")":
                raise LaplaceError("a parenthesis is not closed")
            return result
        if not token or not (token[0].isalnum() or token[0] in "._"):
            raise LaplaceError(f"unexpected {token or 'end'!r}")
        if self._peek() == "(" and not token[0].isdigit():
            start = self._text.index("(", self._place)
            end = closing(self._text, start)
            if end < 0:
                raise LaplaceError("a parenthesis is not closed")
            inside = self._text[start + 1 : end]
            self._place = end + 1
            parts = [_Parser(part).parse() for part in split_arguments(inside)]
            if all(part.is_constant for part in parts):
                return Transfer([f"{token}({inside})"], [_ONE])
            if token.lower() == "exp" and len(parts) == 1:
                part = parts[0]
                if not part.delay and len(part.bottom) == 1 and len(part.top) == 2 and not part.top[0]:
                    return Transfer([_ONE], [_ONE], f"(-1*{part.top[1]}/{part.bottom[0]})")
            raise LaplaceError(f"{token}() of s is not supported")
        return Transfer(["", _ONE], [_ONE]) if token.lower() == "s" else Transfer([token], [_ONE])


def _trimmed(polynomial: Polynomial) -> Polynomial:
    size = max((index + 1 for index, item in enumerate(polynomial) if item), default=0)
    return polynomial[:size]


def circuit(text: str, name: str, source: str, node: str) -> tuple[list[str], str]:
    """Return the lines of a filter for the voltage at a node.

    Args:
        text: The transfer function.
        name: Goes into the names of the elements.
        source: The node with the input.
        node: What the names of new nodes begin with.

    Returns:
        The lines, and the node with the output.

    Raises:
        LaplaceError: if the function is not supported.
    """
    transfer = _Parser(text).parse()
    top, bottom = _trimmed(transfer.top), _trimmed(transfer.bottom)
    if not bottom:
        raise LaplaceError("it divides by zero")
    order = len(bottom) - 1
    lowest = next(index for index, item in enumerate(bottom) if item)
    # Time is counted in units in which the coefficients are of the same size.
    unit = f"(abs({bottom[order]}/({bottom[lowest]}))**(1/{order - lowest}))" if order > lowest else _ONE
    lines: list[str] = []

    def state(index: int) -> str:
        return f"{node}{index}"

    def scaled(item: str, power: int) -> str:
        return item if unit == _ONE or power == 0 else f"({item})*{unit}**({power})"

    def gain(into: str, control: str, value: str) -> None:
        lines.append(f"G_{name}_{len(lines)} 0 {into} {control} 0 {{{value}}}")

    # State k is s**k times the first one, in those units. The highest follows from the others.
    for index in range(order):
        gain(state(index), state(index + 1), _ONE)
        lines.append(f"C_{name}_{index} {state(index)} 0 {{{unit}}}")
    gain(state(order), source, f"1/({scaled(bottom[order], -order)})")
    for index, item in enumerate(bottom[:-1]):
        if item:
            gain(state(order), state(index), f"-({scaled(item, -index)})/({scaled(bottom[order], -order)})")
    lines.append(f"R_{name}_{order} {state(order)} 0 1")
    for index in range(order, len(top) - 1):  # more zeros than poles: differentiate
        gain(state(index + 1), state(index), _ONE)
        lines.append(f"L_{name}_{index} {state(index + 1)} 0 {{{unit}}}")
    out = f"{node}o"
    for index, item in enumerate(top):
        if item:
            gain(out, state(index), scaled(item, -index))
    lines.append(f"R_{name}_o {out} 0 1")
    if transfer.delay:
        lines += [f"E_{name}_d {node}d 0 {out} 0 1", f"T_{name}_d {node}d 0 {node}e 0 Z0=1k TD={{{transfer.delay}}}",
                  f"R_{name}_d {node}e 0 1k"]  # fmt: skip
        out = f"{node}e"
    return lines, out