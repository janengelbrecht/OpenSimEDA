"""The directive ``.wave``, which writes signals to a sound file. Full scale is 1 V."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset
from core.analysis.deck import AnalysisError
from core.analysis.expression import Expression, ExpressionError, parse_expression
from core.models import parse_spice_value
from core.sound import is_ours, write_wav

Array = NDArray[Any]

_MOST_SAMPLES = 50_000_000


@dataclass(frozen=True)
class WaveRequest:
    """A ``.wave`` directive."""

    name: str
    bits: int
    rate: int
    signals: tuple[Expression, ...]

    def write(self, data: Dataset, folder: Path | None, run: int = 0) -> str:
        """Write the file for the results of a transient analysis; returns what to tell the user.

        It is only written in the folder of the project, and never over a file
        that is not from this program: a circuit from someone else must not be
        able to do harm.

        Args:
            run: Number of the run in a series, which then becomes part of the name.
        """
        if folder is None:
            raise AnalysisError(f"{self.name} was not written: save the project first, as the file belongs in its folder")
        path = folder / f"{Path(self.name).stem}{f'_{run}' if run else ''}.wav"
        first, stop = data.first, len(data)
        if stop - first < 2:
            raise AnalysisError(f"{self.name} was not written: there are no results")
        t = data.x(first, stop)
        count = math.floor((t[-1] - t[0]) * self.rate * (1 + 1e-12)) + 1
        if count * len(self.signals) > _MOST_SAMPLES:
            raise AnalysisError(f"{self.name} was not written: it would have {count} samples")
        times = t[0] + np.arange(count) / self.rate
        try:
            columns = [np.interp(times, t, np.real(item.evaluate(data, first, stop))) for item in self.signals]
        except ExpressionError as exc:
            raise AnalysisError(f"{self.name} was not written: {exc}") from exc
        try:
            if path.exists() and not is_ours(path):
                raise AnalysisError(f"{path.name} was not written: there is already a file of that name that is not from this program")
            write_wav(path, self.rate, self.bits, columns)
        except OSError as exc:
            raise AnalysisError(f"{path.name} was not written: {exc.strerror or exc}") from exc
        text = f"Wrote {path}: {(count - 1) / self.rate:.4g} s of sound"
        peak = max(float(np.abs(column).max()) for column in columns)
        return f"{text}. It is cut off at 1 V, but the signal reaches {peak:.3g} V" if peak > 1.0001 else text


_INFIX_RE = re.compile(r"^(\d+)([kK])(\d+)$")  # as in 44k1
_WORD_RE = re.compile(r"\"([^\"]*)\"|(\S+\([^()]*\)|\S+)")


def parse_wave(line: str) -> WaveRequest:
    """Parse ``.wave <file> <bits> <samples per second> V(out) [V(other) ...]``.

    Raises:
        AnalysisError: if it is malformed.
    """
    line = line.partition(";")[0]
    words = [match[1] or match[2] for match in _WORD_RE.finditer(line)][1:]
    form = "expected .wave <file> <bits> <samples per second> <signal>, as in .wave out.wav 16 44.1k V(out)"
    if len(words) < 4:
        raise AnalysisError(f"{line.strip()}: {form}")
    try:
        bits, rate = round(parse_spice_value(words[1])), round(parse_spice_value(_INFIX_RE.sub(r"\1.\3\2", words[2])))
        signals = tuple(parse_expression(word) for word in words[3:])
    except (ValueError, ExpressionError) as exc:
        raise AnalysisError(f"{line.strip()}: {exc}; {form}") from exc
    if not 1 <= bits <= 32 or not 1 <= rate < 1 << 32:
        raise AnalysisError(f"{line.strip()}: a sample has 1 to 32 bits, and there is at least one per second")
    name = words[0].replace("\\", "/").rsplit("/", 1)[-1]
    if not re.sub(r"[.\s]", "", name) or re.search(r'[<>:"|?*\x00-\x1f]', name):
        raise AnalysisError(f"{line.strip()}: {words[0]!r} is not a file name")
    return WaveRequest(name, bits, rate, signals)
