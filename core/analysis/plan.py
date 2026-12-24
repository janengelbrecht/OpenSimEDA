"""Turns the directives of a netlist into a series of simulation runs."""

from __future__ import annotations

import itertools
import math
import random
import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

from core.analysis.dataset import Dataset, SignalNames
from core.analysis.deck import (
    AnalysisError,
    Deck,
    add_ammeters,
    parse_deck,
    scale_element,
    set_element,
    set_model_parameter,
    set_parameter,
    set_temperature,
)
from core.analysis.expression import Expression, ExpressionError, parse_expression
from core.analysis.fra import Analyser, FrequencyResponse, Timing, at_rest, collect, find_analysers, group, parse_fra, tones
from core.analysis.measure import FourierRequest, Measurement, parse_fourier, parse_measurement
from core.analysis.wave import WaveRequest, parse_wave
from core.models import Netlist, Schematic, parse_spice_value

MAX_RUNS = 10_000
_MAX_CORNER_PARTS = 8
# ngspice delivers no data at all if device currents are saved in other analyses.
_WITH_CURRENTS = frozenset({".op", ".tran", ".dc"})
_WITH_AMMETERS = frozenset({".ac"})

Change = Callable[[list[str]], list[str]]


@dataclass(frozen=True)
class Job:
    """One run of one analysis.

    Attributes:
        lines: The complete deck.
        analysis: Its only analysis directive.
        step: What is varied, by name.
        save: Vectors for ``RunOptions.save``.
        replacements: See :class:`~core.analysis.dataset.Dataset`.
        nominal: Whether the circuit is simulated as drawn.
        keep: Vectors to record, if not all; see ``RunOptions.keep``.
    """

    lines: tuple[str, ...]
    analysis: str
    step: Mapping[str, float] = field(default_factory=dict)
    save: tuple[str, ...] = ()
    replacements: Mapping[str, tuple[str, int]] = field(default_factory=dict)
    nominal: bool = True
    keep: tuple[str, ...] | None = None


@dataclass(frozen=True)
class _Variation:
    step: Mapping[str, float]
    changes: tuple[Change, ...] = ()

    def apply(self, lines: list[str]) -> list[str]:
        for change in self.changes:
            lines = change(lines)
        return lines


_NOMINAL = _Variation({})


class AnalysisPlan:
    """The runs that a netlist asks for.

    Args:
        netlist: The generated netlist.
        currents: Vectors of the device currents to record.
        tolerances: Relative tolerances by element name, for ``.mc`` and ``.wc``.
        names: What the currents that ``.save`` asks for are called in ngspice.

    Raises:
        AnalysisError: if a directive is malformed.
    """

    def __init__(
        self,
        netlist: Netlist,
        currents: Iterable[str] = (),
        tolerances: Mapping[str, float] | None = None,
        names: SignalNames | None = None,
    ) -> None:
        self._title = netlist.title
        self._deck: Deck = parse_deck(netlist.body)
        self._currents = tuple(currents)
        self._keep = kept_vectors(self._deck, names or SignalNames()) if self._deck.saves else None
        if self._keep is not None:
            self._currents = tuple(name for name in self._currents if name.casefold() in self._keep)
        self._tolerances = {name: value for name, value in (tolerances or {}).items() if value}
        self.warnings = list(self._deck.warnings)
        self.is_default = not self._deck.analyses
        self.analyses: tuple[str, ...] = tuple(self._deck.analyses) or (".op",)
        for line in self._deck.analyses:
            check_sweep(line)
        self.measurements: tuple[Measurement, ...] = tuple(map(parse_measurement, self._deck.measures))
        self.fouriers: tuple[FourierRequest, ...] = tuple(map(parse_fourier, self._deck.fouriers))
        self.waves: tuple[WaveRequest, ...] = tuple(map(parse_wave, self._deck.waves))
        self._plain = tuple(line for line in self.analyses if line.split()[0].casefold() != ".fra")
        self._timings = [parse_fra(line) for line in self.analyses if line not in self._plain]
        self._analysers = find_analysers(self._deck.analysers) if self._timings else []
        self.responses: list[FrequencyResponse] = []
        """What the frequency response analysers have found so far."""
        self._steps = [parse_step(line) for line in self._deck.steps]
        self.target: Expression | None = None
        self._variations = self._make_variations()
        if self.target is not None and self._timings:
            raise AnalysisError("a .wc with a quantity cannot be used together with .fra")
        each = len(self._plain) + len(self._timings) * sum(1 + item.count for item in self._analysers)
        repeats = math.prod(len(values) for _, values in self._steps) * self._variation_count()
        self.count, self.is_series = each * repeats, repeats > 1
        if self.count > MAX_RUNS:
            raise AnalysisError(f"this would take {self.count} runs; the limit is {MAX_RUNS}")
        # Find mistakes now rather than in the middle of a series.
        for variation in self._stepped():
            variation.apply(list(self._deck.circuit))

    @property
    def is_statistical(self) -> bool:
        """Whether component tolerances are varied."""
        return bool(self._deck.monte_carlo or self._deck.worst_case)

    @property
    def groups(self) -> tuple[str, ...]:
        """What the results are listed under."""
        return (*self._plain, *(group(item) for item in self._analysers if self._timings))

    def runs(self) -> Generator[Job, Dataset | None, None]:
        """Yield the jobs one at a time.

        Send back the result of each, or None if it failed: worst-case analysis
        needs the first results to choose the last runs.
        """
        batches = self.batches()
        try:
            batch = next(batches)
            while True:
                results = []
                for job in batch:
                    results.append((yield job))
                batch = batches.send(results)
        except StopIteration:
            return

    def batches(self) -> Generator[Iterator[Job], Sequence[Dataset | None], None]:
        """Yield the jobs in groups that do not depend on each other.

        Send back the results of a group, in order, to get the next one.
        """
        if self.target is None:
            if self._plain:
                yield (
                    self._job(analysis, step, variation)
                    for analysis in self._plain for step in self._stepped() for variation in self._variations
                )  # fmt: skip
            for timing, step, variation in itertools.product(self._timings, self._stepped(), self._variations):
                for analyser in self._analysers:
                    yield from self._response_runs(analyser, timing, step, variation)
            return
        for analysis in self.analyses:
            for step in self._stepped():
                yield from self._worst_case_runs(analysis, step, self.target)

    # -- jobs ------------------------------------------------------------------------ #

    def _stepped(self) -> list[_Variation]:
        """Return every combination of the steps; the first one varies fastest."""
        combinations = itertools.product(*(values for _, values in reversed(self._steps)))
        names = [step for step, _ in reversed(self._steps)]
        result = []
        for combination in combinations:
            changes = tuple(step.changer(value) for step, value in zip(names, combination))
            result.append(_Variation({step.name: value for step, value in zip(names, combination)}, changes))
        return result

    def _job(self, analysis: str, step: _Variation, variation: _Variation) -> Job:
        kind = analysis.split()[0].lower()
        circuit = variation.apply(step.apply(list(self._deck.circuit)))
        save: tuple[str, ...] = ()
        replacements: dict[str, tuple[str, int]] = {}
        if kind in _WITH_CURRENTS:
            save = self._currents
        elif kind in _WITH_AMMETERS:
            circuit, replacements = add_ammeters(circuit, self._currents)
        lines = (self._title, *circuit, analysis, ".end")
        values = {**step.step, **variation.step}
        nominal = not step.changes and not variation.changes
        keep = self._keep
        if keep is not None:
            keep = (*keep, *(other for name, (other, _) in replacements.items() if name.casefold() in keep))
        return Job(lines, analysis, values, save, replacements, nominal, keep)

    def _response_runs(
        self, analyser: Analyser, timing: Timing, step: _Variation, variation: _Variation
    ) -> Generator[Iterator[Job], Sequence[Dataset | None], None]:
        """Let the circuit settle, and then disturb it with one frequency at a time."""
        circuit = variation.apply(step.apply(list(self._deck.circuit)))
        values = {**step.step, **variation.step}
        nominal = not step.changes and not variation.changes
        name = f".fra @{analyser.name}"

        def job(lines: Sequence[str], card: str) -> Job:
            return Job((self._title, *lines, card, ".end"), name, values, (), {}, nominal, tuple(map(str.casefold, analyser.nets)))

        (undisturbed,) = yield iter((job(circuit, timing.settling),))
        if undisturbed is None:
            raise AnalysisError(f"{analyser.describe()}: the circuit does not run, so there is nothing to analyse")
        rest = at_rest(undisturbed, analyser)
        chosen = tones(analyser, rest, timing)
        results = yield (job(*tone.deck(circuit, analyser, timing)) for tone in chosen)
        self.responses.append(collect(analyser, values, rest, list(zip(chosen, results))))

    # -- tolerances ---------------------------------------------------------------------- #

    def _variation_count(self) -> int:
        return len(self._variations) if self.target is None else len(self._tolerances) + 3

    def _make_variations(self) -> list[_Variation]:
        if not self.is_statistical:
            return [_NOMINAL]
        if not self._tolerances:
            raise AnalysisError("no component has a tolerance; set the Tolerance property, for example to 5%")
        if self._deck.monte_carlo:
            return self._monte_carlo(self._deck.monte_carlo)
        text = self._deck.worst_case.split(maxsplit=1)
        if len(text) > 1:
            try:
                self.target = parse_expression(text[1])
            except ExpressionError as exc:
                raise AnalysisError(f"{self._deck.worst_case}: {exc}") from exc
            return []
        if len(self._tolerances) > _MAX_CORNER_PARTS:
            raise AnalysisError(
                f"with more than {_MAX_CORNER_PARTS} tolerances there are too many corners; "
                "name what to look for instead, as in .wc V(out)"
            )
        signs = itertools.product((-1, 1), repeat=len(self._tolerances))
        corners = [self._scaled(dict(zip(self._tolerances, combination)), index) for index, combination in
                   enumerate(signs, start=1)]  # fmt: skip
        return [_Variation({"run": 0}), *corners]

    def _scaled(self, deviations: Mapping[str, float], run: int) -> _Variation:
        """Return a variation; deviations are in units of the tolerance."""
        changes = tuple(
            _scaler(name, 1 + self._tolerances[name] * deviation) for name, deviation in deviations.items()
        )
        return _Variation({"run": run}, changes)

    def _monte_carlo(self, line: str) -> list[_Variation]:
        words = line.lower().split()[1:]
        seed, uniform, runs = 1, False, 0
        try:
            for word in words:
                if word.startswith("seed="):
                    seed = int(word[5:])
                elif word in ("uniform", "flat"):
                    uniform = True
                elif word not in ("gauss", "gaussian"):
                    runs = int(word)
        except ValueError as exc:
            raise AnalysisError(f"{line}: expected .mc <runs> [gauss|uniform] [seed=<n>]") from exc
        if not 1 <= runs <= MAX_RUNS:
            raise AnalysisError(f"{line}: the number of runs must be from 1 to {MAX_RUNS}")
        generator = random.Random(seed)

        def deviation() -> float:
            if uniform:
                return generator.uniform(-1, 1)
            # The tolerance is taken as three standard deviations.
            while abs(value := generator.gauss(0, 1 / 3)) > 1:
                continue
            return value

        drawn = ({name: deviation() for name in self._tolerances} for _ in range(runs))
        return [_Variation({"run": 0}), *(self._scaled(values, run) for run, values in enumerate(drawn, start=1))]

    def _worst_case_runs(
        self, analysis: str, step: _Variation, target: Expression
    ) -> Generator[Iterator[Job], Sequence[Dataset | None], None]:
        """Vary one part at a time, then all of them in the worst direction."""
        singles = [_Variation({"run": 0}), *(self._scaled({name: 1}, run) for run, name in enumerate(self._tolerances, start=1))]
        nominal, *varied = [level(data, target) for data in (yield (self._job(analysis, step, item) for item in singles))]
        directions = {name: 1 if value >= nominal else -1 for name, value in zip(self._tolerances, varied)}
        last = len(self._tolerances)
        extremes = [
            self._scaled({name: sign * direction for name, direction in directions.items()}, run)
            for run, sign in ((last + 1, -1), (last + 2, 1))
        ]
        yield (self._job(analysis, step, item) for item in extremes)


class Schedule:
    """Hands out the jobs of a plan, and tells when one has to wait for the results of others."""

    def __init__(self, plan: AnalysisPlan) -> None:
        self._batches = plan.batches()
        self._batch: Iterator[Job] | None = next(self._batches)
        self._offset = 0  # number of the first job of the batch
        self._results: dict[int, Dataset | None] = {}  # of the batch
        self._returned: dict[int, Job] = {}
        self._taken = 0

    @property
    def is_done(self) -> bool:
        """Whether all jobs have been handed out, and all results have come back."""
        return self._batch is None and not self._returned

    def take(self) -> tuple[int, Job] | None:
        """Return the next job with its number, or None if there is nothing to start now.

        Raises:
            AnalysisError: if the results so far do not tell what is next.
        """
        if self._returned:
            number = min(self._returned)
            return number, self._returned.pop(number)
        while self._batch is not None:
            if (job := next(self._batch, None)) is not None:
                self._taken += 1
                return self._taken - 1, job
            if len(self._results) < self._taken - self._offset:
                return None
            results = [self._results[number] for number in range(self._offset, self._taken)]
            self._offset, self._results = self._taken, {}
            try:
                self._batch = self._batches.send(results)
            except StopIteration:
                self._batch = None
            except AnalysisError:
                self._batch = None
                raise
        return None

    def give(self, number: int, result: Dataset | None) -> None:
        """Hand in the first result of a job, or None if it failed."""
        self._results[number] = result

    def take_back(self, jobs: Mapping[int, Job]) -> None:
        """Let jobs that were not carried out be handed out again."""
        self._returned.update(jobs)


def check_sweep(line: str) -> None:
    """Find mistakes in an ``.ac`` directive, which ngspice explains poorly.

    Raises:
        AnalysisError: if it is malformed.
    """
    words = line.split()
    if words[0].casefold() != ".ac":
        return
    form = "expected .ac dec <points per decade> <start> <stop>, as in .ac dec 20 10 100k (oct and lin also work)"
    if len(words) < 5 or words[1].casefold() not in ("dec", "oct", "lin"):
        raise AnalysisError(f"{line.strip()}: {form}")
    if any("{" in word or "'" in word for word in words):
        return  # decided by parameters
    try:
        points, start, stop = (parse_spice_value(word) for word in words[2:5])
    except ValueError as exc:
        raise AnalysisError(f"{line.strip()}: {exc}; {form}") from exc
    if stop < start:
        hint = "; M means milli in SPICE, so write Meg for mega" if re.search(r"\dm(?:hz)?$", words[4], re.IGNORECASE) else ""
        raise AnalysisError(f"{line.strip()}: the stop frequency is below the start{hint}")
    if points < 1 or start < 0 or (start == 0 and words[1].casefold() != "lin"):
        raise AnalysisError(f"{line.strip()}: it needs at least one point, and a start above 0 Hz")


_SAVED_RE = re.compile(r"\w*\([^()]*\)|[^\s,]+")
_CURRENT_RE = re.compile(r"i([a-z]?)\(\s*([^()]*?)\s*\)")


def kept_vectors(deck: Deck, names: SignalNames) -> tuple[str, ...] | None:
    """Return the vectors that ``.save`` asks for, and those that measurements need; None for all."""
    wanted = [text for line in deck.saves for text in _SAVED_RE.findall(line.split(maxsplit=1)[-1])]
    wanted += [text for line in (*deck.measures, *deck.fouriers, deck.worst_case) for text in re.findall(r"\b\w+\([^()]*\)", line)]
    found: list[str] = []
    for text in map(str.casefold, wanted):
        if text in ("all", "*"):
            return None
        if text.startswith(("v(", "vdb(", "vm(", "vp(", "vr(", "vi(")):
            found += [node.strip() for node in text.partition("(")[2].rstrip(")").split(",")]
        elif match := _CURRENT_RE.fullmatch(text):
            key = f"{match[2]}:{match[1]}" if match[1] else match[2]
            pattern = re.compile(re.escape(key).replace(r"\*", ".*").replace(r"\?", "."))
            terms = [name for part, terms in names.currents.items() if pattern.fullmatch(part) for name, _ in terms]
            found += [name.casefold() for name in terms] or [f"{key}#branch", f"@{key}[i]", f"@{key}[id]"]
        elif not text.endswith(")"):
            found.append(text)
    return tuple(dict.fromkeys(found))


def _scaler(name: str, factor: float) -> Change:
    return lambda lines: scale_element(lines, name, factor)


def level(data: Dataset | None, target: Expression) -> float:
    """Return the average of an expression, to compare runs by."""
    if data is None or len(data) == 0:
        raise AnalysisError("worst-case analysis needs the results of every run, but one failed")
    try:
        values = target.evaluate(data, data.first, len(data))
    except ExpressionError as exc:
        raise AnalysisError(str(exc)) from exc
    values = np.abs(values) if np.iscomplexobj(values) else values
    x = data.x(data.first, len(data))
    if data.kind == ".tran" and x[-1] > x[0]:
        return float(np.sum((values[1:] + values[:-1]) / 2 * np.diff(x)) / (x[-1] - x[0]))
    return float(np.mean(values))


def part_tolerances(sheet: Schematic, netlist: Netlist) -> dict[str, float]:
    """Return the tolerances of the parts on the top-level sheet, by element name."""
    found = {}
    for component in sheet.components.values():
        text = component.attributes.get("tolerance", "")
        if text and component.id in netlist.element_names:
            try:
                found[netlist.element_names[component.id]] = parse_tolerance(text)
            except ValueError as exc:
                raise AnalysisError(f"{component.reference}: the tolerance {text!r} is not valid: {exc}") from exc
    return found


def parse_tolerance(text: str) -> float:
    """Return a tolerance such as ``5%`` or ``0.05`` as a fraction."""
    text = text.strip().lstrip("\u00b1").strip()
    value = float(text[:-1]) / 100 if text.endswith("%") else float(text)
    if not 0 <= value < 1:
        raise ValueError("a tolerance must be from 0 to less than 100 %")
    return value


# --------------------------------------------------------------------------- #
# .step
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StepTarget:
    """What a ``.step`` directive varies."""

    name: str
    changer: Callable[[float], Change]


def parse_step(line: str) -> tuple[StepTarget, tuple[float, ...]]:
    """Parse a ``.step`` directive in the form LTspice uses.

    Examples::

        .step param R 1k 10k 1k         .step dec param C 1n 1u 5
        .step temp list -40 27 85       .step V1 0 5 0.5
        .step NPN BC547(BF) 100 400 100

    Raises:
        AnalysisError: if it is malformed.
    """
    words = line.split()[1:]
    try:
        scale = words.pop(0).lower() if words[0].lower() in ("lin", "dec", "oct") else "lin"
        target = _step_target(words)
        if words[0].lower() == "list":
            values = tuple(parse_spice_value(word) for word in words[1:])
        else:
            start, stop, increment = (parse_spice_value(word) for word in words)
            values = _series(scale, start, stop, increment)
        if not values:
            raise ValueError("there are no values")
    except (IndexError, ValueError) as exc:
        raise AnalysisError(f"{line.strip()}: {exc}") from exc
    return target, values


def _step_target(words: list[str]) -> StepTarget:
    first = words.pop(0)
    if first.lower() == "param":
        name = words.pop(0)
        return StepTarget(name, lambda value: lambda lines: set_parameter(lines, name, value))
    if first.lower() == "temp":
        return StepTarget("temp", lambda value: lambda lines: set_temperature(lines, value))
    if words and (match := re.fullmatch(r"([^()]+)\((\w+)\)", words[0])):
        words.pop(0)
        model, parameter = match.groups()
        return StepTarget(
            f"{model}({parameter})", lambda value: lambda lines: set_model_parameter(lines, model, parameter, value)
        )
    return StepTarget(first, lambda value: lambda lines: set_element(lines, first, value))


def _series(scale: str, start: float, stop: float, increment: float) -> tuple[float, ...]:
    if scale == "lin":
        if increment == 0 and start != stop:
            raise ValueError("the increment is 0")
        if start == stop:
            return (start,)
        count = math.floor(abs(stop - start) / abs(increment) * (1 + 1e-9)) + 1
        if count > MAX_RUNS:
            raise ValueError(f"more than {MAX_RUNS} values")
        direction = math.copysign(abs(increment), stop - start)
        # Rounding hides artefacts such as 0.30000000000000004.
        return tuple(float(f"{start + index * direction:.12g}") for index in range(count))
    if not (start > 0 and stop > 0 and increment > 0):
        raise ValueError("a logarithmic sweep needs positive numbers")
    base = 10.0 if scale == "dec" else 2.0
    span = math.log(stop / start, base)
    count = math.floor(abs(span) * increment * (1 + 1e-9)) + 1
    if count > MAX_RUNS:
        raise ValueError(f"more than {MAX_RUNS} values")
    return tuple(float(f"{start * base ** math.copysign(i / increment, span):.12g}") for i in range(count))


def statistics(values: Sequence[float]) -> str:
    """Return a summary of one result over many runs."""
    array = np.asarray(values, dtype=float)
    array = array[np.isfinite(array)]
    if len(array) < 2:
        return ""
    return (
        f"min {array.min():.5g}, max {array.max():.5g}, mean {array.mean():.5g}, "
        f"standard deviation {array.std(ddof=1):.3g} ({len(array)} runs)"
    )
