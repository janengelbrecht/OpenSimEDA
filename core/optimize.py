"""Finds component values that make a circuit meet its goals.

The search knows nothing about circuits: it is given a function that returns
what was measured for a set of values. It looks at spread-out points first,
follows the best one downhill, and then tries the values that can be bought
around it. Which of those are worth a simulation is judged from how each value
acts on each figure, as many combinations are about as good.
"""

from __future__ import annotations

import itertools
import math
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum

import numpy as np

from core.models import ModelError

_E24 = (100, 110, 120, 130, 150, 160, 180, 200, 220, 240, 270, 300, 330, 360, 390, 430, 470, 510, 560, 620, 680, 750, 820, 910)
_E96 = tuple(round(100 * 10 ** (step / 96)) for step in range(96))

SERIES: Mapping[str, tuple[int, ...]] = {
    "E6": _E24[::4], "E12": _E24[::2], "E24": _E24, "E48": _E96[::2], "E96": _E96,
}  # fmt: skip
"""The preferred values of IEC 60063, as hundreds."""

_PENALTY = 1e4  # a goal that is missed by 1 % costs as much as doubling what is minimized
_GOOD_ENOUGH = 1e-12
_MOST_VALUES = 5000
_MOST_PREDICTIONS = 20_000
_NUDGE = 0.02

Values = Mapping[str, float]
Evaluate = Callable[[Values], Sequence[float]]
"""Returns the figure of each goal for a set of values; raises ModelError if there is none."""


class OptimizeError(ModelError):
    """A search that cannot be started, or that found nothing."""


def series_values(series: str, low: float, high: float) -> tuple[float, ...]:
    """Return the values of a series such as ``E24`` from ``low`` to ``high``.

    Raises:
        OptimizeError: if there is no such series, or the range is not valid.
    """
    steps = SERIES.get(series.upper())
    if steps is None:
        raise OptimizeError(f"there is no series {series!r}; choose from {', '.join(SERIES)}")
    if not 0 < low <= high < math.inf:
        raise OptimizeError("a range must go from a positive number to a larger one")
    decades = range(math.floor(math.log10(low)) - 1, math.floor(math.log10(high)) + 1)
    # Through text, so that 4.7e-9 is exactly what one would write.
    values = (float(f"{step}e{decade - 2}") for decade in decades for step in steps)
    return tuple(value for value in values if low * (1 - 1e-9) <= value <= high * (1 + 1e-9))


def nearest(value: float, series: str = "E24") -> float:
    """Return the preferred value with the smallest relative distance."""
    if not 0 < value < math.inf:
        raise OptimizeError("only positive numbers have a preferred value")
    return min(series_values(series, value / 2, value * 2), key=lambda item: abs(math.log(item / value)))


@dataclass(frozen=True)
class Variable:
    """Something that may be changed.

    Attributes:
        name: A reference such as ``R1``, or a parameter of the circuit.
        low, high: The range.
        series: The preferred values to choose from; empty for any value.
    """

    name: str
    low: float
    high: float
    series: str = "E24"

    def __post_init__(self) -> None:
        if not (math.isfinite(self.low) and math.isfinite(self.high) and self.low < self.high):
            raise OptimizeError(f"{self.name}: the range must go from a number to a larger one")
        if self.series and not self.choices:
            raise OptimizeError(f"{self.name}: there is no {self.series} value in the range")

    @property
    def choices(self) -> tuple[float, ...]:
        """The values that can be bought; empty if any will do."""
        return series_values(self.series, self.low, self.high) if self.series else ()

    @property
    def is_logarithmic(self) -> bool:
        return self.low > 0

    def at(self, position: float) -> float:
        """Return the value at a position from 0 to 1."""
        position = min(max(position, 0.0), 1.0)
        if self.is_logarithmic:
            return float(self.low * (self.high / self.low) ** position)
        return self.low + (self.high - self.low) * position

    def position(self, value: float) -> float:
        """Return where a value is in the range, from 0 to 1."""
        value = min(max(value, self.low), self.high)
        if self.is_logarithmic:
            return math.log(value / self.low) / math.log(self.high / self.low)
        return (value - self.low) / (self.high - self.low)


class GoalKind(str, Enum):
    """What is wanted of a figure."""

    EQUALS = "equals"
    AT_MOST = "at most"
    AT_LEAST = "at least"
    MINIMIZE = "minimize"
    MAXIMIZE = "maximize"

    @property
    def has_target(self) -> bool:
        return self not in (GoalKind.MINIMIZE, GoalKind.MAXIMIZE)


@dataclass(frozen=True)
class Goal:
    """What the circuit should do.

    Attributes:
        measurement: The name of a ``.meas`` directive, or what would follow
            the name in one, such as ``MAX V(out)``.
        target: The wanted figure, unless it is minimized or maximized.
        weight: How important it is compared with the others.
    """

    measurement: str
    kind: GoalKind = GoalKind.EQUALS
    target: float = 0.0
    weight: float = 1.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.target) and math.isfinite(self.weight) and self.weight > 0):
            raise OptimizeError(f"{self.measurement}: the target must be a number, and the weight a positive one")

    def miss(self, value: float) -> float:
        """Return how far a figure is from the target, relative to it."""
        distance = (value - self.target) / (abs(self.target) or 1.0)
        if self.kind is GoalKind.AT_MOST:
            return max(0.0, distance)
        if self.kind is GoalKind.AT_LEAST:
            return max(0.0, -distance)
        return abs(distance) if self.kind is GoalKind.EQUALS else 0.0

    def cost(self, value: float, scale: float) -> float:
        """Return what a figure costs; ``scale`` is its size at the start."""
        if self.kind.has_target:
            return self.weight * _PENALTY * self.miss(value) ** 2
        return self.weight * (value if self.kind is GoalKind.MINIMIZE else -value) / scale


@dataclass(frozen=True)
class Trial:
    """One set of values and what came of it."""

    values: Values
    figures: tuple[float, ...]
    cost: float


@dataclass(frozen=True)
class Outcome:
    """The result of a search.

    Attributes:
        best: The best trial with values that can be bought.
        start: The circuit as it was; None if it could not be simulated.
        runs: How many simulations it took.
        misses: How far each goal is missed, relative to its target.
    """

    best: Trial
    start: Trial | None
    runs: int
    misses: tuple[float, ...] = field(default=())


def _primes(count: int) -> list[int]:
    found: list[int] = []
    number = 2
    while len(found) < count:
        if all(number % prime for prime in found):
            found.append(number)
        number += 1
    return found


def _scattered(index: int, base: int) -> float:
    """Return a member of the van der Corput sequence, which fills 0 to 1 evenly."""
    result, step = 0.0, 1.0
    while index:
        index, digit = divmod(index, base)
        step /= base
        result += digit * step
    return result


class _Budget(Exception):
    """There are no runs left."""


class _Search:
    def __init__(
        self, evaluate: Evaluate, variables: Sequence[Variable], goals: Sequence[Goal], budget: int,
        progress: Callable[[int, Trial | None], None],
    ) -> None:  # fmt: skip
        self.variables, self.goals = tuple(variables), tuple(goals)
        self.runs = 0
        self.best: Trial | None = None  # of those that can be bought
        self._evaluate, self._budget, self._progress = evaluate, budget, progress
        self._known: dict[tuple[float, ...], Trial | None] = {}
        self._choices = [variable.choices for variable in self.variables]
        self._scales: list[float] | None = None

    def attempt(self, point: Sequence[float], is_final: bool) -> Trial | None:
        """Simulate one set of values, unless that has been done; None if it fails."""
        key = tuple(float(f"{value:.9g}") for value in point)
        if key not in self._known:
            if self.runs >= self._budget:
                raise _Budget
            self.runs += 1
            values = {variable.name: value for variable, value in zip(self.variables, key)}
            self._known[key] = self._judge(values)
        trial = self._known[key]
        if is_final and trial is not None and (self.best is None or trial.cost < self.best.cost):
            self.best = trial
        self._progress(self.runs, self.best)
        return trial

    def _judge(self, values: Values) -> Trial | None:
        try:
            figures = tuple(float(figure) for figure in self._evaluate(values))
        except ModelError:
            return None
        if not all(map(math.isfinite, figures)):
            return None
        if self._scales is None:
            self._scales = [abs(figure) or 1.0 for figure in figures]
        cost = sum(goal.cost(figure, scale) for goal, figure, scale in zip(self.goals, figures, self._scales))
        return Trial(values, figures, cost)

    @property
    def is_done(self) -> bool:
        """Whether nothing can be better than what was found."""
        return self.best is not None and all(goal.kind.has_target for goal in self.goals) and self.best.cost < _GOOD_ENOUGH

    def explore(self, start: Sequence[float]) -> list[float]:
        """Return the position of the best of a number of spread-out points."""
        count = len(self.variables)
        positions = [[variable.position(value) for variable, value in zip(self.variables, start)]]
        amount = min(8 * count + 4, self._budget // 4)
        positions += [[_scattered(index, base) for base in _primes(count)] for index in range(1, amount + 1)]
        costs = []
        for position in positions:
            trial = self._at(position)
            costs.append(math.inf if trial is None else trial.cost)
        return positions[int(np.argmin(costs))]

    def _at(self, position: Sequence[float]) -> Trial | None:
        return self.attempt([variable.at(x) for variable, x in zip(self.variables, position)], False)

    def descend(self, position: Sequence[float]) -> list[float]:
        """Go downhill without regard to what can be bought."""
        from scipy.optimize import minimize  # takes long to load, and is seldom needed

        limit = max(1, (self._budget - self.runs) // 2)

        def cost(x: np.ndarray[tuple[int], np.dtype[np.float64]]) -> float:
            trial = self._at(x.tolist())
            return 1e30 if trial is None else trial.cost

        count = len(self.variables)
        corners = [list(position)]
        for index in range(count):
            corner = list(position)
            corner[index] += 0.1 if corner[index] < 0.5 else -0.1
            corners.append(corner)
        found = minimize(
            cost, np.array(position), method="Nelder-Mead", bounds=[(0, 1)] * count,
            options={"maxfev": limit, "initial_simplex": np.array(corners), "xatol": 1e-5, "fatol": 1e-9},
        )  # fmt: skip
        result: list[float] = np.asarray(found.x, dtype=float).tolist()
        return result

    def settle(self, position: Sequence[float]) -> None:
        """Look for the best values that can be bought, near a position."""
        ideal = [variable.at(x) for variable, x in zip(self.variables, position)]
        around = []
        for value, choices in zip(ideal, self._choices):
            place = bisect_left(choices, value)
            around.append(sorted({max(0, place - 1), min(place, len(choices) - 1)}) if choices else [0])
        combinations = itertools.product(*around)
        for places in itertools.islice(combinations, 32):
            self._buy(places, ideal)
        for places in self._predict(ideal):
            self._buy(places, ideal)
        if self.best is None:
            return
        improved = True
        while improved and not self.is_done:
            improved = False
            assert self.best is not None
            at = [choices.index(self.best.values[v.name]) if choices else 0 for v, choices in zip(self.variables, self._choices)]
            before = self.best
            for step in self._steps():
                self._buy([place + change for place, change in zip(at, step)], ideal)
                if self.best is not before:
                    improved = True
                    break

    def _predict(self, ideal: Sequence[float]) -> list[tuple[int, ...]]:
        """Return the combinations that should be best, if every figure is a product of powers of the values."""
        movable = [index for index, choices in enumerate(self._choices) if choices]
        middle = self.attempt(ideal, False)
        if middle is None or not movable or self._scales is None:
            return []
        slopes: dict[int, list[float]] = {}
        for index in movable:
            factor = 1 + _NUDGE if ideal[index] * (1 + _NUDGE) <= self.variables[index].high else 1 / (1 + _NUDGE)
            nudged = self.attempt([value * factor if place == index else value for place, value in enumerate(ideal)], False)
            if nudged is None:
                return []
            pairs = zip(nudged.figures, middle.figures)
            slopes[index] = [math.log(new / old) / math.log(factor) if new * old > 0 else 0.0 for new, old in pairs]
        reach = max(1, int(_MOST_PREDICTIONS ** (1 / len(movable)) - 1) // 2)
        windows: list[Sequence[int]] = []
        for value, choices in zip(ideal, self._choices):
            place = bisect_left(choices, value)
            windows.append(range(max(0, place - reach), min(place + reach + 1, len(choices))) if choices else [0])
        ranked = []
        for places in itertools.islice(itertools.product(*windows), _MOST_PREDICTIONS):
            changes = [(slopes[index], math.log(self._choices[index][places[index]] / ideal[index])) for index in movable]
            cost = 0.0
            for number, (goal, figure, scale) in enumerate(zip(self.goals, middle.figures, self._scales)):
                power = sum(slope[number] * change for slope, change in changes)
                cost += goal.cost(figure * math.exp(min(power, 50.0)), scale)
            ranked.append((cost, places))
        ranked.sort()
        return [places for _, places in ranked[: max(4, (self._budget - self.runs) // 3)]]

    def _steps(self) -> Iterator[tuple[int, ...]]:
        """Yield changes of one value, and of two together, small ones first."""
        count = len(self.variables)
        movable = [index for index, choices in enumerate(self._choices) if choices]
        singles = [(index, size) for size in (1, -1, 2, -2, 3, -3) for index in movable]
        for index, size in singles:
            yield tuple(size if place == index else 0 for place in range(count))
        for (first, a), (second, b) in itertools.combinations(singles, 2):
            if first != second:
                yield tuple(a if place == first else b if place == second else 0 for place in range(count))

    def _buy(self, places: Sequence[int], ideal: Sequence[float]) -> None:
        if all(0 <= place < max(1, len(choices)) for place, choices in zip(places, self._choices)):
            point = [choices[place] if choices else value for place, choices, value in zip(places, self._choices, ideal)]
            self.attempt(point, True)


def optimize(
    evaluate: Evaluate,
    variables: Sequence[Variable],
    goals: Sequence[Goal],
    start: Values,
    budget: int = 200,
    progress: Callable[[int, Trial | None], None] = lambda _runs, _best: None,
) -> Outcome:
    """Search for the values that come closest to the goals.

    Args:
        evaluate: Simulates a set of values and returns the figure of each goal.
        start: The present values, by name.
        budget: The largest number of simulations.
        progress: Told the number of runs and the best trial after each one.

    Raises:
        OptimizeError: if there is nothing to do, or no simulation succeeded.
    """
    if not variables or not goals:
        raise OptimizeError("choose at least one value to change, and one goal")
    if len({variable.name.casefold() for variable in variables}) < len(variables):
        raise OptimizeError("a value can only be chosen once")
    if budget < 2 * len(variables) + 2:
        raise OptimizeError(f"at least {2 * len(variables) + 2} simulations are needed for this many values")
    if any(len(variable.choices) > _MOST_VALUES for variable in variables):
        raise OptimizeError("a range is too wide")
    search = _Search(evaluate, variables, goals, budget, progress)
    first: Trial | None = None
    try:
        middle = [start.get(variable.name, variable.at(0.5)) for variable in variables]
        first = search.attempt(middle, False)
        position = search.explore(middle)
        search.settle(search.descend(position))
        if not search.is_done and any(not variable.series for variable in variables):
            search.settle(position)
    except _Budget:
        pass
    if search.best is None:
        raise OptimizeError("no simulation gave the figures that the goals need; try the measurements on their own first")
    misses = tuple(goal.miss(figure) for goal, figure in zip(goals, search.best.figures))
    return Outcome(search.best, first, search.runs, misses)
