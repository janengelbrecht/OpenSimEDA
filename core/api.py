"""Circuits for scripts: change values, simulate, and read the results.

This is what the variable ``circuit`` is in the Python console. It needs no
window, so a script outside the program can use it in the same way::

    from core.api import Circuit

    circuit = Circuit.open("filter.osim")
    circuit["R1"].value = "4k7"
    results = circuit.run(".tran 1u 5m")
    print(results["V(out)"].max(), results.measure("RMS V(out)"))
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import numpy as np

from core.analysis.dataset import Array, Dataset, SignalNames, TableDataset
from core.analysis.deck import AnalysisError, without_commands
from core.analysis.expression import ExpressionError, parse_expression
from core.analysis.measure import parse_measurement
from core.analysis.plan import AnalysisPlan, Job, Schedule, part_tolerances
from core.analysis.report import Report
from core.code.security import NotApprovedError, approve, findings
from core.engine.bindings import NgspiceError, NgspiceLibrary
from core.engine.session import NgspiceSession, PlotData, RunOptions, analysis_cards
from core.engine.worker import CancelledError, Heard, carry_out
from core.erc import check
from core.models import (
    Component,
    ModelError,
    Netlist,
    NetlistGenerator,
    Point,
    Project,
    Severity,
    TextItem,
    TextKind,
    format_spice_value,
    parse_spice_value,
)
from core.optimize import Goal, GoalKind, Outcome, Trial, Variable, nearest, optimize, series_values
from core.parallel import Finished, LostError, Series, is_worthwhile, release_pool, shared_pool
from core.probing import ProbeMap

__all__ = ["Circuit", "Goal", "GoalKind", "Part", "Results", "ScriptError", "Variable", "nearest", "series_values"]

_PARAMETER = r"(?<![\w.]){name}\s*=\s*(\{{[^}}]*\}}|'[^']*'|[^\s,=]+)"
_LINE_GAP = 20
_WATCH = 0.05


class ScriptError(ModelError):
    """Something a script asked for that cannot be done."""


class Part:
    """A component of a circuit."""

    def __init__(self, component: Component) -> None:
        self._component = component

    def __repr__(self) -> str:
        return f"<{self.reference} = {self.value}>"

    @property
    def reference(self) -> str:
        """Its name, such as ``R1``."""
        return self._component.reference

    @property
    def value(self) -> str:
        """The value as written on the sheet. It can be set to a text or a number."""
        return self._component.value

    @value.setter
    def value(self, value: str | float) -> None:
        self._component.value = _as_text(value)

    @property
    def number(self) -> float:
        """The value as a number.

        Raises:
            ScriptError: if it is not one.
        """
        try:
            return parse_spice_value(self.value)
        except ValueError as exc:
            raise ScriptError(f"{self.reference}: the value {self.value!r} is not a number") from exc

    @property
    def params(self) -> dict[str, str]:
        """The parameters by name. Changes to it change the part."""
        return self._component.params

    @property
    def tolerance(self) -> str:
        """The tolerance for ``.mc`` and ``.wc``, such as ``5%``; empty if there is none."""
        return self._component.attributes.get("tolerance", "")

    @tolerance.setter
    def tolerance(self, text: str) -> None:
        self._component.attributes["tolerance"] = text

    @property
    def enabled(self) -> bool:
        """Whether it takes part in the simulation."""
        return self._component.enabled

    @enabled.setter
    def enabled(self, on: bool) -> None:
        self._component.enabled = on


class Results:
    """What a simulation has given.

    ``results["V(out)"]`` is an array. Any expression that the waveform viewer
    understands will do, such as ``results["db(V(out)/V(in))"]``.

    Attributes:
        runs: All results, one for each analysis, step and variation.
        measurements: The figures of the ``.meas`` directives. With several
            runs, each is a list.
        messages: Remarks, such as why a measurement failed.
        notes: What the log says about the results: poles, sensitivities, stability and so on.
    """

    def __init__(
        self, runs: Sequence[Dataset], measured: Sequence[Mapping[str, float]], messages: Sequence[str], notes: Sequence[str] = ()
    ) -> None:
        self.runs = tuple(runs)
        self.messages = tuple(messages)
        self.notes = tuple(notes)
        self.measurements: dict[str, float | list[float]] = {}
        for name in dict.fromkeys(name for values in measured for name in values):
            figures = [values.get(name, float("nan")) for values in measured]
            self.measurements[name] = figures[0] if len(figures) == 1 else figures

    def __repr__(self) -> str:
        lines = [f"{data.analysis}{f' ({data.label})' if data.label else ''}: {len(data)} points" for data in self.runs]
        lines += [f"{name} = {_brief(value)}" for name, value in self.measurements.items()]
        return "\n".join(lines) or "no results"

    def __getitem__(self, expression: str) -> Array:
        return self.values(expression)

    def __del__(self) -> None:
        for data in getattr(self, "runs", ()):
            data.close()

    def _run(self, expression: str, run: int | None) -> tuple[Dataset, Array]:
        """Return the values with the run they come from: the first that has them, if none is given."""
        try:
            parsed = parse_expression(expression)
        except ExpressionError as exc:
            raise ScriptError(f"{expression}: {exc}") from exc
        chosen = self.runs if run is None else self._chosen(run)
        problem = "there are no results"
        for data in chosen:
            try:
                return data, np.asarray(parsed.evaluate(data, data.first, len(data)))
            except ExpressionError as exc:
                problem = str(exc)
        raise ScriptError(f"{expression}: {problem}")

    def _chosen(self, run: int) -> tuple[Dataset, ...]:
        try:
            return (self.runs[run],)
        except IndexError:
            raise ScriptError(f"there is no run {run}; there are {len(self.runs)}") from None

    def values(self, expression: str, run: int | None = None) -> Array:
        """Return an expression at every point; ``run`` is the number of the run, from 0."""
        return self._run(expression, run)[1]

    def x(self, expression: str = "", run: int | None = None) -> Array:
        """Return the time, frequency or swept value, of the run that has the expression."""
        data = self._run(expression, run)[0] if expression else (self._chosen(run or 0))[0]
        return data.x(data.first, len(data))

    def x_name(self, expression: str = "", run: int | None = None) -> str:
        """Return what :meth:`x` is, such as ``time``."""
        return (self._run(expression, run)[0] if expression else self._chosen(run or 0)[0]).x_name

    def names(self, run: int = 0) -> list[str]:
        """Return the signals of a run."""
        return self._chosen(run)[0].names()

    def measure(self, text: str, run: int | None = None) -> float:
        """Measure something, in the words of a ``.meas`` directive.

        Examples: ``MAX V(out)``, ``AVG I(R1) from=1m to=2m`` or
        ``WHEN db(V(out))=-3``.
        """
        try:
            measurement = parse_measurement(f".meas result {text}")
        except AnalysisError as exc:
            raise ScriptError(str(exc).replace(".meas result ", "")) from exc
        problem: ModelError | ValueError = ScriptError("there are no results")
        for data in self.runs if run is None else self._chosen(run):
            try:
                return measurement.evaluate(data, {})
            except (ModelError, ValueError) as exc:
                problem = exc
        raise ScriptError(f"{text}: {problem}")

    def figure(self, text: str) -> float:
        """Return the figure of a ``.meas`` directive by its name, or measure something.

        Of several runs, it is the first one.
        """
        for name, value in self.measurements.items():
            if name.casefold() == text.strip().casefold():
                return value[0] if isinstance(value, list) else value
        if len(text.split()) < 2:
            raise ScriptError(f"nothing called {text!r} was measured{': ' + self.messages[-1] if self.messages else ''}")
        return self.measure(text)


class Circuit:
    """A circuit that can be changed and simulated.

    Args:
        project: The circuit. Changes are made to it directly.
        library: The ngspice to use; the default one if omitted.
    """

    _session: NgspiceSession | None = None  # shared, as ngspice holds only one circuit
    _listener = Heard()

    def __init__(self, project: Project, library: NgspiceLibrary | None = None) -> None:
        self.project = project
        self._library = library
        self.is_cancelled: Callable[[], bool] = lambda: False
        """Asked now and then during a simulation whether to stop it."""
        self.progress: Callable[[int, int], None] = lambda _done, _runs: None
        """Told how many runs of a series have ended, and how many there are."""
        self._remarks: list[str] = []  # what was wrong with the file that the circuit is from

    @classmethod
    def open(cls, path: str | Path) -> Circuit:
        """Read a project, or a circuit from another program."""
        from io_parsers.formats import import_file  # the parsers are slow to load, and seldom needed

        path = Path(path)
        if path.suffix.lower() == ".osim":
            return cls(Project.load(path))
        result = import_file(path)
        circuit = cls(result.project)
        circuit._remarks = [item.message for item in result.diagnostics if item.severity is not Severity.INFO]
        return circuit

    @classmethod
    def release(cls) -> None:
        """Let go of ngspice, so that something else can use it."""
        session, Circuit._session = Circuit._session, None
        if session is not None:
            session.close()
        release_pool()

    def save(self, path: str | Path) -> None:
        """Write the circuit as a project."""
        self.project.save(path)

    # -- contents -------------------------------------------------------------- #

    def __repr__(self) -> str:
        return f"<circuit {self.project.root}: {', '.join(part.reference for part in self) or 'empty'}>"

    def __iter__(self) -> Iterator[Part]:
        for component in self.project.root_sheet.components.values():
            if component.reference and component.symbol.pins:
                yield Part(component)

    def __contains__(self, reference: str) -> bool:
        return any(part.reference.casefold() == reference.casefold() for part in self)

    def __getitem__(self, reference: str) -> Part:
        for part in self:
            if part.reference.casefold() == reference.casefold():
                return part
        raise ScriptError(f"there is no part called {reference}")

    @property
    def directives(self) -> list[str]:
        """The SPICE directives of the top-level sheet, one line each."""
        return [line for text in self.project.root_sheet.directives() for line in text.splitlines()]

    def add_directive(self, text: str) -> None:
        """Write a SPICE directive on the sheet, below everything else."""
        sheet = self.project.root_sheet
        bounds = sheet.bounds()
        place = Point(0, 0) if bounds is None else Point(bounds.left, bounds.bottom + 2 * _LINE_GAP)
        sheet.add_text(text, place.snapped(), TextKind.DIRECTIVE)

    def remove_directive(self, start: str) -> int:
        """Remove the directives that begin with a text, such as ``.tran``; returns how many."""
        sheet, removed = self.project.root_sheet, 0
        for item in [item for item in sheet.texts.values() if item.kind is TextKind.DIRECTIVE]:
            lines = item.text.splitlines()
            kept = [line for line in lines if not line.strip().casefold().startswith(start.casefold())]
            removed += len(lines) - len(kept)
            if not kept:
                sheet.remove(item.id)
            elif len(kept) < len(lines):
                item.text = "\n".join(kept)
        return removed

    def _parameter(self, name: str) -> Iterator[tuple[TextItem, re.Match[str]]]:
        pattern = re.compile(_PARAMETER.format(name=re.escape(name)), re.IGNORECASE)
        for item in self.project.root_sheet.texts.values():
            if item.kind is TextKind.DIRECTIVE and item.text.lstrip().casefold().startswith(".param"):
                if match := pattern.search(item.text):
                    yield item, match

    def parameter(self, name: str) -> str:
        """Return the value of a ``.param`` directive as it is written."""
        for _, match in self._parameter(name):
            return match.group(1)
        raise ScriptError(f"there is no part and no .param called {name}")

    def set_parameter(self, name: str, value: str | float) -> None:
        """Change the value of a ``.param`` directive, or add one."""
        for item, match in self._parameter(name):
            text = match.string
            item.text = text[: match.start(1)] + _as_text(value) + text[match.end(1) :]
            return
        self.add_directive(f".param {name}={_as_text(value)}")

    # -- simulation ------------------------------------------------------------ #

    def netlist(self) -> Netlist:
        """Generate the netlist.

        Raises:
            ScriptError: if the circuit has a mistake that makes it impossible to simulate.
        """
        netlist = NetlistGenerator(self.project).generate()
        problems = [*netlist.diagnostics, *check(self.project, netlist)]
        if errors := [item.message for item in problems if item.severity is Severity.ERROR]:
            raise ScriptError("\n".join(errors))
        if not netlist.element_names:
            raise ScriptError("there is nothing to simulate on the top-level sheet")
        return netlist

    def allow_code(self) -> list[str]:
        """Let the program code in the circuit run; returns what there is of it.

        Code blocks, and commands in model files, can do anything that you can. So a
        circuit from someone else only runs after this has been called.
        """
        found = findings(without_commands(self.netlist().lines))
        approve(item.mark for item in found)
        return [item.title for item in found]

    def run(self, *analyses: str) -> Results:
        """Simulate, and wait for the results.

        Args:
            analyses: Directives such as ``.tran 1u 5m`` to use instead of the
                analyses on the sheet. The sheet is not changed.

        Raises:
            ScriptError: if the simulation fails.
        """
        try:
            return self._run(analyses)
        except AnalysisError as exc:
            raise ScriptError(str(exc)) from exc

    def _run(self, analyses: Sequence[str]) -> Results:
        sheet = self.project.root_sheet
        if not analyses:
            return self._simulate(self.netlist())
        if unknown := [text for text in analyses if not analysis_cards([text])]:
            raise ScriptError(f"{unknown[0]!r} is not an analysis")
        texts = sheet.texts
        try:
            sheet.texts = {key: replace(item) for key, item in texts.items()}
            for item in sheet.texts.values():
                if item.kind is TextKind.DIRECTIVE:
                    item.text = "\n".join(line for line in item.text.splitlines() if not analysis_cards([line]))
            for text in analyses:
                self.add_directive(text)
            netlist = self.netlist()
        finally:
            sheet.texts = texts
        return self._simulate(netlist)

    def _simulate(self, netlist: Netlist) -> Results:
        sheet = self.project.root_sheet
        probe = ProbeMap(sheet, netlist)
        currents, labels = probe.current_names()
        names = SignalNames({net.casefold(): net for net in netlist.pin_nets.values()}, currents, labels)
        plan = AnalysisPlan(netlist, probe.saved_vectors, part_tolerances(sheet, netlist), names)
        report = Report(plan, self.project.folder, netlist.body)
        found: list[Dataset] = []
        messages = [*self._remarks, *plan.warnings]
        notes: list[str] = []
        failures: list[str] = []
        try:
            for done, run in enumerate(self._carry_out(Schedule(plan), plan.count, names), start=1):
                if run.error:
                    if plan.count == 1:
                        raise ScriptError(f"the simulation failed: {run.error}")
                    failures.append(run.error)
                found += run.results
                said = report.add(run.results)
                messages += [*run.remarks, *(text for text, severity in said if severity is not Severity.INFO)]
                notes += [text for text, severity in said if severity is Severity.INFO]
                self.progress(done, plan.count)
        except BaseException:
            for data in found:
                data.close()
            raise
        if not found:
            raise ScriptError(f"the simulation failed: {failures[0] if failures else 'there are no results'}")
        if failures:
            messages.append(f"{len(failures)} of {plan.count} runs failed: {failures[0]}")
        said, tables = report.finish(found)
        messages += [text for text, severity in said if severity is not Severity.INFO]
        notes += [text for text, severity in said if severity is Severity.INFO]
        for data in [data for data in found if data.kind == ".fra"]:  # only a means
            found.remove(data)
            data.close()
        return Results([*found, *tables], report.measured, messages, notes)

    def _carry_out(self, schedule: Schedule, count: int, names: SignalNames) -> Iterator[Finished]:
        """Carry out the runs one by one, or at the same time if that is faster."""

        def make(job: Job, plots: Sequence[PlotData]) -> list[Dataset]:
            return [Dataset(plot, job.analysis, job.step, names, job.replacements, job.nominal) for plot in plots]

        may_share, done = self._library is None, 0
        while (item := schedule.take()) is not None:
            number, job = item
            start = time.perf_counter()
            plots, remarks, error = self._run_job(job)
            duration = time.perf_counter() - start
            results = make(job, plots)
            schedule.give(number, results[0] if results else None)
            done += 1
            yield Finished(job, results, tuple(remarks), error)
            if not may_share or not is_worthwhile(count - done, duration):
                continue
            series = Series(schedule, shared_pool(), make)
            try:
                while not series.is_done:
                    for run in series.advance(_WATCH):
                        done += 1
                        yield run
                    if self.is_cancelled():
                        raise ScriptError("the simulation was stopped")
            except LostError:
                may_share = False  # it still works in this process
            except BaseException:
                series.cancel()
                raise

    def _run_job(self, job: Job) -> tuple[Sequence[PlotData], list[str], str]:
        """Carry out one run in this process; returns results, remarks and an error."""
        session = Circuit._session
        if session is None:
            session = Circuit._session = NgspiceSession(self._library, self._listener)
        try:
            plots, remarks = carry_out(
                session, self._listener, job.lines, RunOptions(save=job.save, keep=job.keep), is_cancelled=self.is_cancelled
            )
        except NotApprovedError as exc:
            raise ScriptError(f"{exc}. If you trust it, call allow_code() first") from exc
        except CancelledError as exc:
            raise ScriptError(str(exc)) from exc
        except NgspiceError as exc:
            return (), [], str(exc)
        return plots, remarks, ""

    # -- optimization ------------------------------------------------------------ #

    def value_of(self, name: str) -> float:
        """Return the number of a part or a ``.param``."""
        if name in self:
            return self[name].number
        text = self.parameter(name)
        try:
            return parse_spice_value(text)
        except ValueError as exc:
            raise ScriptError(f"{name}: the value {text!r} is not a number") from exc

    def set_values(self, values: Mapping[str, float]) -> None:
        """Change parts and ``.param`` directives, by name."""
        for name, value in values.items():
            if name in self:
                self[name].value = value
            else:
                self.set_parameter(name, value)

    def optimize(
        self,
        variables: Iterable[Variable],
        goals: Iterable[Goal],
        budget: int = 200,
        progress: Callable[[int, Trial | None], None] = lambda _runs, _best: None,
    ) -> Outcome:
        """Find the values that come closest to the goals, and use them.

        Example::

            circuit.optimize([Variable("R1", 1e3, 1e5)], [Goal("fc", GoalKind.EQUALS, 1000)])

        Raises:
            ScriptError: if a value is not a number. The circuit is then unchanged.
        """
        variables, goals = list(variables), list(goals)
        start = {variable.name: self.value_of(variable.name) for variable in variables}
        written = {name: self[name].value if name in self else self.parameter(name) for name in start}

        def evaluate(values: Mapping[str, float]) -> list[float]:
            self.set_values(values)
            results = self.run()
            return [results.figure(goal.measurement) for goal in goals]

        try:
            outcome = optimize(evaluate, variables, goals, start, budget, progress)
        except BaseException:
            for name, text in written.items():
                if name in self:
                    self[name].value = text
                else:
                    self.set_parameter(name, text)
            raise
        self.set_values(outcome.best.values)
        return outcome


def _as_text(value: str | float) -> str:
    return value if isinstance(value, str) else format_spice_value(float(value), 9)


def _brief(value: float | list[float]) -> str:
    if not isinstance(value, list):
        return f"{value:.6g}"
    shown = ", ".join(f"{item:.6g}" for item in value[:6])
    return f"[{shown}{', \u2026' if len(value) > 6 else ''}]"


def table(title: str, x_name: str, x: Sequence[float], columns: Mapping[str, Sequence[complex]]) -> TableDataset:
    """Return numbers of a script as something the waveform viewer can show.

    Raises:
        ScriptError: if the columns are not as long as ``x``.
    """
    if any(len(column) != len(x) for column in columns.values()):
        raise ScriptError("every curve must have as many points as there are x values")
    if not len(x):
        raise ScriptError("there are no points to plot")
    return TableDataset(title, x_name, x, columns)
