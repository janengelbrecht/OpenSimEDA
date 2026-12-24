"""What an oscilloscope and a multimeter do with a signal: trigger and measure."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.measure import crossings

Array = NDArray[Any]

COUPLINGS = ("DC", "AC", "GND")
_NOISE = 1e-9
"""Relative swing below which a signal counts as constant."""


@dataclass(frozen=True)
class Trigger:
    """When a sweep starts.

    Attributes:
        level: The voltage to cross.
        slope: ``rise``, ``fall`` or ``either``. For pulses, ``rise`` means
            those above the level, and ``fall`` those below.
        width: If given, only pulses compared with this duration count; the
            trigger comes when they end.
        is_longer: Whether pulses must be longer than ``width``, or shorter.
        hysteresis: How far the signal must go past the level and back.
    """

    level: float = 0.0
    slope: str = "rise"
    width: float | None = None
    is_longer: bool = True
    hysteresis: float = 0.0

    def times(self, t: Array, y: Array) -> Array:
        """Return the times of all triggers, in order."""
        rises, falls = edges(t, y - self.level, self.hysteresis)
        if self.width is None:
            if self.slope == "either":
                return np.sort(np.concatenate((rises, falls)))
            return falls if self.slope == "fall" else rises
        found = [_pulse_ends(a, b, self.width, self.is_longer) for a, b, slope in
                 ((rises, falls, "rise"), (falls, rises, "fall")) if self.slope in (slope, "either")]  # fmt: skip
        return np.sort(np.concatenate(found))

    def latest(self, t: Array, y: Array, before: float, after: float, since: float = -math.inf) -> float | None:
        """Return the last trigger with enough data around it, if any.

        Args:
            before: Time on display to the left of the trigger.
            after: Time on display to the right of it.
            since: Triggers before this time do not count.
        """
        if len(t) < 2:
            return None
        found = self.times(t, y)
        slack = 1e-9 * (before + after)
        found = found[(found - before >= t[0] - slack) & (found + after <= t[-1] + slack) & (found >= since)]
        return float(found[-1]) if len(found) else None

    def first(self, t: Array, y: Array, before: float, after: float, since: float) -> float | None:
        """Return the first trigger after a moment, for a single sweep."""
        if len(t) < 2:
            return None
        found = self.times(t, y)
        found = found[(found >= since) & (found - before >= t[0]) & (found + after <= t[-1])]
        return float(found[0]) if len(found) else None


def _pulse_ends(starts: Array, ends: Array, width: float, is_longer: bool) -> Array:
    following = np.searchsorted(ends, starts, side="right")
    complete = following < len(ends)
    finished, lengths = ends[following[complete]], ends[following[complete]] - starts[complete]
    return np.asarray(finished[lengths > width if is_longer else lengths < width])


def edges(t: Array, y: Array, hysteresis: float = 0.0) -> tuple[Array, Array]:
    """Return when a signal rises through zero, and when it falls.

    With hysteresis, a change only counts once the signal is half of it past
    zero, so noise around zero gives no extra edges.
    """
    if len(t) < 2:
        return np.empty(0), np.empty(0)
    if hysteresis <= 0:
        return crossings(t, y, "rise"), crossings(t, y, "fall")
    state = np.where(y >= hysteresis / 2, 1, np.where(y <= -hysteresis / 2, -1, 0))
    known = np.flatnonzero(state)
    if len(known) == 0:
        return np.empty(0), np.empty(0)
    changes = np.flatnonzero(np.diff(state[known]) != 0) + 1
    result = []
    for direction, edge in ((1, "rise"), (-1, "fall")):
        reached = known[changes[state[known[changes]] == direction]]
        times = crossings(t, y, edge)
        # The edge is where zero was last crossed before the change was certain.
        result.append(times[np.searchsorted(times, t[reached], side="right") - 1] if len(times) else times)
    return result[0], result[1]


@dataclass(frozen=True)
class Reading:
    """Automatic measurements; what cannot be determined is NaN."""

    maximum: float = math.nan
    minimum: float = math.nan
    mean: float = math.nan
    rms: float = math.nan
    ac_rms: float = math.nan
    frequency: float = math.nan
    duty: float = math.nan
    rise_time: float = math.nan

    @property
    def peak_to_peak(self) -> float:
        """The difference between the extremes."""
        return self.maximum - self.minimum


def measure(t: Array, y: Array) -> Reading:
    """Measure a signal, over whole periods if it is periodic."""
    if len(t) == 0:
        return Reading()
    high, low = float(y.max()), float(y.min())
    swing = high - low
    if len(t) < 3 or swing <= _NOISE * max(abs(high), abs(low), _NOISE):
        value = _mean(t, y)
        return Reading(high, low, value, math.sqrt(max(_mean(t, y * y), 0)), 0.0)
    rises, falls = edges(t, y - (high + low) / 2, 0.2 * swing)
    frequency = duty = math.nan
    if len(rises) >= 2:
        frequency = (len(rises) - 1) / float(rises[-1] - rises[0])
        inside = falls[(falls > rises[0]) & (falls < rises[-1])]
        if len(inside) == len(rises) - 1:
            duty = float(np.sum(inside - rises[:-1])) / float(rises[-1] - rises[0])
        t, y = cut(t, y, float(rises[0]), float(rises[-1]))
    mean = _mean(t, y)
    # The mean is taken out first: a small ripple would drown in the squares.
    ac_square = max(_mean(t, (y - mean) ** 2), 0.0)
    return Reading(high, low, mean, math.sqrt(ac_square + mean**2), math.sqrt(ac_square), frequency, duty,
                   _rise_time(t, y, low, swing))  # fmt: skip


def cut(t: Array, y: Array, start: float, stop: float) -> tuple[Array, Array]:
    """Return the part of a signal between two times, with exact ends."""
    inside = slice(int(np.searchsorted(t, start, side="right")), int(np.searchsorted(t, stop, side="left")))
    times = np.concatenate(([start], t[inside], [stop]))
    return times, np.concatenate(([np.interp(start, t, y)], y[inside], [np.interp(stop, t, y)]))


def _mean(t: Array, y: Array) -> float:
    if len(t) < 2 or not t[-1] > t[0]:
        return float(y[-1])
    return float(np.sum((y[1:] + y[:-1]) / 2 * np.diff(t)) / (t[-1] - t[0]))


def _rise_time(t: Array, y: Array, low: float, swing: float) -> float:
    starts = crossings(t, y - (low + 0.1 * swing), "rise")
    ends = crossings(t, y - (low + 0.9 * swing), "rise")
    if len(ends) == 0:
        return math.nan
    index = int(np.searchsorted(starts, ends[-1])) - 1
    return float(ends[-1] - starts[index]) if index >= 0 else math.nan


def coupled(t: Array, y: Array, coupling: str) -> Array:
    """Return a signal as it is behind the input switch of an instrument."""
    if coupling == "GND":
        return np.zeros_like(y)
    return y - measure(t, y).mean if coupling == "AC" and len(y) else y


def decibels(value: float, reference: float = 1.0) -> float:
    """Return a voltage ratio in dB."""
    return 20 * math.log10(abs(value) / reference) if value else -math.inf


@dataclass(frozen=True)
class Power:
    """What a wattmeter measures; what cannot be determined is NaN.

    Attributes:
        active: Average of voltage times current, in watts.
        voltage: RMS value.
        current: RMS value.
        frequency: Of the voltage, or of the current if the voltage does not change.
        is_leading: Whether the current comes before the voltage, as in a capacitor.
    """

    active: float = math.nan
    voltage: float = math.nan
    current: float = math.nan
    frequency: float = math.nan
    is_leading: bool = False

    @property
    def apparent(self) -> float:
        """Product of the RMS values, in volt-amperes."""
        return self.voltage * self.current

    @property
    def factor(self) -> float:
        """The power factor. For sines it is the cosine of the phase angle."""
        return self.active / self.apparent if self.apparent > 0 else math.nan

    @property
    def reactive(self) -> float:
        """The part of the apparent power that comes back, in var; negative if the current is leading."""
        size = math.sqrt(max(self.apparent**2 - self.active**2, 0.0))
        return -size if self.is_leading else size


def power(t: Array, v: Array, i: Array) -> Power:
    """Measure voltage, current and power over whole periods."""
    if len(t) < 2:
        return Power()
    frequency = math.nan
    for y in (v, i):
        high, low = float(y.max()), float(y.min())
        if high - low <= 1e-6 * max(abs(high), abs(low), 1e-12):
            continue
        rises, _ = edges(t, y - (high + low) / 2, 0.2 * (high - low))
        if len(rises) >= 2:
            frequency = (len(rises) - 1) / float(rises[-1] - rises[0])
            (_, i), (t, v) = cut(t, i, float(rises[0]), float(rises[-1])), cut(t, v, float(rises[0]), float(rises[-1]))
            break
    is_leading = False
    if not math.isnan(frequency):
        turn = np.exp(-2j * np.pi * frequency * (t - t[0]))
        voltage, current = np.trapezoid((v - v.mean()) * turn, t), np.trapezoid((i - i.mean()) * turn, t)
        is_leading = bool(np.imag(current * np.conj(voltage)) > 0)
    # The product of two straight lines is a parabola, for which Simpson's rule is exact.
    return Power(_product_mean(t, v, i), math.sqrt(max(_product_mean(t, v, v), 0)), math.sqrt(max(_product_mean(t, i, i), 0)), frequency, is_leading)


def _product_mean(t: Array, a: Array, b: Array) -> float:
    middle = (a[1:] + a[:-1]) * (b[1:] + b[:-1])
    return float(np.sum((a[1:] * b[1:] + a[:-1] * b[:-1] + middle) / 6 * np.diff(t)) / (t[-1] - t[0]))


@dataclass(frozen=True)
class Count:
    """What a frequency counter measures; what cannot be determined is NaN.

    Attributes:
        width: Average time above the trigger level.
        periods: How many periods it is the average of.
        jitter: Standard deviation of the period.
    """

    frequency: float = math.nan
    width: float = math.nan
    periods: int = 0
    jitter: float = math.nan

    @property
    def period(self) -> float:
        """Average time between two rising edges."""
        return 1 / self.frequency

    @property
    def duty(self) -> float:
        """The part of the time that the signal is above the level."""
        return self.width * self.frequency


def count(t: Array, y: Array, level: float, hysteresis: float) -> Count:
    """Count periods. Noise that is smaller than the hysteresis gives no extra ones."""
    rises, falls = edges(t, y - level, hysteresis)
    if len(rises) < 2:
        return Count()
    lengths = np.diff(rises)
    frequency = len(lengths) / float(rises[-1] - rises[0])
    following = np.searchsorted(falls, rises[:-1], side="right")
    known = following < len(falls)
    widths = falls[following[known]] - rises[:-1][known]
    jitter = float(np.std(lengths)) if len(lengths) > 1 else math.nan
    return Count(frequency, float(np.mean(widths)) if len(widths) else math.nan, len(lengths), jitter)


# --------------------------------------------------------------------------- #
# Logic
# --------------------------------------------------------------------------- #


def logic_steps(t: Array, y: Array, threshold: float) -> tuple[Array, Array]:
    """Return a signal as steps between 0 and 1, ready to be drawn."""
    if len(t) == 0:
        return t, y
    times = crossings(t, y - threshold)
    first = float(y[0] >= threshold)
    levels = (first + np.arange(len(times) + 1)) % 2
    x = np.concatenate(([t[0]], np.repeat(times, 2), [t[-1]]))
    return x, np.repeat(levels, 2)


LOGIC_FAMILIES = {"TTL": (0.8, 2.0), "CMOS 5 V": (1.5, 3.5), "CMOS 3.3 V": (0.99, 2.31), "CMOS 1.8 V": (0.63, 1.17)}
"""Highest voltage of a zero and lowest voltage of a one, at the inputs of each kind of logic."""


def logic_levels(t: Array, y: Array, low: float, high: float) -> tuple[Array, Array]:
    """Return a signal as steps: 0 below ``low``, 1 from ``high`` on, and a half in between."""
    if low == high or len(t) == 0:
        return logic_steps(t, y, high)
    times, steps = [], []
    for limit in (low, high):
        found = crossings(t, y - limit)
        times.append(found)
        steps.append((0.5 - float(y[0] >= limit)) * (-1.0) ** np.arange(len(found)))
    places = np.concatenate(times)
    order = np.argsort(places, kind="stable")
    start = 0.5 * (float(y[0] >= low) + float(y[0] >= high))
    levels = start + np.concatenate(([0.0], np.cumsum(np.concatenate(steps)[order])))
    return np.concatenate(([t[0]], np.repeat(places[order], 2), [t[-1]])), np.repeat(levels, 2)


def word_at(t: Array, signals: list[Array], threshold: float, time: float) -> int:
    """Return the number that some lines form at a moment; the first is bit 0."""
    if len(t) == 0:
        return 0
    row = max(0, int(np.searchsorted(t, time, side="right")) - 1)
    return sum((float(y[row]) >= threshold) << bit for bit, y in enumerate(signals))
