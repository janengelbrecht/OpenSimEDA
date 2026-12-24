"""Collects measurements and tables while a series of runs is carried out."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from core.analysis.dataset import Dataset, TableDataset
from core.analysis.deck import AnalysisError
from core.analysis.measure import describe_fourier
from core.analysis.plan import AnalysisPlan, level, statistics
from core.analysis.special import describe
from core.models import Severity

Message = tuple[str, Severity]
_Step = tuple[tuple[str, float], ...]


class Report:
    """Evaluates ``.meas`` and ``.four``, and sums up steps and tolerances.

    Args:
        plan: The plan whose runs are reported.
        folder: Where the project is, for the files of ``.wave``; None if it has not been saved.
        circuit: The lines of the netlist.
    """

    def __init__(self, plan: AnalysisPlan, folder: Path | None = None, circuit: Sequence[str] = ()) -> None:
        self._plan = plan
        self._folder = folder
        self._circuit = tuple(circuit)
        self._is_series = plan.is_series
        self._sounds = 0  # runs whose sound has been written
        self._measured: dict[_Step, dict[str, float]] = {}

    @property
    def measured(self) -> list[dict[str, float]]:
        """The figures of each run, by the name of the measurement."""
        return [dict(values) for values in self._measured.values()]

    def add(self, results: Sequence[Dataset]) -> list[Message]:
        """Evaluate the results of one run; returns what to tell the user."""
        messages: list[Message] = []
        for data in results:
            where = f" ({data.label})" if self._is_series and data.label else ""
            values = self._measured.setdefault(tuple(data.step.items()), {})
            for measurement in self._plan.measurements:
                if not measurement.applies_to(data):
                    continue
                try:
                    values[measurement.name] = measurement.evaluate(data, values)
                except AnalysisError as exc:
                    messages.append((f"{measurement.name}{where}: {exc}", Severity.WARNING))
                    continue
                if not self._is_series:
                    messages.append((f"{measurement.name} = {values[measurement.name]:.6g}", Severity.INFO))
            if data.kind == ".tran":
                messages += self._fourier(data, where)
                messages += self._sound(data)
            if len(data):
                messages += [(f"{text}{where}", Severity.INFO) for text in describe(data, self._circuit)]
        return messages

    def _sound(self, data: Dataset) -> list[Message]:
        messages: list[Message] = []
        self._sounds += 1
        for request in self._plan.waves:
            try:
                messages.append((request.write(data, self._folder, self._sounds if self._is_series else 0), Severity.INFO))
            except AnalysisError as exc:
                messages.append((str(exc), Severity.WARNING))
        return messages

    def _fourier(self, data: Dataset, where: str) -> list[Message]:
        messages: list[Message] = []
        for request in self._plan.fouriers:
            try:
                for name, result in request.evaluate(data):
                    if self._is_series:
                        text = f"THD of {name}{where}: {100 * result.distortion:.4g} %"
                    else:
                        text = describe_fourier(name, result)
                    messages.append((text, Severity.INFO))
            except AnalysisError as exc:
                messages.append((f"Fourier analysis{where}: {exc}", Severity.WARNING))
        return messages

    def finish(self, results: Sequence[Dataset]) -> tuple[list[Message], list[TableDataset]]:
        """Sum up a series; returns messages, and tables that can be plotted."""
        messages: list[Message] = []
        for found in self._plan.responses:
            where = f" ({', '.join(f'{name}={value:.4g}' for name, value in found.step.items())})" if found.step else ""
            messages += [(f"{text}{where}", Severity.INFO) for text in found.describe()]
            messages += [(f"{text}{where}", Severity.WARNING) for text in found.remarks]
        responses = [found.table() for found in self._plan.responses]
        if not self._is_series:
            return messages, responses
        for measurement in self._plan.measurements:
            figures = [values[measurement.name] for values in self._measured.values() if measurement.name in values]
            if text := statistics(figures):
                messages.append((f"{measurement.name}: {text}", Severity.INFO))
        if self._plan.target is not None:
            messages += self._worst_case(results)
        points = [data for data in results if data.kind == ".op" and len(data) == 1]
        names = points[0].names() if points else []
        rows = {tuple(data.step.items()): _numbers(data, names) for data in points}
        measured = {step: values for step, values in self._measured.items() if values}
        return messages, [*responses, *_tables("Operating points", rows), *_tables("Measurements", measured)]

    def _worst_case(self, results: Sequence[Dataset]) -> list[Message]:
        """Compare the nominal run with the two extreme ones, which come last."""
        target = self._plan.target
        assert target is not None
        messages: list[Message] = []
        series: dict[tuple[str, _Step], list[Dataset]] = {}
        for data in results:
            outer = tuple(item for item in data.step.items() if item[0] != "run")
            series.setdefault((data.analysis, outer), []).append(data)
        for (analysis, outer), members in series.items():
            if len(members) < 3 or members[0].step.get("run") != 0:
                continue
            try:
                nominal, low, high = (level(data, target) for data in (members[0], members[-2], members[-1]))
            except AnalysisError as exc:
                messages.append((f"Worst case: {exc}", Severity.WARNING))
                continue
            where = "".join(f", {name}={value:.4g}" for name, value in outer)
            text = f"Worst case of {target.text} ({analysis}{where}): {low:.5g} to {high:.5g}, nominal {nominal:.5g}"
            messages.append((text, Severity.INFO))
        return messages


def _numbers(data: Dataset, names: Sequence[str]) -> dict[str, float]:
    return {name: float(data.read(name)[0]) for name in names}


def _tables(title: str, rows: Mapping[_Step, Mapping[str, float]]) -> list[TableDataset]:
    """Tabulate against the step that varies fastest; one table per other step."""
    groups: dict[_Step, dict[float, Mapping[str, float]]] = {}
    x_name = ""
    for step, values in rows.items():
        if not step:
            return []
        x_name = step[-1][0]
        groups.setdefault(step[:-1], {})[step[-1][1]] = values
    tables = []
    for outer, by_x in groups.items():
        names = dict.fromkeys(name for values in by_x.values() for name in values)
        columns = {name: [values.get(name, float("nan")) for values in by_x.values()] for name in names}
        table = TableDataset(title, x_name, list(by_x), columns)
        table.step = dict(outer)
        tables.append(table)
    return tables
