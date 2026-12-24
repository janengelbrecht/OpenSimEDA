"""Runs independent simulations at the same time, one on each processor core.

:class:`WorkerPool` has the processes, and :class:`Series` hands the runs of an
analysis plan out to them. Results are always delivered in the order of the
plan, and each run is calculated in the same way as it would be alone. So the
numbers do not depend on how many processes there are, or on which is fastest.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from core.analysis.dataset import Dataset
from core.analysis.plan import Job, Schedule
from core.code.security import approved
from core.engine import resources
from core.engine.bindings import NgspiceError
from core.engine.buffers import FileStore
from core.engine.session import DigitalEvents, PlotData
from core.engine.worker import READY, empty_view, parse_answer

_ROOT = Path(__file__).resolve().parent.parent
_START_COST = 2.0  # seconds of work that starting the processes must save to be worth it
_WARM_COST = 0.3
_SMALL_FILE = 256 * 1024
_ATTEMPTS = 2


@dataclass
class Outcome:
    """What has become of one run."""

    number: int
    plots: tuple[PlotData, ...] = ()
    remarks: tuple[str, ...] = ()
    error: str = ""
    is_lost: bool = False
    """Whether the process could not even be started."""


@dataclass
class _Task:
    number: int
    request: dict[str, Any]
    generation: int


@dataclass
class _Worker:
    process: subprocess.Popen[str] | None = None
    thread: threading.Thread = field(default_factory=threading.Thread)
    is_busy: bool = False


class WorkerPool:
    """Processes that each have an ngspice of their own.

    They are started when there is something for them to do, and stay for the
    next time. All methods must be called from one thread.

    Args:
        size: How many processes to use at most.
        command: How to start one.
    """

    def __init__(self, size: int, command: Sequence[str] = (sys.executable, "-m", "core.engine.worker")) -> None:
        if size < 1:
            raise ValueError("a pool needs at least one process")
        self.size = size
        self._command = list(command)
        self._tasks: queue.SimpleQueue[_Task | None] = queue.SimpleQueue()
        self._outcomes: queue.SimpleQueue[tuple[int, Outcome]] = queue.SimpleQueue()
        self._generation = 0
        self._lock = threading.Lock()
        self._folder: tempfile.TemporaryDirectory[str] | None = None
        self._workers: list[_Worker] = []
        self._is_closed = False
        self.last_used = time.monotonic()

    @property
    def is_warm(self) -> bool:
        """Whether the processes are running already."""
        return sum(worker.process is not None and worker.process.poll() is None for worker in self._workers) >= self.size

    def submit(self, number: int, job: Job, heals: bool = True) -> None:
        """Queue a run. ``number`` identifies it in the :class:`Outcome`."""
        if self._is_closed:
            raise NgspiceError("the processes have been closed")
        if self._folder is None:
            self._folder = resources.new_folder()
        request = {"lines": job.lines, "save": job.save, "keep": job.keep, "heals": heals,
                   "approved": sorted(approved()), "folder": self._folder.name}  # fmt: skip
        self._tasks.put(_Task(number, request, self._generation))
        self.last_used = time.monotonic()
        if len(self._workers) < self.size and not self._tasks.empty():
            worker = _Worker()
            worker.thread = threading.Thread(target=self._drive, args=(worker,), daemon=True)
            self._workers.append(worker)
            worker.thread.start()

    def collect(self, timeout: float = 0.0) -> list[Outcome]:
        """Return the runs that have ended, after waiting for one for up to ``timeout`` seconds."""
        found: list[Outcome] = []
        while True:
            try:
                generation, outcome = self._outcomes.get(block=not found and timeout > 0, timeout=timeout or None)
            except queue.Empty:
                break
            if generation == self._generation:
                found.append(outcome)
            else:
                _close(outcome.plots)
        if found:
            self.last_used = time.monotonic()
        return found

    def cancel(self) -> None:
        """Drop all runs, also those in progress."""
        with self._lock:
            self._generation += 1
            while True:
                try:
                    if (task := self._tasks.get_nowait()) is None:
                        self._tasks.put(None)
                        break
                except queue.Empty:
                    break
            for worker in self._workers:
                if worker.is_busy and worker.process is not None:
                    worker.process.kill()
        self.collect()

    def close(self) -> None:
        """End the processes. Results that were handed out stay valid."""
        if self._is_closed:
            return
        self.cancel()
        self._is_closed = True
        for _ in self._workers:
            self._tasks.put(None)
        for worker in self._workers:
            worker.thread.join(10)
        self.collect()
        self._folder = None  # results that still use it hold it as well

    # -- threads ----------------------------------------------------------------- #

    def _drive(self, worker: _Worker) -> None:
        """Feed one process. This is the only thread that talks to it."""
        while (task := self._tasks.get()) is not None:
            outcome = Outcome(task.number, error="ngspice ended unexpectedly")
            for _ in range(_ATTEMPTS):
                with self._lock:
                    if task.generation != self._generation:
                        break
                    worker.is_busy = True
                try:
                    if self._start(worker):
                        outcome = self._ask(worker, task)
                        break
                except _NotStarted as exc:
                    outcome = Outcome(task.number, error=str(exc), is_lost=True)
                    break
                except OSError:
                    self._end(worker)  # it has crashed; perhaps an earlier run is to blame
            worker.is_busy = False
            self._outcomes.put((task.generation, outcome))
        self._end(worker, politely=True)

    def _start(self, worker: _Worker) -> bool:
        if worker.process is not None and worker.process.poll() is None:
            return True
        self._end(worker)
        environment = {**os.environ, resources.PROCESSORS_VARIABLE: "1", "PYTHONIOENCODING": "utf-8"}
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, (str(_ROOT), environment.get("PYTHONPATH", ""))))
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            worker.process = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env=environment, creationflags=flags,
            )  # fmt: skip
        except OSError as exc:
            raise _NotStarted(f"a process for simulations could not be started: {exc}") from exc
        try:
            answer = self._read(worker)
        except OSError as exc:
            raise _NotStarted("a process for simulations ended as soon as it was started") from exc
        if answer.get("id") != READY or answer.get("error"):
            raise _NotStarted(answer.get("error", "a process for simulations did not answer as expected"))
        return True

    @staticmethod
    def _read(worker: _Worker) -> dict[str, Any]:
        assert worker.process is not None and worker.process.stdout is not None
        for line in worker.process.stdout:
            if (answer := parse_answer(line)) is not None:
                return answer
        raise ConnectionError("the process has ended")

    def _ask(self, worker: _Worker, task: _Task) -> Outcome:
        assert worker.process is not None and worker.process.stdin is not None
        worker.process.stdin.write(json.dumps({"id": task.number, **task.request}) + "\n")
        worker.process.stdin.flush()
        answer = self._read(worker)
        if "error" in answer:
            return Outcome(task.number, error=answer["error"])
        plots = tuple(self._open(item) for item in answer["plots"])
        return Outcome(task.number, plots, tuple(answer["remarks"]))

    @staticmethod
    def _end(worker: _Worker, politely: bool = False) -> None:
        process, worker.process = worker.process, None
        if process is None:
            return
        try:
            if politely and process.poll() is None and process.stdin is not None:
                process.stdin.write("quit\n")
                process.stdin.flush()
                process.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass  # it is ended below
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    continue  # what was left to write has no reader

    def _open(self, item: dict[str, Any]) -> PlotData:
        """Return a plot whose numbers a process has written."""
        folder = self._folder
        assert folder is not None
        path = Path(folder.name) / item["file"]
        rows, vectors = item["rows"], item["vectors"]
        width = len(vectors) * (2 if item["is_complex"] else 1)
        size = rows * width * 8
        on_close: Callable[[], None]
        if rows == 0:
            path.unlink(missing_ok=True)
            store = FileStore([empty_view()] * width)
        elif size <= _SMALL_FILE and resources.memory.take(size):
            table = np.fromfile(path, dtype=np.float64).reshape(width, rows)
            path.unlink(missing_ok=True)
            store = FileStore(list(table), on_close=lambda: resources.memory.give_back(size))
        else:
            table = np.memmap(path, dtype=np.float64, mode="r", shape=(width, rows))

            def on_close(folder: tempfile.TemporaryDirectory[str] = folder) -> None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    return  # still being read; it goes with the folder

            store = FileStore([table[column] for column in range(width)], on_close=on_close)
        plot = PlotData(item["name"], item["title"], vectors, item["is_complex"], store)
        plot.digital = {node: DigitalEvents(np.array(times, dtype=float), tuple(values)) for node, (times, values) in item["digital"].items()}
        plot.is_kept = True
        return plot


class _NotStarted(NgspiceError):
    """There is no use in trying again."""


def _close(plots: Sequence[PlotData]) -> None:
    for plot in plots:
        plot.close()


# --------------------------------------------------------------------------- #
# The pool of this program
# --------------------------------------------------------------------------- #

_shared: WorkerPool | None = None


def shared_pool() -> WorkerPool:
    """Return the processes that all simulations of this program share."""
    global _shared
    size = resources.processors()
    if _shared is None or _shared.size != size:
        release_pool()
        _shared = WorkerPool(size)
    return _shared


def release_pool(idle_for: float = 0.0) -> None:
    """End the processes, if they have had nothing to do for some seconds."""
    global _shared
    if _shared is not None and time.monotonic() - _shared.last_used >= idle_for:
        pool, _shared = _shared, None
        pool.close()


atexit.register(release_pool)


def is_worthwhile(runs: int, seconds: float) -> bool:
    """Tell whether several processes would be faster.

    Args:
        runs: How many runs there are left.
        seconds: How long one of them takes.
    """
    size = resources.processors()
    if size < 2 or runs < 2:
        return False
    is_warm = _shared is not None and _shared.size == size and _shared.is_warm
    saved = runs * seconds * (1 - 1 / min(size, runs))
    return saved > (_WARM_COST if is_warm else _START_COST)


# --------------------------------------------------------------------------- #
# Series
# --------------------------------------------------------------------------- #


@dataclass
class Finished:
    """One run of a series, delivered in its turn."""

    job: Job
    results: list[Dataset]
    remarks: tuple[str, ...]
    error: str


class LostError(NgspiceError):
    """The processes do not work. The runs are to be carried out in this process instead."""


class Series:
    """Carries out what is left of a schedule in several processes.

    Args:
        schedule: The runs.
        pool: The processes. They must have nothing else to do.
        make: Turns the plots of a run into results.
        heals: Whether other settings may be tried when a run does not converge.
    """

    def __init__(
        self, schedule: Schedule, pool: WorkerPool, make: Callable[[Job, Sequence[PlotData]], list[Dataset]], heals: bool = True
    ) -> None:
        self._schedule = schedule
        self._pool = pool
        self._make = make
        self._heals = heals
        self._jobs: dict[int, Job] = {}  # handed out, and not delivered yet
        self._early: dict[int, Outcome] = {}  # ended before their turn
        self.is_held = False
        """Set it to start no more runs for the time being."""

    @property
    def is_done(self) -> bool:
        """Whether everything has been delivered."""
        return not self._jobs and self._schedule.is_done

    def advance(self, timeout: float = 0.0) -> list[Finished]:
        """Hand out runs, and return those whose turn it is to be delivered.

        Raises:
            AnalysisError: if the results so far do not allow the analysis to go on.
            LostError: if the processes cannot be used. What was handed out is
                given back to the schedule.
        """
        self._hand_out()
        for outcome in self._pool.collect(timeout if self._jobs else 0.0):
            if outcome.is_lost:
                self._give_up()
                raise LostError(outcome.error)
            self._early[outcome.number] = outcome
        delivered = []
        while self._jobs and (number := min(self._jobs)) in self._early:
            job, outcome = self._jobs.pop(number), self._early.pop(number)
            results = self._make(job, outcome.plots)
            self._schedule.give(number, results[0] if results else None)
            delivered.append(Finished(job, results, outcome.remarks, outcome.error))
        self._hand_out()
        return delivered

    def _hand_out(self) -> None:
        # Not everything at once: a long series of large circuits would fill the memory.
        while not self.is_held and len(self._jobs) < 4 * self._pool.size and (item := self._schedule.take()) is not None:
            number, job = item
            self._jobs[number] = job
            self._pool.submit(number, job, self._heals)

    def _give_up(self) -> None:
        for outcome in self._early.values():
            _close(outcome.plots)
        self._pool.cancel()
        self._schedule.take_back(self._jobs)
        self._jobs, self._early = {}, {}

    def cancel(self) -> None:
        """Stop all runs, and drop those that were not delivered."""
        for outcome in self._early.values():
            _close(outcome.plots)
        self._jobs, self._early = {}, {}
        self._pool.cancel()
