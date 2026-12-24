"""Frequency response in the time domain, for circuits that switch: ``.fra``.

A small sine is put into the running circuit, one frequency at a time, and what
comes back is compared with it. The place is marked by an analyser, written as
in LTspice: ``@1 OUT FB`` breaks a feedback loop between those two nets, and
``@1 OUT 0 zm pp=0.1`` measures an impedance with a current.

First the circuit runs undisturbed until it has settled. That tells how fast it
switches, how large the voltages are, and when to begin.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset, TableDataset
from core.analysis.deck import AnalysisError
from core.analysis.scope import measure
from core.models import GROUND_NET, parse_spice_value
from core.probing import format_quantity
from core.spice_text import split_tokens

Array = NDArray[Any]

MARK = "*%fra "
"""Begins the comment in a netlist that describes an analyser."""

PROBE_MARK = "*%fraprobe "
_WAIT = 5e-3
_POINTS = 16
_STEPS = 50  # per period of the stimulus, at least
_STEPS_PER_PULSE = 100
_PERIODS = 5
_BOOST = 5  # how much larger the stimulus is at the low end
_SETTLING = 3
_PULSES = 100
_FLAGS = frozenset({"zm", "nobode", "loopgain"})
_KNOWN = frozenset("delay fstart fend oct dec pp0 pp pp1 f0 f1 tavgmin tsettle flist fcoarse enabled refnode intnode rpar nmax ac acmag acphase".split())
_UNUSED = ("refnode", "intnode", "flist", "fcoarse")


@dataclass(frozen=True)
class Timing:
    """The settings of ``.fra``."""

    start: float = 0.0
    largest_step: float = math.inf
    wait: float = _WAIT
    options: tuple[str, ...] = ()

    @property
    def settling(self) -> str:
        """The analysis in which the circuit is left alone."""
        step = min(self.wait / 5000, self.largest_step)
        return " ".join([".tran", repr(step), repr(self.start + self.wait), "0", repr(step), *self.options])


def parse_fra(line: str) -> Timing:
    """Parse ``.fra [Tstop=<longest time to settle>] [Tstart=] [dTmax=] [Tstep=] [uic]``.

    Raises:
        AnalysisError: if it is malformed.
    """
    values: dict[str, float] = {}
    options = []
    for word in split_tokens(line)[1:]:
        name, equals, text = word.partition("=")
        key = name.casefold()
        if not equals and key in ("uic", "startup"):
            options += ["uic"] if key == "uic" else []
        elif equals and key in ("tstart", "dtmax", "tstep", "tstop"):
            values[key] = _number(line, name, text)
        else:
            raise AnalysisError(f"{line.strip()}: {word!r} is not known; expected .fra [Tstop=<time>] [dTmax=<time>] [uic]")
    return Timing(values.get("tstart", 0.0), values.get("dtmax", math.inf), values.get("tstop", _WAIT), tuple(options))


def _number(where: str, name: str, text: str) -> float:
    try:
        value = parse_spice_value(text.strip("{}'"))
    except ValueError as exc:
        raise AnalysisError(f"{where.strip()}: {name}: {exc}") from exc
    if value < 0:
        raise AnalysisError(f"{where.strip()}: {name} cannot be negative")
    return value


@dataclass(frozen=True)
class Probe:
    """Measures the gain between two pairs of nets, as ``&1`` does in LTspice."""

    name: str
    nodes: tuple[str, str, str, str]
    is_loop_gain: bool = False


@dataclass(frozen=True)
class Analyser:
    """Where the stimulus goes in, and its settings.

    Attributes:
        name: What the user calls it, such as ``1``.
        element: The source in the netlist.
        output: The net on the low-impedance side, where the loop comes out.
        input: The net on the other side.
        is_impedance: Whether it is a current that measures an impedance.
        settings: The numbers that are given.
    """

    name: str
    element: str
    output: str
    input: str
    is_impedance: bool = False
    settings: Mapping[str, float] = field(default_factory=dict)
    probes: tuple[Probe, ...] = ()

    @property
    def count(self) -> int:
        """How many frequencies there are, which must be known in advance."""
        given = self.settings
        density = given.get("dec") or (given.get("oct", 0) / math.log10(2))
        if not density:
            return 1 if "fstart" in given and given.get("fstart") == given.get("fend") else _POINTS
        return max(1, math.floor(math.log10(given["fend"] / given["fstart"]) * density * (1 + 1e-9)) + 1)

    @property
    def nets(self) -> tuple[str, ...]:
        """All nets that are measured."""
        nets = (self.output, self.input, *(node for probe in self.probes for node in probe.nodes))
        return tuple(dict.fromkeys(net for net in nets if net != GROUND_NET))

    def describe(self) -> str:
        """Return its name for messages."""
        return f"analyser @{self.name}"


def find_analysers(marks: Sequence[str]) -> list[Analyser]:
    """Return the analysers of a circuit with their probes.

    Raises:
        AnalysisError: if a setting makes no sense.
    """
    probes: list[tuple[Probe, str]] = []
    for mark in marks:
        if mark.startswith(PROBE_MARK):
            name, *rest = mark[len(PROBE_MARK) :].lstrip("&").split()
            owner = next((word[4:].lstrip("@") for word in rest if word.casefold().startswith("fra=")), "")
            a, b, c, d = rest[:4]
            probes.append((Probe(name, (a, b, c, d), "loopgain" in map(str.casefold, rest[4:])), owner))
    analysers = [_analyser(mark) for mark in marks if mark.startswith(MARK)]
    analysers = [item for item in analysers if item.settings.get("enabled", 1) >= 0.5]
    alone = len(analysers) == 1
    found = []
    for item in analysers:
        own = tuple(probe for probe, owner in probes if (owner or (item.name if alone else probe.name)).casefold() == item.name.casefold())
        if not item.is_impedance and GROUND_NET in (item.output, item.input) and not own:
            raise AnalysisError(f"{item.describe()}: neither side of a loop can be ground; for an impedance, add zm")
        found.append(Analyser(item.name, item.element, item.output, item.input, item.is_impedance, item.settings, own))
    if not found:
        raise AnalysisError(".fra needs an analyser in the circuit: place a Frequency response analyser where the feedback loop is broken")
    return found


def _analyser(mark: str) -> Analyser:
    name, element, output, inside, *words = mark[len(MARK) :].lstrip("@").split()
    where = f"analyser @{name}"
    settings: dict[str, float] = {}
    flags = {word.casefold() for word in words if "=" not in word}
    for word in words:
        key, equals, text = word.partition("=")
        key = key.casefold()
        if equals and text and key in ("refnode", "intnode", "flist"):
            settings[key] = math.nan  # not a number, and not used
        elif equals and text:
            if key not in _KNOWN:
                raise AnalysisError(f"{where}: {key} is not a setting of it")
            settings[key] = _number(where, key, text)
    is_impedance = "zm" in flags
    start, stop = settings.get("fstart"), settings.get("fend")
    if 0 in (start, stop) or (start is not None and stop is not None and start > stop):
        raise AnalysisError(f"{where}: fstart must be above 0 and not above fend")
    if settings.get("dec") or settings.get("oct"):
        if start is None or stop is None:
            raise AnalysisError(f"{where}: with dec or oct, give both fstart and fend")
        if settings.get("dec") and settings.get("oct"):
            raise AnalysisError(f"{where}: give either dec or oct")
    if is_impedance and not (settings.get("pp") or settings.get("pp0")):
        raise AnalysisError(f"{where}: an impedance needs the size of the current, as in pp=0.1; a tenth of the load is a good choice")
    return Analyser(name, element, output, inside, is_impedance, settings)


# --------------------------------------------------------------------------- #
# The undisturbed circuit
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Rest:
    """What the circuit does when it is left alone.

    Attributes:
        time: When it has settled.
        switching: How often it switches per second; 0 if it does not.
        level: Typical voltage at the output of the loop.
        has_settled: Whether it was at rest before the time was up.
    """

    time: float
    switching: float
    level: float
    has_settled: bool = True


def at_rest(data: Dataset, analyser: Analyser) -> Rest:
    """Find out when a circuit has settled, and how fast it switches."""
    t = data.x(data.first, len(data))
    if len(t) < 3:
        raise AnalysisError("the circuit did not run long enough to be analysed")
    nets = [net for net in (analyser.output, analyser.input) if net != GROUND_NET]
    end, settled, switching, level = float(t[-1]), float(t[0]), 0.0, 0.0
    is_calm = True
    for net in nets:
        y = np.real(data.read(f"V({net})", data.first))
        late = t >= end - 0.3 * (end - t[0])
        reading = measure(t[late], y[late])
        size = max(abs(reading.mean), 1e-6)
        if reading.peak_to_peak > 1e-5 * size and math.isfinite(reading.frequency) and reading.frequency > 5 / (0.3 * (end - t[0])):
            switching = max(switching, reading.frequency)
        level = level or abs(reading.mean)
        # The average of each part of the time shows how it settles, whatever the ripple.
        edges = np.linspace(t[0], end, 41)
        area = np.concatenate(([0.0], np.cumsum((y[1:] + y[:-1]) / 2 * np.diff(t))))
        averages = np.diff(np.interp(edges, t, area)) / np.diff(edges)
        ripple = reading.peak_to_peak if switching else 0.0
        moving = np.flatnonzero(np.abs(averages - averages[-1]) > 2e-3 * size + 0.1 * ripple)
        if len(moving):
            settled = max(settled, float(edges[moving[-1] + 1]))
            is_calm = is_calm and moving[-1] < 34
    return Rest(settled, switching, level, is_calm)


# --------------------------------------------------------------------------- #
# The runs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Tone:
    """One run with a stimulus.

    Attributes:
        begin: When the stimulus starts.
        start: When the measurement starts.
        stop: When it ends, a whole number of periods later.
    """

    frequency: float
    amplitude: float
    begin: float
    start: float
    stop: float
    step: float

    def deck(self, lines: Sequence[str], analyser: Analyser, timing: Timing) -> tuple[list[str], str]:
        """Return the circuit with the stimulus, and the analysis to run."""
        found = []
        for line in lines:
            if line.split(None, 1)[:1] and line.split(None, 1)[0].casefold() == analyser.element.casefold():
                name, first, second = line.split()[:3]
                line = f"{name} {first} {second} DC 0 SIN(0 {self.amplitude!r} {self.frequency!r} {self.begin!r})"
            found.append(line)
        step = min(self.step, timing.largest_step)
        return found, " ".join([".tran", *(repr(value) for value in (step, self.stop, self.start, step)), *timing.options])


def _size(analyser: Analyser, rest: Rest, first: float, last: float) -> Callable[[float], float]:
    """Return the size of the stimulus from peak to peak, as a function of the frequency.

    Where the loop gain is large, little is left at its input, so there the
    stimulus is larger. As in LTspice, that can be set with ``pp0`` up to the
    frequency ``f0``, and ``pp1`` from ``f1`` on.
    """
    given = analyser.settings
    if constant := given.get("pp"):
        return lambda _frequency: constant
    usual = 2 * min(max(0.005 * rest.level, 2e-3), 1.0)
    high = given.get("pp1") or given.get("pp0") or usual
    low = given.get("pp0") or (_BOOST * high if not analyser.is_impedance and "pp1" not in given else high)
    begin, end = given.get("f0") or first, given.get("f1") or math.sqrt(first * last)
    if not begin < end:
        return lambda frequency: low if frequency < end else high

    def size(frequency: float) -> float:
        part = min(max(math.log(frequency / begin) / math.log(end / begin), 0.0), 1.0)
        return float(low * (high / low) ** part)

    return size


def tones(analyser: Analyser, rest: Rest, timing: Timing) -> list[Tone]:
    """Choose frequencies, amplitude and times. There are always ``analyser.count`` of them."""
    given, switching = analyser.settings, rest.switching
    if switching:
        low, high = (switching / 1000, 10 * switching) if analyser.is_impedance else (min(max(switching / 1000, 1e3), switching / 20), 0.43 * switching)
    else:
        low, high = 10.0, 1e6
    first, last = given.get("fstart", low), given.get("fend", high)
    if first > last:
        first, last = (first, first * 100) if "fstart" in given else (last / 100, last)
    density = given.get("dec") or (given.get("oct", 0) / math.log10(2))
    if density:
        frequencies = [first * 10 ** (index / density) for index in range(analyser.count)]
    else:
        frequencies = list(np.geomspace(first, last, analyser.count))
    size = _size(analyser, rest, first, last)
    begin = max(given.get("delay", rest.time), timing.start)
    slowest = _SETTLING / math.sqrt(first * last)
    found = []
    for frequency in map(float, frequencies):
        begins = begin + given.get("tsettle", max(_SETTLING / frequency, slowest))
        shortest = given.get("tavgmin", _PULSES / switching if switching else 0.0)
        periods = max(_PERIODS, math.ceil(shortest * frequency))
        step = 1 / (_STEPS * frequency)
        if switching:
            step = min(step, 1 / (_STEPS_PER_PULSE * switching))
        found.append(Tone(frequency, size(frequency) / 2, begin, begins, begins + periods / frequency, step))
    return found


def phasor(t: Array, y: Array, frequency: float) -> complex:
    """Return amplitude and phase of a signal at one frequency.

    A Hann window keeps out the ripple, whose frequency has nothing to do with
    the stimulus, and what is left of the start.
    """
    span = t[-1] - t[0]
    window = 1 - np.cos(2 * np.pi * (t - t[0]) / span)
    y = y - np.trapezoid(window * y, t) / span
    return complex(2 * np.trapezoid(window * y * np.exp(-2j * np.pi * frequency * t), t) / span)


def response(data: Dataset, analyser: Analyser, tone: Tone) -> dict[str, complex]:
    """Return the amplitudes of a run with a stimulus, and what is wanted: ``gain`` or ``impedance``."""
    frequency = tone.frequency
    t = data.x(data.first, len(data))
    if len(t) < 3:
        raise AnalysisError(f"{format_quantity(frequency, 'Hz')}: there are no results")
    found = {net: phasor(t, np.real(data.read(f"V({net})", data.first)), frequency) for net in analyser.nets}
    values = {**found, GROUND_NET: 0j}
    output, source = values[analyser.output], values[analyser.input]
    result: dict[str, complex] = {}
    if analyser.is_impedance:
        # The current is a sine that starts late, whose phasor in this notation is amplitude/j.
        current = tone.amplitude * -1j * np.exp(-2j * np.pi * frequency * tone.begin)
        result["impedance"] = complex((output - source) / current)
    elif GROUND_NET not in (analyser.output, analyser.input):
        result["gain"] = _ratio(output, source)
    for probe in analyser.probes:
        a, b, c, d = (values[node] for node in probe.nodes)
        result[f"probe_{probe.name}"] = _ratio(a - b, c - d)
        if probe.is_loop_gain or "gain" not in result and len(analyser.probes) == 1:
            result["gain"] = result[f"probe_{probe.name}"]
    return result | {f"V({net})": value for net, value in found.items()}


def _ratio(above: complex, below: complex) -> complex:
    return above / below if abs(below) > 1e-18 else complex(math.nan, math.nan)


# --------------------------------------------------------------------------- #
# Stability
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Margins:
    """How far a loop is from oscillating; NaN if that cannot be seen."""

    crossover: float = math.nan
    phase: float = math.nan
    gain: float = math.nan
    gain_at: float = math.nan


def margins(frequency: Array, gain: Array) -> Margins:
    """Return the margins of a loop from V(out)/V(in) at the place where it is broken.

    The loop turns the signal around, so a phase of 0 is where it would oscillate.
    """
    known = np.isfinite(gain)
    f, g = np.log10(np.asarray(frequency)[known]), np.asarray(gain)[known]
    if len(f) < 2:
        return Margins()
    level, phase = 20 * np.log10(np.maximum(np.abs(g), 1e-30)), np.degrees(np.unwrap(np.angle(g)))
    crossover = angle = depth = depth_at = math.nan
    falls = np.flatnonzero((level[:-1] >= 0) & (level[1:] < 0))
    if len(falls):
        index = falls[-1]
        part = level[index] / (level[index] - level[index + 1])
        place = f[index] + part * (f[index + 1] - f[index])
        crossover = 10**place
        angle = (phase[index] + part * (phase[index + 1] - phase[index]) + 180) % 360 - 180
        phase = phase + round((angle - np.interp(place, f, phase)) / 360) * 360
        turns = np.flatnonzero((phase[:-1] > 0) & (phase[1:] <= 0) & (f[1:] > place))
        if len(turns):
            index = turns[0]
            part = phase[index] / (phase[index] - phase[index + 1])
            depth = -(level[index] + part * (level[index + 1] - level[index]))
            depth_at = 10 ** (f[index] + part * (f[index + 1] - f[index]))
    return Margins(float(crossover), float(angle), float(depth), float(depth_at))


def describe_margins(found: Margins) -> str:
    """Return the margins in words."""
    if math.isnan(found.crossover):
        return "the loop gain does not cross 0 dB in this range, so there is no phase margin"
    text = f"the loop gain is 0 dB at {format_quantity(found.crossover, 'Hz')}, phase margin {found.phase:.1f}\u00b0"
    if not math.isnan(found.gain):
        text += f", gain margin {found.gain:.1f} dB at {format_quantity(found.gain_at, 'Hz')}"
    return text


# --------------------------------------------------------------------------- #
# The result
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FrequencyResponse:
    """What an analyser has found.

    Attributes:
        step: Values of what was varied, by name.
        columns: Complex results by name, at each frequency.
        remarks: What the user should know about their accuracy.
    """

    analyser: Analyser
    step: Mapping[str, float]
    rest: Rest
    frequency: Array
    columns: Mapping[str, Array]
    remarks: tuple[str, ...] = ()

    @property
    def margins(self) -> Margins:
        """How stable the loop is."""
        gain = self.columns.get("gain")
        return Margins() if gain is None else margins(self.frequency, gain)

    def describe(self) -> list[str]:
        """Return the result in words."""
        name = self.analyser.describe()
        lines = [f"{name}: the circuit switches at {format_quantity(self.rest.switching, 'Hz')}"] if self.rest.switching else []
        if "gain" in self.columns:
            lines.append(f"{name}: {describe_margins(self.margins)}")
        if "impedance" in self.columns:
            size = np.abs(self.columns["impedance"])
            if np.isfinite(size).any():
                index = int(np.nanargmax(size))
                where = format_quantity(float(self.frequency[index]), "Hz")
                lines.append(f"{name}: the impedance is at most {format_quantity(float(size[index]), 'Ω')}, at {where}")
        return lines

    def table(self) -> TableDataset:
        """Return it as something that can be plotted."""
        table = TableDataset(group(self.analyser), "frequency", self.frequency.tolist(), {name: values.tolist() for name, values in self.columns.items()})
        table.step = dict(self.step)
        table.nominal = not self.step
        return table


def group(analyser: Analyser) -> str:
    """Return what its results are listed under."""
    return f"Frequency response @{analyser.name}"


def collect(analyser: Analyser, step: Mapping[str, float], rest: Rest, runs: Sequence[tuple[Tone, Dataset | None]]) -> FrequencyResponse:
    """Put the runs with a stimulus together. A frequency whose run failed is left out."""
    frequency, columns, failed = [], dict[str, list[complex]](), 0
    for tone, data in runs:
        try:
            values = response(data, analyser, tone) if data is not None else {}
        except (AnalysisError, KeyError):
            values = {}
        if not values:
            failed += 1
            continue
        frequency.append(tone.frequency)
        for name, value in values.items():
            columns.setdefault(name, []).append(value)
    if not frequency:
        raise AnalysisError(f"{analyser.describe()}: none of the runs gave a result")
    remarks = []
    if failed:
        remarks.append(f"{analyser.describe()}: {failed} of {len(runs)} frequencies failed, and are left out")
    if not rest.has_settled:
        remarks.append(f"{analyser.describe()}: the circuit had not settled when the analysis began; give it more time with Tstop, as in .fra Tstop=20m")
    if ignored := [name for name in _UNUSED if name in analyser.settings]:
        remarks.append(f"{analyser.describe()}: {', '.join(ignored)} has no effect here")
    return FrequencyResponse(analyser, dict(step), rest, np.array(frequency), {name: np.array(values) for name, values in columns.items()}, tuple(remarks))
