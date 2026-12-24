"""Frequency response between two nets, for the Bode plotter."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.deck import AnalysisError
from core.engine.session import ANALYSES
from core.models import GROUND_NET

Array = NDArray[Any]

_AC_RE = re.compile(r"\s+ac(\s+(?!sin|pulse|exp|sffm|am\b|pwl|dc\b)[-+.\w]+){0,2}", re.IGNORECASE)
_WAVE_RE = re.compile(r"\b(sin|sine|pulse|exp|sffm|am|pwl)\s*\(", re.IGNORECASE)
_DROPPED = ANALYSES | frozenset(".wave .step .four .meas .measure .print .plot .mc .wc .save".split())


@dataclass(frozen=True)
class Response:
    """A frequency response."""

    frequency: Array
    gain: Array  # complex

    @property
    def decibels(self) -> Array:
        """The magnitude in dB."""
        return np.asarray(20 * np.log10(np.maximum(np.abs(self.gain), 1e-30)))

    @property
    def phase(self) -> Array:
        """The phase in degrees, without jumps of a full turn."""
        return np.degrees(np.unwrap(np.angle(self.gain)))

    @classmethod
    def of(cls, frequency: Array, output: Array, reference: Array) -> Response:
        """Divide the output by the input."""
        weak = np.abs(reference) < 1e-15
        if weak.all():
            raise AnalysisError("there is no signal at the input of the Bode plotter")
        return cls(np.real(frequency), np.where(weak, np.nan, output / np.where(weak, 1, reference)))

    def cutoffs(self) -> list[float]:
        """Return the frequencies where the gain is 3 dB below its maximum."""
        level = self.decibels - (np.nanmax(self.decibels) - 20 * np.log10(np.sqrt(2)))
        logs = np.log10(self.frequency)
        changes = np.flatnonzero((level[1:] >= 0) != (level[:-1] >= 0))
        return [float(10 ** np.interp(0, *_ascending(level[i : i + 2], logs[i : i + 2]))) for i in changes]

    def at(self, frequency: float) -> tuple[float, float]:
        """Return gain in dB and phase in degrees at a frequency."""
        place = np.log10(frequency)
        logs = np.log10(self.frequency)
        return float(np.interp(place, logs, self.decibels)), float(np.interp(place, logs, self.phase))


def _ascending(x: Array, y: Array) -> tuple[Array, Array]:
    return (x, y) if x[1] >= x[0] else (x[::-1], y[::-1])


def bare_circuit(lines: Sequence[str]) -> list[str]:
    """Return a complete deck without its analyses, commands and ``.end``."""
    kept, dropping, in_control = [lines[0]], False, False
    for line in lines[1:]:
        words = line.split()
        card = words[0].lower() if words else ""
        if card == ".end":
            break
        in_control = in_control or card == ".control"
        if not card.startswith("+"):
            dropping = card in _DROPPED
        if not (dropping or in_control):
            kept.append(line)
        if card == ".endc":
            in_control = False
    return kept


def bode_deck(lines: Sequence[str], input_net: str, start: float, stop: float, points: int = 50) -> list[str]:
    """Return a deck that sweeps the frequency of one source.

    The source is the one at the input of the plotter. If there is none, it is
    the one with an AC value or else a waveform, as when the input is further
    into the circuit. All other sources are silent.

    Raises:
        AnalysisError: if the range is not valid, or there is no such source.
    """
    if not 0 < start < stop:
        raise AnalysisError("the start frequency must be positive and below the stop frequency")
    if points < 1:
        raise AnalysisError("at least one point per decade is needed")
    kept, depth = bare_circuit(lines), 0
    sources: list[int] = []
    for index, line in enumerate(kept[1:], start=1):
        words = line.split()
        card = words[0].lower() if words else ""
        depth += (card == ".subckt") - (card == ".ends")
        if depth == 0 and card[:1] in ("v", "i") and len(words) > 2:
            sources.append(index)
    chosen = _choose(kept, sources, input_net)
    for index in sources:
        kept[index] = silent(kept[index])
        if index == chosen:
            name, first, second, *rest = kept[index].split(maxsplit=3)
            kept[index] = " ".join((name, first, second, "AC 1", *rest))
    return [*kept, f".ac dec {points} {start!r} {stop!r}", ".end"]


def without_stimuli(lines: Sequence[str]) -> list[str]:
    """Return a circuit whose sources have no AC value. The first line is the title."""
    return [*lines[:1], *(silent(line) if line and line[0] in "vViI" else line for line in lines[1:])]


def silent(line: str) -> str:
    """Return a source without its AC value."""
    name, first, second, *rest = line.split(maxsplit=3)
    return " ".join((name, first, second, _AC_RE.sub("", f" {rest[0]}").strip() if rest else "")).rstrip()


def _choose(lines: Sequence[str], sources: Sequence[int], input_net: str) -> int:
    def touches(index: int) -> bool:
        return input_net.casefold() in (word.casefold() for word in lines[index].split()[1:3])

    def drives(index: int) -> bool:
        return _AC_RE.search(lines[index]) is not None or _WAVE_RE.search(lines[index]) is not None

    has_ac = [index for index in sources if _AC_RE.search(lines[index])]
    at_input = [index for index in sources if touches(index)] if input_net != GROUND_NET else []
    for candidates in ([i for i in at_input if drives(i)], at_input, has_ac, [i for i in sources if drives(i)], sources):
        if candidates:
            return candidates[0]
    raise AnalysisError("the circuit has no source that can drive the input of the Bode plotter")
