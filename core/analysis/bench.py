"""The analyses behind the instruments that test a circuit on their own.

Each takes the netlist as drawn, puts its own sources at the pins of the
instrument, and returns a deck for a process in the background.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.bode import bare_circuit, without_stimuli
from core.analysis.deck import AnalysisError
from core.logic import rows
from core.models import GROUND_NET

Array = NDArray[Any]

# --------------------------------------------------------------------------- #
# IV analyser
# --------------------------------------------------------------------------- #

DEVICES = {"Diode": ("", 1), "NPN": ("I", 1), "PNP": ("I", -1), "NMOS": ("V", 1), "PMOS": ("V", -1)}
"""What drives the control pin of each kind of part, and the sign of all voltages and currents."""

_KINDS = {"d": "Diode", "npn": "NPN", "pnp": "PNP", "nmos": "NMOS", "pmos": "PMOS", "njf": "NMOS", "pjf": "PMOS"}
_MODEL_RE = re.compile(r"\s*\.model\s+(\S+)\s+(\w+)(.*)", re.IGNORECASE)


@dataclass(frozen=True)
class Sweep:
    """A range of values in equal steps."""

    start: float
    stop: float
    count: int

    @property
    def step(self) -> float:
        """The distance between two values."""
        return (self.stop - self.start) / (self.count - 1) if self.count > 1 else 1.0

    @property
    def values(self) -> Array:
        """All of them."""
        return np.linspace(self.start, self.stop, self.count)


def connected(lines: Sequence[str], nets: Collection[str], known: Collection[str]) -> list[str]:
    """Return the circuit without its analyses and without the parts that have no connection to some nets.

    Args:
        nets: Where to begin. Ground connects nothing.
        known: All nets of the drawing.
    """
    bare = bare_circuit(lines)
    names = {name.casefold() for name in known} - {GROUND_NET}
    elements, depth = dict[int, set[str]](), 0
    for index, line in enumerate(bare[1:], start=1):
        words = [word.casefold() for word in re.split(r"[\s()\[\],=]+", line) if word]
        card = words[0] if words else ""
        depth += (card == ".subckt") - (card == ".ends")
        if depth == 0 and card[:1].isalpha():
            elements[index] = {word for word in words[1:] if word in names or "#" in word}
    reached = {net.casefold() for net in nets} - {GROUND_NET}
    kept: set[int] = set()
    while found := {index for index, touched in elements.items() if index not in kept and touched & reached}:
        kept |= found
        reached |= {net for index in found for net in elements[index]}
    return [line for index, line in enumerate(bare) if index not in elements or index in kept]


def device_kind(lines: Sequence[str], nets: Sequence[str]) -> str:
    """Return what kind of part is between some nets, as in :data:`DEVICES`; empty if that is not known."""
    models = {match[1].casefold(): (match[2].casefold(), match[3].casefold()) for line in lines if (match := _MODEL_RE.match(line))}
    wanted = {net.casefold() for net in nets} - {GROUND_NET}
    for line in lines[1:]:
        words = line.casefold().split()
        if not words or words[0][0] not in "dqmj" or not wanted & set(words[1:5]):
            continue
        for word in words[3:]:
            kind, text = models.get(word, ("", ""))
            if kind == "vdmos":
                return "PMOS" if "pchan" in text else "NMOS"
            if kind in _KINDS:
                return _KINDS[kind]
    return ""


def curve_deck(lines: Sequence[str], nets: Sequence[str], known: Collection[str], own: str, kind: str, main: Sweep, control: Sweep) -> list[str]:
    """Return a deck that gives the current into the first pin as a function of its voltage.

    Args:
        nets: Of the pins: anode and cathode, or collector, base and emitter, or drain, gate and source.
        own: Name of the instrument, whose loads are left out.
        main: Voltages between the first and the last pin.
        control: Currents or voltages at the control pin.

    Raises:
        AnalysisError: if nothing is connected, or the settings make no sense.
    """
    drive, sign = DEVICES[kind]
    if main.count < 2 or main.start == main.stop:
        raise AnalysisError("the sweep needs two different voltages")
    first, last = nets[0], nets[1] if not drive else nets[2]
    present = [line for line in lines if not re.match(rf"\w_{re.escape(own)}_", line, re.IGNORECASE)]
    kept = connected(present, [first], known)
    if not any(line[:1].isalpha() for line in kept[1:]) or first == last:
        raise AnalysisError("connect the part to the pins of the instrument, and nothing else")
    deck = [*kept, f"V_{own}_X {own.lower()}_iv {last} DC 0", f"V_{own}_M {own.lower()}_iv {first} DC 0"]
    if last != GROUND_NET:
        deck.append(f"V_{own}_R {last} 0 DC 0")
    cards = f".dc V_{own}_X {sign * main.start!r} {sign * main.stop!r} {sign * main.step!r}"
    if drive:
        name = f"{drive}_{own}_C"
        nodes = f"{last} {nets[1]}" if drive == "I" else f"{nets[1]} {last}"
        deck.append(f"{name} {nodes} DC 0")
        cards += f" {name} {sign * control.start!r} {sign * control.stop!r} {sign * control.step!r}"
    return [*deck, cards, ".end"]


def split_curves(x: Array, current: Array, count: int) -> list[tuple[Array, Array]]:
    """Return a curve for each value of the control pin."""
    if not count or len(x) % count:
        raise AnalysisError("the analysis was not completed")
    return list(zip(x.reshape(count, -1), current.reshape(count, -1)))


# --------------------------------------------------------------------------- #
# Network analyser
# --------------------------------------------------------------------------- #


def port_deck(lines: Sequence[str], nets: Sequence[str], own: str, impedance: float, start: float, stop: float, points: int) -> list[str]:
    """Return a deck that gives the scattering parameters between two nets and ground.

    Raises:
        AnalysisError: if a setting or a connection makes no sense.
    """
    if not 0 < start < stop or points < 1 or not impedance > 0:
        raise AnalysisError("the start frequency must be positive and below the stop frequency, and the impedance positive")
    if GROUND_NET in nets:
        raise AnalysisError("a port is connected to ground")
    if nets[0] == nets[1]:
        raise AnalysisError("both ports are connected to the same net")
    kept = without_stimuli(bare_circuit(lines))
    ports = []
    for number, net in enumerate(nets, start=1):  # as in a real one, no direct current flows into the ports
        inner = f"{own.lower()}_port{number}"
        ports += [f"V_{own}_P{number} {inner} 0 DC 0 AC 1 portnum {number} z0 {impedance!r}", f"C_{own}_B{number} {inner} {net} 1000"]
    return [*kept, *ports, f".sp dec {points} {start!r} {stop!r} 0", ".end"]


@dataclass(frozen=True)
class Network:
    """Scattering parameters.

    Attributes:
        values: By name, such as ``S21``.
        impedance: Of both ports.
    """

    frequency: Array
    values: dict[str, Array]
    impedance: float

    def at(self, frequency: float) -> dict[str, complex]:
        """Return all of them at one frequency."""
        place, known = math.log10(frequency), np.log10(self.frequency)
        return {name: complex(np.interp(place, known, y.real), np.interp(place, known, y.imag)) for name, y in self.values.items()}


def impedance_of(reflection: complex, reference: float) -> complex:
    """Return the impedance that reflects so much."""
    return reference * (1 + reflection) / (1 - reflection) if abs(1 - reflection) > 1e-12 else complex(math.inf, 0)


def standing_wave_ratio(reflection: complex) -> float:
    """Return the ratio of the highest to the lowest voltage on a line."""
    size = abs(reflection)
    return (1 + size) / (1 - size) if size < 1 else math.inf


def smith_grid() -> list[Array]:
    """Return the lines of a Smith chart, as complex numbers."""
    lines = [np.exp(1j * np.linspace(0, 2 * np.pi, 181))]
    reach = np.concatenate((-np.logspace(3, -3, 160), [0], np.logspace(-3, 3, 160)))
    for resistance in (0.2, 0.5, 1, 2, 5):
        lines.append(_reflections(resistance + 1j * reach))
    for reactance in (0.2, 0.5, 1, 2, 5):
        for sign in (1, -1):
            lines.append(_reflections(np.logspace(-3, 3, 160) + sign * 1j * reactance))
    lines.append(np.array([-1, 1], complex))
    return lines


def _reflections(ratio: Array) -> Array:
    return np.asarray((ratio - 1) / (ratio + 1))


def polar_grid(radius: float) -> list[Array]:
    """Return circles and spokes up to a radius, as complex numbers."""
    turn = np.exp(1j * np.linspace(0, 2 * np.pi, 181))
    return [*(turn * radius * part / 4 for part in range(1, 5)), *(np.array([-1, 1]) * radius * np.exp(1j * np.pi * part / 6) for part in range(6))]


# --------------------------------------------------------------------------- #
# Logic converter
# --------------------------------------------------------------------------- #


def table_deck(lines: Sequence[str], inputs: Sequence[str], output: str, own: str, level: float, slot: float) -> list[str]:
    """Return a deck that puts every combination on some nets, one after the other.

    The first net changes slowest, as in a printed truth table.

    Raises:
        AnalysisError: if there are no inputs, or one is ground.
    """
    if not inputs:
        raise AnalysisError("connect at least one input")
    if GROUND_NET in inputs or len(set(inputs)) < len(inputs):
        raise AnalysisError("each input needs a net of its own, which is not ground")
    if not (slot > 0 and level > 0):
        raise AnalysisError("the time and the level must be positive")
    patterns = list(rows(len(inputs)))
    edge = slot / 1000
    sources = [f"R_{own}_L {output} 0 1g"]  # makes a digital output visible
    for index, net in enumerate(inputs):
        points = [f"0 {level * patterns[0][index]!r}"]
        for row in range(1, len(patterns)):
            if patterns[row][index] != patterns[row - 1][index]:
                points += [f"{row * slot!r} {level * patterns[row - 1][index]!r}", f"{row * slot + edge!r} {level * patterns[row][index]!r}"]
        sources.append(f"V_{own}_{index + 1} {net} 0 PWL({' '.join(points)})")
    stop = len(patterns) * slot
    return [*bare_circuit(lines), *sources, f".tran {slot / 20!r} {stop!r} 0 {slot / 10!r}", ".end"]


def read_table(t: Array, y: Array, count: int, slot: float, threshold: float) -> list[bool]:
    """Return the level at the end of each combination, when it has settled."""
    times = (np.arange(1 << count) + 0.95) * slot
    if len(t) == 0 or t[-1] < times[-1]:
        raise AnalysisError("the analysis was not completed")
    return [bool(value >= threshold) for value in np.interp(times, t, y)]
