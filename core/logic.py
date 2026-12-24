"""Boolean algebra for the logic converter: expressions, truth tables and gates."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

MAX_INPUTS = 8
INPUTS = "ABCDEFGH"
OUTPUT = "OUT"


class LogicError(ValueError):
    """An expression that cannot be understood, or is too large."""


@dataclass(frozen=True)
class Term:
    """Part of an expression.

    Attributes:
        kind: ``input``, ``constant``, ``not``, ``and``, ``or`` or ``xor``.
        name: The letter of an input; ``0`` or ``1`` for a constant.
        parts: What the operation works on.
    """

    kind: str
    name: str = ""
    parts: tuple[Term, ...] = ()

    def value(self, inputs: Mapping[str, bool]) -> bool:
        """Return the result for certain inputs."""
        if self.kind == "input":
            return inputs[self.name]
        if self.kind == "constant":
            return self.name == "1"
        values = [part.value(inputs) for part in self.parts]
        if self.kind == "not":
            return not values[0]
        if self.kind == "and":
            return all(values)
        return any(values) if self.kind == "or" else sum(values) % 2 == 1

    def inputs(self) -> set[str]:
        """Return the letters it depends on."""
        return {self.name} if self.kind == "input" else {name for part in self.parts for name in part.inputs()}


_TOKEN_RE = re.compile(r"\s*(?:(NAND|NOR|XNOR|XOR|AND|OR|NOT)\b|([A-Ha-h])|([01])|(\|\||&&|[()+|&*\u00b7^\u2295!~/']))", re.IGNORECASE)
_WORDS = {"and": "*", "or": "+", "xor": "^", "not": "!", "&": "*", "&&": "*", "\u00b7": "*", "|": "+", "||": "+", "~": "!", "/": "!", "\u2295": "^"}


class _Parser:
    def __init__(self, text: str) -> None:
        self._tokens: list[str] = []
        place = 0
        text = text.rstrip()
        while place < len(text):
            match = _TOKEN_RE.match(text, place)
            if match is None:
                raise LogicError(f"{text[place:].strip()[:12]!r} is not known; inputs are called A to H, as in A'B + C")
            word = (match[1] or "").lower()
            self._tokens.append(word if word in ("nand", "nor", "xnor") else _WORDS.get(word or match[4] or "", match[4]) or (match[2] or match[3]).upper())
            place = match.end()
        self._place = 0

    def _peek(self) -> str:
        return self._tokens[self._place] if self._place < len(self._tokens) else ""

    def _take(self) -> str:
        self._place += 1
        return self._tokens[self._place - 1]

    def run(self) -> Term:
        if not self._tokens:
            raise LogicError("there is no expression")
        term = self._or()
        if self._peek():
            raise LogicError(f"{self._peek()!r} is not expected here")
        return term

    def _chain(self, kind: str, signs: tuple[str, str], operand: str) -> Term:
        parts = [getattr(self, operand)()]
        while self._peek() in signs:
            sign = self._take()
            parts.append(getattr(self, operand)())
            if sign == signs[1]:
                parts = [_not(_joined(kind, parts))]
        return _joined(kind, parts)

    def _or(self) -> Term:
        return self._chain("or", ("+", "nor"), "_xor")

    def _xor(self) -> Term:
        return self._chain("xor", ("^", "xnor"), "_and")

    def _and(self) -> Term:
        parts = [self._factor()]
        while (sign := self._peek()) and (sign in ("*", "nand", "!", "(") or sign[0] in INPUTS + "01"):
            if sign in ("*", "nand"):
                self._take()
            parts.append(self._factor())
            if sign == "nand":
                parts = [_not(_joined("and", parts))]
        return _joined("and", parts)

    def _factor(self) -> Term:
        if not self._peek():
            raise LogicError("the expression is not complete")
        token = self._take()
        if token == "!":
            return _not(self._factor())
        if token == "(":
            term = self._or()
            if self._peek() != ")":
                raise LogicError("a ) is missing")
            self._take()
        elif token in ("0", "1"):
            term = Term("constant", token)
        elif token in tuple(INPUTS):
            term = Term("input", token)
        else:
            raise LogicError(f"{token!r} is not expected here")
        while self._peek() == "'":
            self._take()
            term = _not(term)
        return term


def _not(term: Term) -> Term:
    return term.parts[0] if term.kind == "not" else Term("not", parts=(term,))


def _joined(kind: str, parts: Sequence[Term]) -> Term:
    return parts[0] if len(parts) == 1 else Term(kind, parts=tuple(parts))


def parse_logic(text: str) -> Term:
    """Parse an expression such as ``A'B + C(D ^ E)`` or ``not A and B``.

    Raises:
        LogicError: if it cannot be understood.
    """
    return _Parser(text).run()


# --------------------------------------------------------------------------- #
# Truth tables
# --------------------------------------------------------------------------- #


def table_of(term: Term, names: Sequence[str]) -> list[bool]:
    """Return the results for all inputs; the first name is the highest bit, as in a printed table."""
    return [term.value(dict(zip(names, bits))) for bits in rows(len(names))]


def rows(count: int) -> Iterator[tuple[bool, ...]]:
    """Return the inputs of each row of a truth table."""
    for row in range(1 << count):
        yield tuple(bool(row >> (count - 1 - index) & 1) for index in range(count))


def simplified(table: Sequence[bool | None], names: Sequence[str]) -> str:
    """Return the shortest sum of products for a truth table; None in it means that it does not matter.

    This is the method of Quine and McCluskey. What is left after the necessary
    products is covered by the ones that cover most, which may in rare cases
    be one more than needed.
    """
    count = len(names)
    wanted = {row for row, value in enumerate(table) if value}
    if not wanted:
        return "0"
    free = {row for row, value in enumerate(table) if value is None}
    if len(wanted) + len(free) == len(table):
        return "1"
    primes = _primes(wanted | free)
    cover = {prime: {row for row in wanted if row & ~prime[1] == prime[0]} for prime in primes}
    chosen: list[tuple[int, int]] = []
    left = set(wanted)
    for row in sorted(wanted):
        owners = [prime for prime, covered in cover.items() if row in covered]
        if len(owners) == 1 and owners[0] not in chosen:
            chosen.append(owners[0])
            left -= cover[owners[0]]
    while left:
        best = max(cover, key=lambda prime: (len(cover[prime] & left), prime[1].bit_count(), -prime[0]))
        chosen.append(best)
        left -= cover[best]
    return " + ".join(_product(prime, names, count) for prime in sorted(chosen, key=lambda prime: (-prime[1].bit_count(), -prime[0])))


def _primes(rows_used: Iterable[int]) -> list[tuple[int, int]]:
    """Return the products that cannot be made simpler, as fixed bits and a mask of free ones."""
    present = {(row, 0) for row in rows_used}
    found: list[tuple[int, int]] = []
    while present:
        merged, following = set(), set()
        groups: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for item in present:
            groups.setdefault((item[1], item[0].bit_count()), []).append(item)
        for (mask, ones), members in groups.items():
            others = {item[0] for item in groups.get((mask, ones + 1), ())}
            for value, _ in members:
                for bit in (1 << index for index in range(MAX_INPUTS)):
                    if not value & bit and not mask & bit and value | bit in others:
                        merged |= {(value, mask), (value | bit, mask)}
                        following.add((value, mask | bit))
        found += sorted(present - merged)
        present = following
    return found


def _product(prime: tuple[int, int], names: Sequence[str], count: int) -> str:
    value, mask = prime
    return "".join(
        name + ("" if value >> (count - 1 - index) & 1 else "'")
        for index, name in enumerate(names) if not mask >> (count - 1 - index) & 1
    )  # fmt: skip


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Gate:
    """A gate and the nets it is connected to.

    Attributes:
        kind: Name of the symbol: ``and``, ``or``, ``xor``, ``nand``, ``nor``, ``xnor``, ``inverter`` or ``buffer``.
        inputs: One or two nets.
    """

    kind: str
    inputs: tuple[str, ...]
    output: str


class _Builder:
    """Turns an expression into gates with at most two inputs. Equal parts share a gate."""

    def __init__(self, uses_nand: bool) -> None:
        self._uses_nand = uses_nand
        self._known: dict[tuple[str, tuple[str, ...]], str] = {}
        self.gates: list[Gate] = []

    def gate(self, kind: str, *inputs: str) -> str:
        """Add a gate, unless there is one already; returns its output."""
        inputs = tuple(sorted(inputs))
        if self._uses_nand and kind != "nand":
            return self._from_nand(kind, *inputs)
        if (kind, inputs) not in self._known:
            self._known[kind, inputs] = net = f"g{len(self.gates) + 1}"
            self.gates.append(Gate(kind, inputs, net))
        return self._known[kind, inputs]

    def _from_nand(self, kind: str, a: str, b: str = "") -> str:
        if kind == "inverter":
            same = next((gate for gate in self.gates if gate.output == a and len(set(gate.inputs)) == 1), None)
            return same.inputs[0] if same is not None else self.gate("nand", a, a)  # twice is as good as never
        if kind == "and":
            return self.gate("inverter", self.gate("nand", a, b))
        if kind == "or":
            return self.gate("nand", self.gate("inverter", a), self.gate("inverter", b))
        if kind in ("nor", "xnor"):
            return self.gate("inverter", self.gate("xor" if kind == "xnor" else "or", a, b))
        middle = self.gate("nand", a, b)
        return self.gate("nand", self.gate("nand", a, middle), self.gate("nand", b, middle))

    def net(self, term: Term) -> str:
        """Return the net that carries a part of the expression."""
        if term.kind == "input":
            return term.name
        if term.kind == "constant":
            raise LogicError("the result is always the same, so there is nothing to build")
        if term.kind == "not":
            inner = term.parts[0]
            if inner.kind in ("and", "or", "xor"):
                return self._chain(inner, {"and": "nand", "or": "nor", "xor": "xnor"}[inner.kind])
            return self.gate("inverter", self.net(inner))
        return self._chain(term, term.kind)

    def _chain(self, term: Term, last: str) -> str:
        """Join the parts in pairs, so that the signal passes as few gates as possible."""
        nets = [self.net(part) for part in term.parts]
        while len(nets) > 2:
            nets = [self.gate(term.kind, *nets[index : index + 2]) if index + 1 < len(nets) else nets[index] for index in range(0, len(nets), 2)]
        return self.gate(last, *nets)


def gates_of(term: Term, uses_nand: bool = False) -> list[Gate]:
    """Return a circuit for an expression, whose output is the net ``OUT``.

    Args:
        uses_nand: Whether to use nothing but NAND gates.

    Raises:
        LogicError: if the expression does not depend on its inputs.
    """
    term = without_constants(term)
    builder = _Builder(uses_nand)
    result = builder.net(term)
    if result in INPUTS:
        return [Gate("nand", (result, result), "g1"), Gate("nand", ("g1", "g1"), OUTPUT)] if uses_nand else [Gate("buffer", (result,), OUTPUT)]
    used, needed = [], {result}
    for gate in reversed(builder.gates):
        if gate.output in needed:
            needed.update(gate.inputs)
            used.append(gate)
    names = {result: OUTPUT}
    return [Gate(gate.kind, tuple(names.get(net, net) for net in gate.inputs), names.get(gate.output, gate.output)) for gate in reversed(used)]


def without_constants(term: Term) -> Term:
    """Return an equal expression in which 0 and 1 only occur alone."""
    if term.kind in ("input", "constant"):
        return term
    parts = [without_constants(part) for part in term.parts]
    fixed = [part.name for part in parts if part.kind == "constant"]
    if term.kind == "not":
        return Term("constant", "0" if fixed == ["1"] else "1") if fixed else _not(parts[0])
    others = [part for part in parts if part.kind != "constant"]
    if term.kind == "xor":
        flips = fixed.count("1") % 2
        if not others:
            return Term("constant", str(flips))
        return _not(_joined("xor", others)) if flips else _joined("xor", others)
    ruling = "0" if term.kind == "and" else "1"
    if ruling in fixed:
        return Term("constant", ruling)
    return _joined(term.kind, others) if others else Term("constant", "1" if ruling == "0" else "0")


def result_of(gates: Sequence[Gate], inputs: Mapping[str, bool]) -> bool:
    """Return what a circuit of gates gives."""
    levels = dict(inputs)
    for gate in gates:
        values = [levels[net] for net in gate.inputs]
        kind = gate.kind
        level = all(values) if kind in ("and", "nand", "buffer", "inverter") else any(values) if kind in ("or", "nor") else values[0] != values[1]
        levels[gate.output] = level != (kind in ("nand", "nor", "xnor", "inverter"))
    return levels[OUTPUT]


def depth_of(gates: Sequence[Gate]) -> dict[str, int]:
    """Return how many gates there are at most before the output of each, itself included."""
    depth: dict[str, int] = {}
    for gate in gates:
        depth[gate.output] = 1 + max(depth.get(net, 0) for net in gate.inputs)
    return depth


__all__ = ["INPUTS", "MAX_INPUTS", "OUTPUT", "Gate", "LogicError", "Term", "depth_of", "gates_of", "parse_logic",
           "result_of", "rows", "simplified", "table_of", "without_constants"]  # fmt: skip
