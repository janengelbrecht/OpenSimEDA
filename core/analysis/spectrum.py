"""Fourier analysis of transient results."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.deck import AnalysisError

Array = NDArray[Any]
_MAX_POINTS = 1 << 20


def _cosine_sum(*terms: float) -> Callable[[int], Array]:
    def window(count: int) -> Array:
        phase = 2 * np.pi * np.arange(count) / count
        return np.asarray(sum((-1) ** k * a * np.cos(k * phase) for k, a in enumerate(terms)))

    return window


WINDOWS: dict[str, Callable[[int], Array]] = {
    "Hann": _cosine_sum(0.5, 0.5),
    "Blackman-Harris": _cosine_sum(0.35875, 0.48829, 0.14128, 0.01168),
    "Flat top": _cosine_sum(0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368),
    "Rectangular": _cosine_sum(1.0),
}
"""Window functions by name."""


def resample(t: Array, y: Array, count: int) -> tuple[float, Array]:
    """Return the spacing, and ``count`` evenly spaced samples of the interval."""
    spacing = (t[-1] - t[0]) / count
    return float(spacing), np.interp(t[0] + spacing * np.arange(count), t, y)


def spectrum(t: Array, y: Array, window: str = "Hann", count: int | None = None) -> tuple[Array, Array]:
    """Return frequencies and peak amplitudes of a real signal.

    A sine of amplitude 1 gives a peak of height 1, whatever the window.

    Raises:
        AnalysisError: if there is too little data.
    """
    if len(t) < 4 or not t[-1] > t[0]:
        raise AnalysisError("there is too little data for a spectrum")
    if count is None:
        count = min(1 << math.ceil(math.log2(len(t))), _MAX_POINTS)
    spacing, samples = resample(np.asarray(t, dtype=float), np.asarray(y, dtype=float), count)
    weights = WINDOWS[window](count)
    # Without this, the window would smear a DC level over the lowest frequencies.
    mean = samples.mean()
    amplitudes = np.abs(np.fft.rfft((samples - mean) * weights)) * 2 / weights.sum()
    amplitudes[0] = abs(mean)
    return np.fft.rfftfreq(count, spacing), amplitudes


@dataclass(frozen=True)
class Fourier:
    """Harmonics of a periodic signal.

    Attributes:
        fundamental: The frequency in Hz.
        mean: The DC part.
        amplitudes: Peak amplitudes, starting with the fundamental.
        phases: Phases in degrees, relative to a sine.
    """

    fundamental: float
    mean: float
    amplitudes: tuple[float, ...]
    phases: tuple[float, ...]

    @property
    def distortion(self) -> float:
        """Total harmonic distortion as a fraction of the fundamental."""
        if self.amplitudes[0] == 0:
            return math.nan
        return math.sqrt(sum(value**2 for value in self.amplitudes[1:])) / self.amplitudes[0]


def fourier(t: Array, y: Array, fundamental: float, harmonics: int = 9) -> Fourier:
    """Analyse the last whole period of a signal, as SPICE's ``.four`` does.

    Raises:
        AnalysisError: if the data is shorter than one period.
    """
    if not fundamental > 0:
        raise AnalysisError("the fundamental frequency must be positive")
    period = 1 / fundamental
    if len(t) < 4 or t[-1] - t[0] < period * (1 - 1e-9):
        raise AnalysisError(f"the simulation is shorter than one period of {fundamental:g} Hz")
    count = 4096
    times = t[-1] - period + period * np.arange(count) / count
    bins = np.fft.rfft(np.interp(times, t, np.asarray(y, dtype=float))) / count
    # Refer the phase to time zero rather than to the start of the window.
    order = np.arange(1, harmonics + 1)
    values = 2 * bins[order] * np.exp(-2j * np.pi * order * fundamental * times[0])
    phases = (np.degrees(np.angle(values)) + 90 + 180) % 360 - 180
    return Fourier(fundamental, float(bins[0].real), tuple(np.abs(values).tolist()), tuple(phases.tolist()))


@dataclass(frozen=True)
class Distortion:
    """What a distortion analyser shows.

    Attributes:
        frequency: The fundamental in Hz.
        harmonics: RMS values, starting with the fundamental.
        thd: Total harmonic distortion as a fraction of the fundamental.
        thd_noise: The same with noise and everything else but DC included.
        noise_floor: Typical RMS level of a bin that holds no harmonic.
    """

    frequency: float
    harmonics: tuple[float, ...]
    thd: float
    thd_noise: float
    noise_floor: float

    @property
    def sinad(self) -> float:
        """Ratio of the fundamental to everything else, in dB."""
        return -20 * math.log10(self.thd_noise) if self.thd_noise > 0 else math.inf


_LOBE_WIDTHS = {"Hann": 3, "Blackman-Harris": 5, "Flat top": 6, "Rectangular": 2}


def distortion(frequencies: Array, amplitudes: Array, window: str = "Hann", harmonics: int = 10) -> Distortion:
    """Analyse a spectrum from :func:`spectrum`; the highest peak is the fundamental.

    Raises:
        AnalysisError: if there is no signal, or less than a few periods of it.
    """
    lobe = _LOBE_WIDTHS[window]
    if len(frequencies) < 4 * lobe:
        raise AnalysisError("there is too little data")
    weights = WINDOWS[window](4096)
    # A peak spreads over several bins. Their powers add up to more than that of the sine, by this much.
    noise_width = 4096 * float(np.sum(weights**2)) / float(np.sum(weights)) ** 2
    powers = np.asarray(amplitudes, dtype=float) ** 2 / 2 / noise_width
    powers[: lobe + 1] = 0  # DC, removed before, and what is left of it
    peak = int(np.argmax(powers))
    if powers[peak] <= 1e-24 or peak < 2 * lobe:
        raise AnalysisError("there is no signal with several periods on display")
    # The peak lies between two bins. The centre of the power says where.
    near = np.arange(peak - lobe, min(peak + lobe + 1, len(powers)))
    centre = float(np.sum(near * powers[near]) / np.sum(powers[near]))
    free = np.ones(len(powers), dtype=bool)
    free[: lobe + 1] = False
    levels = []
    for order in range(1, harmonics + 1):
        middle = round(centre * order)
        if middle >= len(powers):
            break
        # The estimate gets less certain with the order, but the peak is near.
        bins = np.arange(max(middle - lobe - order // 4, 0), min(middle + lobe + order // 4 + 1, len(powers)))
        levels.append(math.sqrt(float(np.sum(powers[bins]))))
        free[bins] = False
    rest = float(np.sum(powers)) - levels[0] ** 2
    return Distortion(
        frequency=centre * float(frequencies[1]),
        harmonics=tuple(levels),
        thd=math.sqrt(sum(level**2 for level in levels[1:])) / levels[0],
        thd_noise=math.sqrt(max(rest, 0.0)) / levels[0],
        noise_floor=math.sqrt(float(np.median(powers[free])) * noise_width) if free.any() else 0.0,
    )
