"""Puts the results of ``.pz``, ``.sens`` and ``.tf`` into words."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset
from core.models import parse_spice_value
from core.probing import format_quantity
from core.spice_text import split_tokens

Array = NDArray[Any]

_MOST_LINES = 20
# Settings that every part has, and that say the same as its value or nothing at all.
_REPEATED = frozenset("scale m w l area dtemp temp bv_max tce tc tc1 tc2 phase freq pwr z0 acphase acmag".split())


@dataclass(frozen=True)
class Roots:
    """Poles and zeros of a transfer function, in radians per second."""

    poles: Array
    zeros: Array

    @property
    def is_stable(self) -> bool:
        """Whether everything dies away by itself."""
        return bool(np.all(self.poles.real < 0))

    @classmethod
    def of(cls, data: Dataset) -> Roots:
        """Take them from the results of ``.pz``."""
        found: dict[str, list[complex]] = {"pole": [], "zero": []}
        for name in data.names():
            kind = name.partition("(")[0].casefold()
            if kind in found and len(values := data.read(name)):
                found[kind].append(complex(values[0]))
        poles, zeros = (np.array(sorted(found[kind], key=lambda s: (abs(s), s.imag)), complex) for kind in ("pole", "zero"))
        return cls(poles, zeros)

    def describe(self) -> list[str]:
        """Return a line for each, with frequency and damping."""
        lines = []
        for title, roots in (("Pole", self.poles), ("Zero", self.zeros)):
            lines += [f"{title}: {_root(root)}" for root in roots if root.imag >= 0 or not _has_partner(root, roots)]
        if len(self.poles):
            lines.append("All poles are in the left half-plane: the circuit is stable." if self.is_stable else
                         "There is a pole in the right half-plane or on its edge: the circuit is not stable.")  # fmt: skip
        return lines or ["There are no poles or zeros."]


def _has_partner(root: complex, roots: Array) -> bool:
    return bool(np.any(np.abs(roots - root.conjugate()) <= 1e-9 * abs(root)))


def _root(root: complex) -> str:
    frequency = format_quantity(abs(root) / (2 * math.pi), "Hz")
    if abs(root.imag) <= 1e-9 * abs(root):
        return f"{root.real:.6g} rad/s ({frequency})"
    damping = -root.real / abs(root)
    quality = f", Q = {1 / (2 * damping):.4g}" if damping > 1e-9 else ""
    return f"{root.real:.6g} \u00b1 j{abs(root.imag):.6g} rad/s ({frequency}, damping {damping:.4g}{quality})"


@dataclass(frozen=True)
class Influence:
    """How much one setting of a part matters.

    Attributes:
        name: The part, or a setting of it such as ``q1 bf``.
        slope: Change of the output per unit.
        percent: Change of the output when the setting grows by 1 %; None if its value is not known.
    """

    name: str
    slope: float
    percent: float | None


def influences(data: Dataset, circuit: Sequence[str]) -> list[Influence]:
    """Return what matters in a DC sensitivity analysis, the most important first.

    Args:
        circuit: The lines of the netlist, which give the values of the parts.
    """
    values = _values(circuit)
    found = []
    for name in data.names():
        slope = float(np.real(data.read(name)[0])) if len(data) else 0.0
        part, _, setting = re.sub(r"[:_](?=[a-z0-9_]+$)", "\0", name.casefold(), count=0).rpartition("\0")
        own = values.get(name.casefold())
        if slope == 0 or not math.isfinite(slope) or (own is None and setting in _REPEATED and part):
            continue
        found.append(Influence(name if own is not None or not part else f"{part} {setting}", slope, None if own is None else slope * own / 100))
    return sorted(found, key=lambda item: (item.percent is None, -abs(item.percent if item.percent is not None else item.slope)))


def _values(circuit: Sequence[str]) -> dict[str, float]:
    """Return the values of the parts whose value is a plain number."""
    values: dict[str, float] = {}
    for line in circuit:
        if line[:1].casefold() not in tuple("rclvi"):
            continue
        tokens = split_tokens(line)
        words = [token for token in tokens[3:] if token.casefold() != "dc"]
        try:
            values[tokens[0].casefold()] = parse_spice_value(words[0])
        except (IndexError, ValueError):
            continue
    return values


def describe(data: Dataset, circuit: Sequence[str] = ()) -> list[str]:
    """Return the results of a special analysis as lines of text; empty for all others."""
    if data.kind == ".pz":
        return Roots.of(data).describe()
    if data.kind == ".tf" and len(data):
        return _transfer(data)
    if data.kind != ".sens" or data.is_complex:
        return []
    output = " ".join(data.analysis.split()[1:])
    found = influences(data, circuit)
    if not found:
        return [f"Nothing in the circuit changes {output}."]
    lines = [f"What {output} depends on, the most important first:"]
    for item in found[:_MOST_LINES]:
        change = f"{format_quantity(item.percent, _unit(output))} per 1 %" if item.percent is not None else ""
        lines.append(f"{item.name}: {change}{' = ' if change else ''}{item.slope:.4g} per unit")
    if len(found) > _MOST_LINES:
        lines.append(f"{len(found) - _MOST_LINES} others matter less.")
    return lines


def _unit(output: str) -> str:
    return "A" if output[:1].casefold() == "i" else "V"


def _transfer(data: Dataset) -> list[str]:
    lines: list[str] = []
    for name in data.names():
        value, key = float(np.real(data.read(name)[0])), name.casefold()
        if key == "transfer_function":
            lines.insert(0, f"Transfer function: {value:.6g}")
        elif key.endswith("input_impedance"):
            lines.append(f"Input resistance at {name.partition('#')[0]}: {format_quantity(value, 'Ω')}")
        elif key.startswith("output_impedance"):
            lines.append(f"Output resistance{name[len('output_impedance'):].replace('_', ' ')}: {format_quantity(value, 'Ω')}")
    return lines
