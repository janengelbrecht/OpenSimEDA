"""Connects the drawing to the simulation engine: running, live edits, probing."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace

import numpy as np

from PySide6.QtCore import QObject, QPointF, QTimer, Signal

from core.advisor import explain, implausible
from core.analysis.dataset import Dataset, SignalNames, TableDataset
from core.analysis.deck import AnalysisError
from core.analysis.deck import without_commands
from core.analysis.plan import AnalysisPlan, Job, Schedule, part_tolerances
from core.analysis.report import Report
from core.doctor import GEAR, Pace, Treatment, is_convergence_problem, treatments
from core.engine.buffers import FloatArray
from core.engine.engine import REALTIME_ROWS, SimulationEngine
from core.engine.session import PlotData, RunOptions, SimulationState, is_error_message, realtime_deck
from core.erc import check
from core.live_edit import live_changes
from core.models import (
    GROUND_NET,
    Component,
    Diagnostic,
    Fix,
    FixKind,
    ModelError,
    Net,
    Netlist,
    NetlistGenerator,
    PinRef,
    Point,
    Severity,
    SymbolKind,
)
from core.parallel import LostError, Series, is_worthwhile, release_pool, shared_pool
from core.probing import ProbeMap, Terms, evaluate, format_quantity
from ui.document import Document
from ui.items import ComponentItem, LabelItem, WireItem
from ui.scene import SchematicScene

_PIN_REACH = 7.0
_PACE_INTERVAL_MS = 500
_RECHECK_MS = 300
_MOST_MESSAGES = 2000
_SERIES_MS = 20
_IDLE_SECONDS = 60


class SimulationController(QObject):
    """Runs the open project and answers probes.

    Results stay on display for as long as they describe the circuit as drawn.
    Moving parts keeps them. A new component value is sent to a simulation in
    progress; any other electrical change makes the results out of date.

    Sweeps and tolerance analyses take many runs, each of which is a circuit of
    its own. To the outside such a series is a single simulation.

    Signals:
        log: A message and its :class:`Severity`.
        diagnostic: A :class:`Diagnostic` about the drawing.
        state_changed: The new :class:`SimulationState`.
        progress: Percentage done.
        results_changed: Results became available, valid or out of date.
        findings_changed: What is known to be wrong with the circuit has changed.
    """

    log = Signal(str, object)
    diagnostic = Signal(object)
    state_changed = Signal(object)
    progress = Signal(float)
    planned = Signal(object)
    """The analyses that are about to run, as a tuple of directives."""
    results_changed = Signal()
    findings_changed = Signal()

    def __init__(self, document: Document, engine: SimulationEngine, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._document = document
        self._engine = engine
        self._datasets: list[Dataset] = []
        self._plan: AnalysisPlan | None = None
        self._report: Report | None = None
        self._runs: Schedule | None = None  # None: no more to come
        self._number = 0  # of the present run in the schedule
        self._run_began = 0.0
        self._series: Series | None = None  # runs in other processes
        self.may_share = not engine.has_own_library
        """Whether runs of a series may be carried out at the same time, in processes of their own."""
        self._series_timer = QTimer(self)
        self._series_timer.setInterval(_SERIES_MS)
        self._series_timer.timeout.connect(self._watch_series)
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(1000 * _IDLE_SECONDS + 500)
        self._idle_timer.timeout.connect(lambda: release_pool(_IDLE_SECONDS))
        self._job: Job | None = None  # the present run
        self._job_first = 0  # index of its first dataset
        self._run_count = 0
        self._awaited = 0  # starts whose circuit has not been loaded yet
        self._names = SignalNames()
        self._reported_state = engine.state
        self.shows_operating_point = False
        self.estimate: tuple[ProbeMap, dict[str, float]] | None = None
        """An operating point of the circuit as it is drawn now, for when the results are out of date."""
        self._active: Netlist | None = None  # what the engine is simulating
        self._probe: ProbeMap | None = None  # None while the results are out of date
        self._accepts_changes = False
        self._last_start: Callable[[], bool] = self.run
        self.findings: tuple[Diagnostic, ...] = ()
        self.measured: list[dict[str, float]] = []  # by .meas, for each run
        self.doctor_enabled = True
        self.may_run: Callable[[Sequence[str]], bool] = lambda _deck: True
        """Asks the user about program code in a deck. The engine refuses what has not been approved."""
        self._messages: list[str] = []  # from ngspice, about the present run
        self._options = RunOptions()
        self._untreated: Job | None = None  # the present job as planned
        self._remedies: list[Treatment] | None = None  # yet to try; None: no trouble so far
        self._taken: list[Treatment] = []
        self._is_retrying = False  # a treated circuit is being loaded
        self._was_altered = False
        self._pace: Pace | None = None
        self._pace_timer = QTimer(self)
        self._pace_timer.setInterval(_PACE_INTERVAL_MS)
        self._pace_timer.timeout.connect(self._watch_pace)
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(_RECHECK_MS)
        self._check_timer.timeout.connect(self._recheck)
        engine.log.connect(self._on_log)
        engine.failed.connect(self._on_failed)
        engine.loaded.connect(self._on_loaded)
        engine.progress.connect(self._on_progress)
        engine.plot_started.connect(self._on_plot)
        engine.state_changed.connect(self._on_state)
        document.sheet_changed.connect(self._on_edit)
        document.sheets_changed.connect(self._on_edit)
        document.component_tuned.connect(self._on_tuned)
        document.replaced.connect(self._on_replaced)

    # -- control ------------------------------------------------------------------ #

    @property
    def state(self) -> SimulationState:
        """The state of the simulation, which may consist of many runs."""
        if self._series is not None:
            return SimulationState.PAUSED if self._series.is_held else SimulationState.RUNNING
        state = self._engine.state
        between = state in (SimulationState.IDLE, SimulationState.READY, SimulationState.FINISHED, SimulationState.FAILED)
        in_series = self._runs is not None and self._plan is not None and self._plan.count > 1
        return SimulationState.RUNNING if between and (in_series or self._is_retrying) else state

    @property
    def is_active(self) -> bool:
        """Whether a simulation is running or paused."""
        return self.state in (SimulationState.RUNNING, SimulationState.PAUSED)

    @property
    def is_starting(self) -> bool:
        """Whether a circuit is still being loaded, so that the state is that of the one before."""
        return self._awaited > 0

    @property
    def datasets(self) -> tuple[Dataset, ...]:
        """The results, in the order of the runs; tables of a series come last."""
        return tuple(data for data in self._datasets if data.kind != ".fra")  # those runs are only a means

    @property
    def plots(self) -> tuple[PlotData, ...]:
        """The recorded data behind the results."""
        return tuple(data.plot for data in self._datasets if hasattr(data, "plot"))

    @property
    def has_valid_results(self) -> bool:
        """Whether there are results that match the drawing."""
        return self._probe is not None and any(len(data) for data in self._datasets)

    @property
    def simulated_time(self) -> float | None:
        """How far a transient simulation has come."""
        for plot in reversed(self.plots):
            if plot.scale == "time":
                times = plot.read("time", max(0, len(plot) - 1))
                return float(times[-1]) if len(times) else None
        return None

    def netlist(self) -> Netlist | None:
        """Generate the netlist and report every problem found."""
        try:
            netlist = NetlistGenerator(self._document.project).generate()
        except ModelError as exc:
            self.log.emit(str(exc), Severity.ERROR)
            return None
        netlist.diagnostics += check(self._document.project, netlist)
        self._set_findings(netlist.diagnostics)
        for item in netlist.diagnostics:
            self.diagnostic.emit(item)
        return netlist

    def check(self) -> bool:
        """Look for mistakes without simulating; returns whether there are none."""
        netlist = self.netlist()
        if netlist is None:
            return False
        is_clean = all(item.severity is Severity.INFO for item in netlist.diagnostics)
        if is_clean:
            self.log.emit("No mistakes were found in the circuit.", Severity.INFO)
        return is_clean

    def _set_findings(self, findings: Iterable[Diagnostic]) -> None:
        serious = tuple(item for item in findings if item.severity is not Severity.INFO)
        if serious != self.findings:
            self.findings = serious
            self.findings_changed.emit()

    def _add_finding(self, finding: Diagnostic) -> None:
        if finding not in self.findings:
            self._set_findings((*self.findings, finding))
            self.diagnostic.emit(finding)

    def _recheck(self) -> None:
        """Find out which mistakes an edit has corrected."""
        try:
            netlist = NetlistGenerator(self._document.project).generate()
        except ModelError:
            return  # reported when the user runs it
        self._set_findings([*netlist.diagnostics, *check(self._document.project, netlist)])
        self.findings_changed.emit()  # even the same mistakes may have moved

    def run(self) -> bool:
        """Run the analyses on the sheet, or an operating point if there are none."""
        self._last_start = self.run
        netlist = self._prepare()
        if netlist is None:
            return False
        try:
            probe = ProbeMap(self._document.project.root_sheet, netlist)
            tolerances = part_tolerances(self._document.project.root_sheet, netlist)
            plan = AnalysisPlan(netlist, probe.saved_vectors, tolerances, _signal_names(netlist, probe))
        except AnalysisError as exc:
            self.log.emit(str(exc), Severity.ERROR)
            return False
        for warning in plan.warnings:
            self.log.emit(warning, Severity.WARNING)
        if plan.is_default:
            self.log.emit("No analysis is specified, so the operating point is calculated.", Severity.INFO)
        if plan.count > 1:
            self.log.emit(f"Starting {plan.count} runs.", Severity.INFO)
        self.planned.emit(plan.groups)
        self._begin(netlist, probe, accepts_changes=plan.count == 1)
        self._plan, self._report, self._runs = plan, Report(plan, self._document.project.folder, netlist.body), Schedule(plan)
        self._start_next()
        return True

    def restart(self) -> bool:
        """Start again in the same way as last time."""
        return self._last_start()

    def _start_next(self) -> None:
        """Start the next run of the series, or finish it."""
        assert self._runs is not None
        try:
            item = self._runs.take()
        except AnalysisError as exc:
            self.log.emit(str(exc), Severity.ERROR)
            item = None
        if item is None:
            self._finish()
            return
        self._number, job = item
        self._run_count += 1
        self._run_began = time.perf_counter()
        self._start_planned(job, RunOptions(save=job.save, keep=job.keep))

    def _share_runs(self) -> bool:
        """Let several processes do the rest of the series, if that is faster."""
        assert self._runs is not None and self._plan is not None
        left, duration = self._plan.count - self._run_count, time.perf_counter() - self._run_began
        if not self.may_share or not is_worthwhile(left, duration):
            return False
        names = self._names

        def make(job: Job, plots: Sequence[PlotData]) -> list[Dataset]:
            return [Dataset(plot, job.analysis, job.step, names, job.replacements, job.nominal) for plot in plots]

        pool = shared_pool()
        self._series = Series(self._runs, pool, make, self.doctor_enabled)
        self.log.emit(f"The other runs are shared between {min(pool.size, left)} processes.", Severity.INFO)
        self._series_timer.start()
        return True

    def _watch_series(self) -> None:
        """Take in the runs that other processes have carried out."""
        series, report = self._series, self._report
        if series is None or report is None:
            self._series_timer.stop()
            return
        try:
            finished = series.advance()
        except LostError as exc:
            self.log.emit(f"{exc}. The runs are carried out one by one instead.", Severity.WARNING)
            self.may_share = False
            self._end_series()
            self._start_next()
            return
        except AnalysisError as exc:
            self.log.emit(str(exc), Severity.ERROR)
            series.cancel()
            self._end_series()
            self._finish()
            self._publish_state()
            return
        for run in finished:
            self._run_count += 1
            self._datasets += run.results
            for text in run.remarks:
                self.log.emit(f"{text}. Check that the accuracy is good enough", Severity.WARNING)
            if run.error:
                self.log.emit(run.error, Severity.ERROR)
            for text, severity in report.add(run.results):
                self.log.emit(text, severity)
        if finished:
            self.progress.emit(100 * self._run_count / self._plan.count if self._plan is not None else 100.0)
        if series.is_done:
            self._end_series()
            self._finish()
            self._publish_state()
        if finished:
            self.results_changed.emit()

    def _end_series(self) -> None:
        self._series = None
        self._series_timer.stop()
        self._idle_timer.start()

    def _start_planned(self, job: Job, options: RunOptions) -> None:
        self._untreated, self._options, self._remedies, self._taken = job, options, None, []
        self._was_altered = False
        self._start(job, options)

    def _start(self, job: Job, options: RunOptions) -> None:
        self._messages = []
        self._pace = Pace(job.lines) if options.speed is None else None
        self._pace_timer.start()
        self._job, self._job_first = job, len(self._datasets)
        self._awaited += 1
        self._engine.start(job.lines, options)

    def _finish(self) -> None:
        """Sum up what the runs have given."""
        report, self._report, self._runs, self._job = self._report, None, None, None
        if report is not None:
            self.measured = [values for values in report.measured if values]
            messages, tables = report.finish(self._datasets)
            for text, severity in messages:
                self.log.emit(text, severity)
            for data in [data for data in self._datasets if data.kind == ".fra"]:
                self._datasets.remove(data)
                data.close()
            self._datasets += tables

    def start_realtime(self, step: float, speed: float) -> bool:
        """Run continuously; ``speed`` is simulated seconds per second."""
        if not (step > 0 and speed > 0):
            self.log.emit("The time step and the speed must be positive.", Severity.ERROR)
            return False
        self._last_start = lambda: self.start_realtime(step, speed)
        netlist = self._prepare()
        if netlist is None:
            return False
        probe = ProbeMap(self._document.project.root_sheet, netlist)
        self._begin(netlist, probe, accepts_changes=True)
        lines = tuple(realtime_deck(netlist.lines, step))
        options = RunOptions(speed=speed, ring_rows=REALTIME_ROWS, save=probe.saved_vectors)
        self._start_planned(Job(lines, ".tran (real time)"), options)
        return True

    def _prepare(self) -> Netlist | None:
        netlist = self.netlist()
        if netlist is None or any(item.severity is Severity.ERROR for item in netlist.diagnostics):
            return None
        if not netlist.element_names:
            self.log.emit("There is nothing to simulate on the top-level sheet.", Severity.WARNING)
            return None
        if not self.may_run(without_commands(netlist.lines)):
            self.log.emit("The simulation was not started, as the code in the circuit has not been approved.", Severity.WARNING)
            return None
        return netlist

    def _begin(self, netlist: Netlist, probe: ProbeMap, accepts_changes: bool) -> None:
        self._discard_results()
        self._active = netlist
        self._accepts_changes = accepts_changes
        self._probe = probe
        self._names = _signal_names(netlist, probe)
        self._run_count = 0

    def _discard_results(self, engine_stopped: bool = False) -> None:
        old, self._datasets = self._datasets, []
        self.measured = []
        is_writing = self._engine.state in (SimulationState.RUNNING, SimulationState.PAUSED) and not engine_stopped
        in_use = {id(data) for data in old[self._job_first :]} if is_writing else set()
        if self._series is not None:
            self._series.cancel()
            self._end_series()
        self._runs = self._report = self._job = None
        self._job_first = 0
        self.results_changed.emit()  # nobody may read the old results from here on
        for data in old:
            if id(data) in in_use and not isinstance(data, TableDataset):
                data.plot.is_kept = False  # the engine still writes to it, and will close it
            else:
                data.close()

    def close(self) -> None:
        """Shut the engine down and release all results."""
        self._pace_timer.stop()
        self._check_timer.stop()
        self._engine.shut_down()
        self._discard_results(engine_stopped=True)
        self._idle_timer.stop()
        release_pool()

    def toggle_pause(self) -> None:
        """Pause or continue."""
        if self._series is not None:
            # Runs in progress go on to their end, but no more are started.
            self._series.is_held = not self._series.is_held
            self._publish_state()
        elif self.state is SimulationState.RUNNING:
            self._engine.pause()
        elif self.state is SimulationState.PAUSED:
            self._engine.resume()

    def stop(self) -> None:
        """End the simulation, keeping its results."""
        if self.is_active:
            if self._series is not None:
                self._series.cancel()
                self._end_series()
                self._finish()
            elif self._run_count > 1:
                self._finish()  # the present run is dropped from the summary
            self._engine.stop()
            self._publish_state()

    # -- engine events ---------------------------------------------------------------- #

    def _on_log(self, text: str, _is_error: bool) -> None:
        if len(self._messages) < _MOST_MESSAGES:
            self._messages.append(text)
        # Much of what ngspice sends to the error stream is ordinary information.
        severity = Severity.ERROR if is_error_message(text) else Severity.INFO
        if severity is Severity.ERROR or self._run_count <= 1:  # once is enough for a series
            self.log.emit(text, severity)

    def _on_progress(self, percent: float) -> None:
        total = self._plan.count if self._plan is not None and self._runs is not None else 1
        self.progress.emit((100 * max(0, self._run_count - 1) + percent) / total)

    def _on_loaded(self, accepted: bool) -> None:
        self._awaited -= 1
        if self._awaited == 0:
            self._is_retrying = False
            if not accepted:
                self._explain_failure()
                self._finish()
                self._publish_state()

    def _on_plot(self, plot: PlotData) -> None:
        # What arrives while a start is awaited belongs to the previous run.
        if self._awaited or self._job is None or any(plot is known for known in self.plots[self._job_first :]):
            return
        plot.is_kept = True
        job = self._job
        self._datasets.append(Dataset(plot, job.analysis, job.step, self._names, job.replacements, job.nominal))
        self.results_changed.emit()

    def _on_state(self, state: SimulationState) -> None:
        if not self._awaited and self._job is not None:
            if state is SimulationState.FINISHED:
                self._on_run_finished()
            elif state is SimulationState.FAILED and not self._treat():
                self._explain_failure()
                self._continue(None)
        self._publish_state()
        self.results_changed.emit()

    def _on_run_finished(self) -> None:
        results = self._datasets[self._job_first :]
        if self._taken:
            self._report_cure()
        if self._run_count <= 1 and self._active is not None:
            for data in results:
                if not data.is_complex and len(data) and data.kind in (".op", ".tran"):
                    last = {name: float(data.plot.read(name, len(data) - 1)[-1]) for name in data.plot.vectors}
                    last.pop(data.plot.scale or "", None)
                    if (finding := implausible(last, self._active)) is not None:
                        self._add_finding(finding)
                        break
        if self._report is not None:
            for text, severity in self._report.add(results):
                self.log.emit(text, severity)
        self._continue(results[0] if results else None)

    def _continue(self, result: Dataset | None) -> None:
        self._job = None
        if self._runs is not None:
            self._runs.give(self._number, result)
            if not self._share_runs():
                self._start_next()

    def _publish_state(self) -> None:
        if self.state is not self._reported_state:
            self._reported_state = self.state
            self.state_changed.emit(self.state)

    # -- convergence -------------------------------------------------------------------- #

    def _on_failed(self, text: str) -> None:
        if not self._is_retrying:  # otherwise it is about the attempt before
            self.log.emit(text, Severity.ERROR)

    def _explain_failure(self) -> None:
        """Tell in plain words why ngspice gave up."""
        if self._active is not None and (finding := explain("\n".join(self._messages), self._active)) is not None:
            self._add_finding(finding)

    def _treat(self, is_slow: bool = False) -> bool:
        """Try the next thing that may get the present run going; returns False if there is none."""
        job = self._untreated
        messages = "\n".join(self._messages)
        if not self.doctor_enabled or job is None or self._was_altered:
            return False
        if self._remedies is None:
            if not is_slow and not is_convergence_problem(messages):
                return False
            self._remedies = treatments(job.lines, "" if is_slow else messages)
            if is_slow:  # what helps to find a starting point does not help here
                self._remedies = [item for item in self._remedies if item.directive]
            what = "The simulation has almost stopped" if is_slow else "The simulation did not converge"
            self.log.emit(f"{what}. The Convergence Doctor tries other settings.", Severity.WARNING)
        if not self._remedies:
            if self._taken:
                self.log.emit("The Convergence Doctor found nothing that helps.", Severity.WARNING)
            return False
        treatment = self._remedies.pop(0)
        self._taken.append(treatment)
        self.log.emit(f"Convergence Doctor: {treatment.text}.", Severity.INFO)
        self._drop_present_results()
        self._is_retrying = True
        self._start(replace(job, lines=treatment.lines), self._options)
        return True

    def _drop_present_results(self) -> None:
        """Forget what the failed attempt has recorded."""
        dropped = self._datasets[self._job_first :]
        del self._datasets[self._job_first :]
        self.results_changed.emit()
        is_writing = self._engine.state in (SimulationState.RUNNING, SimulationState.PAUSED)
        for data in dropped:
            if is_writing:
                data.plot.is_kept = False
            else:
                data.close()

    def _report_cure(self) -> None:
        taken, self._taken = self._taken, []
        directive = taken[-1].directive
        fixes = (Fix(FixKind.DIRECTIVE, "Keep these settings", self._document.project.root, text=directive),) if directive else ()
        text = f"The simulation succeeded with {'; and '.join(item.text for item in taken)}. Check that the accuracy is good enough"
        if self._run_count <= 1:
            self.diagnostic.emit(Diagnostic(Severity.WARNING, text, topic="timestep", fixes=fixes))

    def _watch_pace(self) -> None:
        """Notice a transient whose time step has collapsed."""
        state = self._engine.state
        if self._awaited:
            return
        if self._pace is None or state not in (SimulationState.RUNNING, SimulationState.PAUSED):
            self._pace_timer.stop()
            return
        plots = [plot for plot in self.plots[self._job_first :] if plot.scale == "time"]
        if state is SimulationState.PAUSED or not plots:
            self._pace.pause()
            return
        rows = len(plots[-1])
        times = plots[-1].read("time", max(0, rows - 1), rows)
        if len(times) and self._pace.is_stuck(time.monotonic(), float(times[-1]), rows) and not self._treat(is_slow=True):
            self._pace = None  # say it once
            fix = Fix(FixKind.DIRECTIVE, "Use Gear integration", self._document.project.root, text=GEAR)
            text = "The simulation has almost stopped, because the time step has become very small"
            self._add_finding(Diagnostic(Severity.WARNING, text, topic="slow", fixes=() if self._taken else (fix,)))

    # -- edits --------------------------------------------------------------------------- #

    def _on_replaced(self) -> None:
        self.stop()
        self._active = self._probe = None
        self._discard_results()
        self._set_findings(())

    def _on_edit(self, _sheet: str = "") -> None:
        """Find out whether the results still hold, or can be made to."""
        if self.findings:
            self._check_timer.start()
        if self._active is None:
            return
        had_results = self._probe is not None
        self._probe = None
        try:
            netlist = NetlistGenerator(self._document.project).generate()
        except ModelError:
            netlist = None  # reported when the user runs it
        if netlist is not None:
            changes = live_changes(self._active, netlist)
            in_progress = self.is_active or self.state is SimulationState.READY
            if changes and in_progress and self._accepts_changes:
                self._engine.alter(*changes)
                self._was_altered = True
                self._active = netlist
                changes = []
            if changes == []:
                self._probe = ProbeMap(self._document.project.root_sheet, netlist)
        if had_results and self._probe is None and self.is_active:
            self.log.emit("The circuit has changed. Restart the simulation to include the change.", Severity.WARNING)
        self.results_changed.emit()

    def _on_tuned(self, _sheet: str, _component_id: str, is_electrical: bool) -> None:
        if is_electrical:
            self._on_edit()

    # -- instruments ------------------------------------------------------------------------- #

    def pin_net(self, component_id: str, pin_number: int) -> str | None:
        """Return the net at a pin in the simulation; None without valid results."""
        if self._active is None or self._probe is None:
            return None
        return self._active.pin_nets.get(PinRef(component_id, pin_number))

    def element_name(self, component_id: str) -> str | None:
        """Return the SPICE name of a part in the simulation."""
        return self._active.element_names.get(component_id) if self._active is not None and self._probe is not None else None

    def pin_terms(self, component_id: str, pin_number: int) -> Terms | None:
        """Return the vectors that give the current into a pin."""
        return self._probe.pin_current(component_id, pin_number) if self._probe is not None else None

    def time_range(self) -> tuple[float, float] | None:
        """Return the first and last time of the transient data at hand."""
        for data in reversed(self._sources()):
            if data.plot.scale == "time":
                times = [data.plot.read("time", row, row + 1) for row in (data.first, len(data) - 1)]
                return (float(times[0][0]), float(times[1][0])) if len(times[0]) and len(times[1]) else None
        return None

    def recent(
        self, vectors: Iterable[str], span: float, end: float | None = None
    ) -> tuple[FloatArray, dict[str, FloatArray]] | None:
        """Return the last ``span`` seconds of some vectors, up to ``end``.

        Vectors that do not exist are left out. If there is no transient, the
        latest values are returned as a single point at time zero.
        """
        if self._probe is None:
            return None
        sources = self._sources()
        wanted = list(dict.fromkeys(vectors))
        for data in reversed(sources):
            if data.plot.scale == "time":
                t, found = data.plot.window([name for name in wanted if name in data.plot], span, end)
                found |= {GROUND_NET: np.zeros(len(t))} if GROUND_NET in wanted else {}
                return t, found
        if not sources:
            return None
        plot = sources[-1].plot
        values = {name: plot.read(name, len(plot) - 1) for name in wanted if name in plot}
        return np.zeros(1), values | ({GROUND_NET: np.zeros(1)} if GROUND_NET in wanted else {})

    # -- probing ---------------------------------------------------------------------------- #

    def value(self, vector: str) -> float:
        """Return the latest value of a real vector; KeyError if unavailable."""
        for data in reversed(self._sources()):
            if vector in data.plot:
                return float(data.plot.read(vector, len(data) - 1)[-1])
        raise KeyError(vector)

    def _sources(self) -> list[Dataset]:
        """Return the results that values on the sheet are taken from.

        If parts were varied, those are the results of the circuit as drawn.
        """
        found = [data for data in self._datasets if hasattr(data, "plot") and not data.is_complex and len(data)]
        return [data for data in found if data.nominal] or found

    def voltage(self, net_name: str) -> float:
        """Return the latest voltage of a top-level net; KeyError if unavailable."""
        return 0.0 if net_name == GROUND_NET else self.value(net_name)

    def probe(self, scene: SchematicScene, position: QPointF) -> str:
        """Return what to show at a place: net name, voltage, current, power."""
        item = scene.item_at(position)
        on_top = self._probe is not None and scene.sheet_name == self._document.project.root
        probe = self._probe if on_top else None
        if isinstance(item, WireItem):
            net = scene.connectivity.net_of_wire(item.item_id)
            lines = [self._describe_net(net, probe)]
            if probe is not None:
                point = Point(round(position.x()), round(position.y()))
                found = probe.wire_current(item.item_id, point)
                if found is not None:
                    lines += self._describe_wire_current(*found)
            return "\n".join(lines)
        if isinstance(item, LabelItem):
            return self._describe_net(scene.connectivity.net_of_label(item.item_id), probe)
        if isinstance(item, ComponentItem):
            return self._describe_component(scene, item.component, position, probe)
        return ""

    def signal_at(self, scene: SchematicScene, position: QPointF) -> str:
        """Return the expression to plot for a place, such as ``V(out)`` or ``I(R1)``."""
        item = scene.item_at(position)
        if scene.sheet_name != self._document.project.root or item is None:
            return ""
        net: Net | None = None
        if isinstance(item, WireItem):
            net = scene.connectivity.net_of_wire(item.item_id)
        elif isinstance(item, LabelItem):
            net = scene.connectivity.net_of_label(item.item_id)
        elif isinstance(item, ComponentItem):
            component, nets = item.component, scene.connectivity
            near = [pin for pin, at in component.pin_positions()
                    if max(abs(at.x - position.x()), abs(at.y - position.y())) <= _PIN_REACH]  # fmt: skip
            if component.symbol.kind is SymbolKind.GROUND or not component.symbol.pins:
                return ""
            pins = component.symbol.ordered_pins
            if len(pins) == 2:
                return f"I({component.reference})"
            pin = near[0] if near else pins[0]
            if f"{component.reference}:{pin.name}".casefold() in self._names.currents:
                return f"I({component.reference}:{pin.name})"
            net = nets.net_of_pin(component.id, pin.number)
        if net is None or net.is_bus:
            return ""
        is_digital = any(net.name.casefold() in plot.digital for plot in self.plots)
        return f"dig({net.name})" if is_digital else f"V({net.name})"

    def annotations(self, scene: SchematicScene) -> list[tuple[QPointF, str]]:
        """Return the operating point as texts to write on the sheet.

        Without an ``.op`` analysis the latest values are used, so during a
        transient simulation the numbers follow it.
        """
        estimate = self.estimate if self._probe is None else None
        probe = self._probe if estimate is None else estimate[0]
        if not self.shows_operating_point or probe is None or scene.sheet_name != self._document.project.root:
            return []
        source = next((data for data in self._sources() if data.kind == ".op"), None)

        def value(vector: str) -> float:
            if estimate is not None:
                return estimate[1][vector.casefold()]
            return self.value(vector) if source is None else float(source.plot.read(vector)[-1])

        found: list[tuple[QPointF, str]] = []
        sheet = scene.sheet
        for net in scene.connectivity.nets:
            if net.is_ground:
                continue
            wires = [sheet.wires[key] for key in net.wire_ids]
            try:
                text = _rounded(value(net.name), 1e-9, "V")
            except KeyError:
                continue
            if wires:
                wire = max(wires, key=lambda wire: wire.start.manhattan(wire.end))
                middle = QPointF((wire.start.x + wire.end.x) / 2, (wire.start.y + wire.end.y) / 2)
                beside = -14 - _text_width(text) if net.label_ids else 4  # a label is written on the right
                found.append((middle + (QPointF(-14, -9) if wire.is_horizontal else QPointF(beside, 0)), text))
            elif net.pins:
                ref = next(iter(net.pins))
                at = sheet.components[ref.component_id].pin_position(ref.pin_number)
                found.append((QPointF(at.x + 4, at.y), text))
        for component in sheet.components.values():
            if len(component.symbol.pins) != 2 or not (terms := probe.pin_current(component.id, 1)):
                continue
            try:
                text = _rounded(evaluate(terms, value), 1e-15, "A")
            except KeyError:
                continue
            at, width = component.position, _text_width(text)
            first, second = (component.pin_position(number) for number in (1, 2))
            # Upright parts have their texts on the right, others above and below.
            is_upright = abs(first.y - second.y) >= abs(first.x - second.x)
            found.append((QPointF(at.x - 10 - width, at.y) if is_upright else QPointF(at.x - width / 2, at.y + 38), text))
        return found

    def _describe_net(self, net: Net, probe: ProbeMap | None) -> str:
        if net.is_bus:
            return f"bus {net.name}" if net.name else "bus without a name"
        name = "ground" if net.is_ground else net.name
        if probe is None:
            return name
        try:
            return f"V({name}) = {format_quantity(self.voltage(net.name), 'V')}"
        except KeyError:
            return name

    def _describe_wire_current(self, terms: tuple[tuple[str, int], ...], direction: Point) -> list[str]:
        try:
            current = evaluate(terms, self.value)
        except KeyError:
            return []
        dx, dy = (direction.x, direction.y) if current >= 0 else (-direction.x, -direction.y)
        arrow = ("\u2192" if dx > 0 else "\u2190") if abs(dx) >= abs(dy) else ("\u2193" if dy > 0 else "\u2191")
        return [f"I {arrow} {format_quantity(abs(current), 'A')}"]

    def _describe_component(
        self, scene: SchematicScene, component: Component, position: QPointF, probe: ProbeMap | None
    ) -> str:
        nets = {pin.number: scene.connectivity.net_of_pin(component.id, pin.number) for pin in component.symbol.pins}
        for pin, at in component.pin_positions():
            if max(abs(at.x - position.x()), abs(at.y - position.y())) <= _PIN_REACH:
                lines = [self._describe_net(nets[pin.number], probe)]
                if probe is not None and (current := self._pin_current(probe, component, pin.number)) is not None:
                    lines.append(f"I({component.reference}:{pin.name}) = {format_quantity(current, 'A')}")
                return "\n".join(lines)
        if probe is None or not nets:
            return ""
        lines = [component.reference]
        currents = {pin.number: self._pin_current(probe, component, pin.number) for pin in component.symbol.pins}
        try:
            voltages = {number: self.voltage(net.name) for number, net in nets.items()}
        except KeyError:
            return ""
        if len(nets) == 2:
            lines.append(f"V = {format_quantity(voltages[1] - voltages[2], 'V')}")
            if (current := currents[1]) is not None:
                lines.append(f"I = {format_quantity(current, 'A')}")
        else:
            for pin in component.symbol.ordered_pins:
                if (current := currents[pin.number]) is not None:
                    lines.append(f"I({pin.name}) = {format_quantity(current, 'A')}")
        known = [voltages[number] * current for number, current in currents.items() if current is not None]
        if len(known) == len(currents):
            lines.append(f"P = {format_quantity(sum(known), 'W')}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _pin_current(self, probe: ProbeMap, component: Component, pin_number: int) -> float | None:
        terms = probe.pin_current(component.id, pin_number)
        try:
            return None if terms is None else evaluate(terms, self.value)
        except KeyError:
            return None


def _signal_names(netlist: Netlist, probe: ProbeMap) -> SignalNames:
    currents, labels = probe.current_names()
    return SignalNames({net.casefold(): net for net in netlist.pin_nets.values()}, currents, labels)


def _rounded(value: float, smallest: float, unit: str) -> str:
    """Format a value, taking what is only numerical noise as zero."""
    return format_quantity(value if abs(value) >= smallest else 0.0, unit)


def _text_width(text: str) -> float:
    return 5.0 * len(text) + 4


def describe(item: Diagnostic) -> str:
    """Return a diagnostic as a line for the log."""
    place = f" (at {item.position.x}, {item.position.y})" if item.position is not None else ""
    return f"{item.message}{place}"
