"""Chooses the solver and the number of threads that suit the size of a circuit.

ngspice has two solvers. KLU is several times faster on large circuits, and no
better on small ones. Threads share the work of calculating BSIM transistors
only, and on a small circuit they cost more than they give. Neither choice
depends on chance: the same circuit always gives exactly the same numbers.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from core.engine.resources import processors

KLU_ELEMENTS = 400
THREADED_TRANSISTORS = 100
_THREADED_LEVELS = frozenset({8, 14, 49, 54})  # BSIM3 and BSIM4, for which ngspice has threads
_ANALYSES_WITH_KLU = frozenset({".op", ".tran", ".dc", ".ac"})
_ALL_ANALYSES = _ANALYSES_WITH_KLU | {".noise", ".tf", ".disto", ".pz", ".sens", ".sp", ".pss", ".hb"}
_SOLVER_RE = re.compile(r"\s*(?:\.opt|\+).*\b(?:klu|sparse)\b", re.IGNORECASE)
_LEVEL_RE = re.compile(r"\blevel\s*=\s*(\d+)", re.IGNORECASE)
_DEEPEST = 50


@dataclass(frozen=True)
class Size:
    """How large a circuit is, with its subcircuits written out."""

    elements: int = 0
    transistors: int = 0


@dataclass
class _Part:
    elements: int = 0
    transistors: int = 0
    parts: list[str] = field(default_factory=list)


def size_of(deck: Sequence[str]) -> Size:
    """Count the elements of a deck."""
    parts: dict[str, _Part] = {"": _Part()}
    path = [""]
    for line in deck[1:]:
        text = line.strip()
        words = text.split()
        if not words:
            continue
        card = words[0].casefold()
        if card == ".subckt" and len(words) > 1:
            path.append(words[1].casefold())
            parts[path[-1]] = _Part()
        elif card == ".ends" and len(path) > 1:
            path.pop()
        elif card[0].isalpha():
            part = parts[path[-1]]
            if card[0] == "x":
                names = [word for word in re.split(r"\bparams:", text, flags=re.IGNORECASE)[0].split() if "=" not in word]
                part.parts.append(names[-1].casefold())
            else:
                part.elements += 1
                part.transistors += card[0] == "m"
    known: dict[str, Size] = {}

    def total(name: str, depth: int) -> Size:
        if name not in parts or depth > _DEEPEST:
            return Size()
        if name not in known:
            inner = [total(other, depth + 1) for other in parts[name].parts]
            known[name] = Size(
                parts[name].elements + sum(item.elements for item in inner),
                parts[name].transistors + sum(item.transistors for item in inner),
            )
        return known[name]

    return total("", 0)


def tune(deck: Sequence[str]) -> tuple[list[str], int]:
    """Return the deck with the solver to use, and the number of threads.

    A deck that names a solver itself, with ``.options klu`` or ``sparse``, keeps it.
    """
    size = size_of(deck)
    result = list(deck)
    cards = {words[0].lower() for line in deck if (words := line.split())}
    if (
        size.elements >= KLU_ELEMENTS
        and not cards & (_ALL_ANALYSES - _ANALYSES_WITH_KLU)
        and not any(map(_SOLVER_RE.match, deck[1:]))
    ):
        result.insert(len(result) - 1, ".options klu")
    levels = {int(match.group(1)) for line in deck if (match := _LEVEL_RE.search(line)) is not None}
    if size.transistors < THREADED_TRANSISTORS or not levels & _THREADED_LEVELS:
        return result, 1
    # Two threads on one core get in each other's way, and half of the cores are often not real ones.
    return result, min(processors(), max(2, (os.cpu_count() or 1) // 2))
