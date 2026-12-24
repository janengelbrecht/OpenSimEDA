"""The convergence doctor: ways to get a simulation going that ngspice gives up on.

Each treatment adds to the one before, mildest first. Most cost some accuracy,
so whoever uses them must tell the user which one it took.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from core.models import parse_spice_value
from core.spice_text import closing, split_arguments

GEAR = ".option method=gear"
LOOSE = ".option reltol=0.01 abstol=1n vntol=100u itl1=500 itl4=100"
SHUNTS = ".option rshunt=1e12 cshunt=1e-12"

_TROUBLE_RE = re.compile(
    r"timestep too small|singular matrix|stepping failed|op failed|no convergence|iteration limit|"
    r"operating point could not|finding the operating point", re.IGNORECASE
)  # fmt: skip
_NO_START_RE = re.compile(r"operating point|initial timepoint|op failed", re.IGNORECASE)
_SIGNAL_RE = re.compile(r"(?<![\w.])[vi]\s*\(", re.IGNORECASE)
_CURRENT_RE = re.compile(r"(?<![\w.])i\s*\(", re.IGNORECASE)
_SOURCE_RE = re.compile(r"(b\S*)\s+(\S+)\s+(\S+)\s+v\s*=\s*(.+)$", re.IGNORECASE)
_COMPARISONS = ("<=", ">=", "<", ">")


@dataclass(frozen=True)
class Treatment:
    """A changed circuit to try.

    Attributes:
        text: What was done and what it costs, for the user.
        lines: The complete deck.
        directive: What to write on the sheet to make it permanent, if possible.
    """

    text: str
    lines: tuple[str, ...]
    directive: str = ""


def is_convergence_problem(messages: str) -> bool:
    """Tell if ngspice gave up on the numbers, rather than on the netlist."""
    return _TROUBLE_RE.search(messages) is not None


def treatments(lines: Sequence[str], messages: str = "") -> list[Treatment]:
    """Return what to try for a circuit, in order.

    Args:
        lines: The deck that failed.
        messages: What ngspice said. If it found no starting point, the method
            of integration makes no difference and is left alone.
    """
    deck = _joined(lines)
    transient = any(_card(line) == ".tran" for line in deck)
    found: list[Treatment] = []
    added: list[str] = []

    def add(text: str, option: str = "") -> None:
        if option:
            added.append(option)
            deck.insert(len(deck) - 1, option)
        found.append(Treatment(text, tuple(deck), "\n".join(added)))

    if transient and not _NO_START_RE.search(messages):
        add("Gear integration instead of trapezoidal. It damps ringing between time steps, and slightly also real ringing", GEAR)
    add("looser tolerances: 1 % instead of 0.1 %", LOOSE)
    add("1 teraohm and 1 picofarad from every node to ground", SHUNTS)
    smooth, count = _smoothed(deck)
    if count:
        deck[:] = smooth
        found.append(Treatment(f"sudden steps in {count} behavioural source{'s' * (count > 1)} made 10 mV wide, with 1 ohm and "
                               "1 nF at the output", tuple(deck)))  # fmt: skip
    if transient and not any(_card(line) == ".tran" and re.search(r"\buic\b", line, re.IGNORECASE) for line in deck):
        deck[:] = [f"{line} uic" if _card(line) == ".tran" else line for line in deck]
        found.append(Treatment("starting with all voltages at zero, not from the operating point", tuple(deck)))
    return found


def _card(line: str) -> str:
    return (line.split(None, 1) or [""])[0].lower()


def _joined(lines: Sequence[str]) -> list[str]:
    """Put continuation lines on the line they belong to."""
    result: list[str] = []
    for line in (part for text in lines for part in text.splitlines()):
        if line.lstrip().startswith("+") and result:
            result[-1] += " " + line.lstrip()[1:].strip()
        else:
            result.append(line)
    return result


# -- sudden steps ---------------------------------------------------------- #


def _smoothed(lines: Sequence[str]) -> tuple[list[str], int]:
    """Soften the steps of behavioural voltage sources; returns how many had any."""
    result: list[str] = []
    count = 0
    for line in lines:
        match = _SOURCE_RE.match(line)
        formula = smooth(match.group(4)) if match is not None else ""
        if match is None or formula == match.group(4):
            result.append(line)
            continue
        count += 1
        name, plus, minus = match.group(1), match.group(2), match.group(3)
        inside = f"{name}#soft"
        result += [f"{name} {inside} {minus} V={formula}", f"R_{name}_soft {inside} {plus} 1", f"C_{name}_soft {plus} {minus} 1n"]
    return result, count


def smooth(formula: str) -> str:
    """Return a formula in which comparisons of signals change gradually."""
    return _value(formula) if _SIGNAL_RE.search(formula) else formula


def _value(text: str) -> str:
    """Soften the inside of an expression that stands for a number."""
    if (mark := _find(text, ("?",))) is not None:
        colon = _matching_colon(text, mark[0] + 1)
        if colon < 0:
            return text
        condition, first, second = text[: mark[0]], text[mark[0] + 1 : colon], text[colon + 1 :]
        yes, no = _value(first), _value(second)
        truth = _truth(condition)
        if truth is None:
            return f"{condition}?{yes}:{no}"
        return f"(({no.strip()})+(({yes.strip()})-({no.strip()}))*{truth})"
    if _find(text, ("||", "&&", *_COMPARISONS)) is not None:
        return _truth(text) or text
    pieces: list[str] = []
    place = 0
    while (start := text.find("(", place)) >= 0 and (end := closing(text, start)) > 0:
        name = re.search(r"[A-Za-z_]\w*$", text[place:start])
        called = name.group(0).lower() if name else ""
        inside = text[start + 1 : end]
        if called == "u" and _SIGNAL_RE.search(inside):
            pieces.append(text[place : start - 1] + _step(_value(inside), inside))
        elif called in ("v", "i"):
            pieces.append(text[place : end + 1])
        else:
            changed = ",".join(_value(part) for part in split_arguments(inside)) if inside else ""
            pieces.append(f"{text[place:start]}({changed})")
        place = end + 1
    return "".join(pieces) + text[place:]


def _truth(text: str) -> str | None:
    """Return a value from 0 to 1 for a condition; None to leave it as it is."""
    text = text.strip()
    if text.startswith("(") and closing(text, 0) == len(text) - 1:
        return _truth(text[1:-1])
    for operator in ("||", "&&"):
        if (mark := _find(text, (operator,))) is not None:
            left, right = _truth(text[: mark[0]]), _truth(text[mark[0] + 2 :])
            if left is None or right is None:
                return None
            return f"(1-(1-{left})*(1-{right}))" if operator == "||" else f"({left}*{right})"
    if text.startswith("!") and not text.startswith("!="):
        inside = _truth(text[1:])
        return None if inside is None else f"(1-{inside})"
    if _find(text, ("==", "!=")) is None and (mark := _find(text, _COMPARISONS)) is not None:
        left_text, right_text = text[: mark[0]], text[mark[0] + len(mark[1]) :]
        if not _SIGNAL_RE.search(text) or re.search(r"\btime\b", text, re.IGNORECASE):
            return None
        a, b = _value(left_text).strip(), _value(right_text).strip()
        return _step(f"({a})-({b})" if mark[1][0] == ">" else f"({b})-({a})", text)
    return None


def _step(difference: str, original: str) -> str:
    width = "10u" if _CURRENT_RE.search(original) else "10m"
    return f"(0.5+0.5*tanh(({difference})/{width}))"


def _find(text: str, operators: tuple[str, ...]) -> tuple[int, str] | None:
    """Return the first of some operators outside parentheses."""
    depth = 0
    for index, letter in enumerate(text):
        depth += (letter in "({[") - (letter in ")}]")
        if depth == 0:
            for operator in operators:
                if text.startswith(operator, index):
                    return index, operator
    return None


def _matching_colon(text: str, start: int) -> int:
    depth = waiting = 0
    for index in range(start, len(text)):
        letter = text[index]
        depth += (letter in "({[") - (letter in ")}]")
        if depth == 0 and letter == "?":
            waiting += 1
        elif depth == 0 and letter == ":":
            if waiting == 0:
                return index
            waiting -= 1
    return -1


# -- simulations that crawl ------------------------------------------------- #


class Pace:
    """Notices that a transient has all but stopped.

    That happens with stray inductances and ideal switches: the time step falls
    to picoseconds and stays there, which looks like a program that hangs.
    """

    PATIENCE = 4.0
    """Seconds to watch before judging."""
    _WINDOW = 3.0
    _TOO_LONG = 120.0

    def __init__(self, lines: Sequence[str]) -> None:
        self.step, self.stop = _times(lines)
        self._samples: deque[tuple[float, float, int]] = deque()
        self._began: float | None = None

    def is_stuck(self, now: float, time: float, rows: int) -> bool:
        """Take a sample.

        Args:
            now: A clock, in seconds.
            time: How far the simulation has come.
            rows: How many points it has calculated.
        """
        if self.stop <= 0 or self.step <= 0:
            return False
        if self._began is None:
            self._began = now
        self._samples.append((now, time, rows))
        while len(self._samples) > 2 and now - self._samples[1][0] >= self._WINDOW:
            self._samples.popleft()
        then, earlier, before = self._samples[0]
        if now - self._began < self.PATIENCE or now - then < self._WINDOW or rows == before:
            return False
        advance = time - earlier
        needs = (self.stop - time) / advance * (now - then) if advance > 0 else float("inf")
        return needs > self._TOO_LONG and advance / (rows - before) < self.step / 100

    def pause(self) -> None:
        """Forget the samples, since the simulation was not running all the time."""
        self._samples.clear()
        self._began = None


def _times(lines: Sequence[str]) -> tuple[float, float]:
    """Return the time step and the end of the transient; zeros if there is none."""
    for line in lines:
        if _card(line) == ".tran":
            numbers = [word for word in line.split()[1:] if not word[0].isalpha()]
            try:
                return parse_spice_value(numbers[0]), parse_spice_value(numbers[1])
            except (ValueError, IndexError):
                return 0.0, 0.0
    return 0.0, 0.0

