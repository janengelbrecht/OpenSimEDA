"""Asynchronous Qt front end to ngspice.

:class:`SimulationEngine` lives in the UI thread. It forwards requests to a
worker in a dedicated :class:`QThread`, so no call ever blocks the UI. This is
the only module under ``core`` that depends on Qt.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace

from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot

from core.engine.bindings import NgspiceError, NgspiceLibrary
from core.engine.session import (
    Alteration,
    NgspiceSession,
    PlotData,
    RunOptions,
    SessionListener,
    SimulationState,
    realtime_deck,
)

logger = logging.getLogger(__name__)

_POLL_MS = 15
_ALTER_INTERVAL_MS = 100
_SHORT_RUN = 0.01
REALTIME_ROWS = 200_000


class _Relay(SessionListener):
    """Turns session events into signals; emitting is safe from any thread."""

    def __init__(self, worker: _Worker) -> None:
        self._worker = worker

    def on_log(self, text: str, is_error: bool) -> None:
        self._worker.log.emit(text, is_error)

    def on_progress(self, percent: float) -> None:
        self._worker.progress.emit(percent)

    def on_plot(self, plot: PlotData) -> None:
        self._worker.plot_started.emit(plot)

    def on_state(self, state: SimulationState) -> None:
        self._worker.state_changed.emit(state)


class _Worker(QObject):
    """Owns the session. All slots run in the engine's thread."""

    log = Signal(str, bool)
    progress = Signal(float)
    plot_started = Signal(object)
    state_changed = Signal(object)
    failed = Signal(str)
    loaded = Signal(bool)

    def __init__(self, library: NgspiceLibrary | None, compatibility: str) -> None:
        super().__init__()
        self._library = library
        self._compatibility = compatibility
        self._session: NgspiceSession | None = None
        self._poll_timer: QTimer | None = None
        self._alter_timer: QTimer | None = None
        self._pending: dict[tuple[str, str, bool], Alteration] = {}
        self._pending_lock = threading.Lock()
        self._starts_queued = 0

    # Called from the UI thread.
    def enqueue(self, changes: Sequence[Alteration]) -> bool:
        """Queue changes; return whether the worker must be told."""
        with self._pending_lock:
            was_empty = not self._pending
            for change in changes:
                earlier = self._pending.get(change.key)
                if earlier is not None and earlier.origin:
                    change = replace(change, origin=earlier.origin)  # it was never carried out
                self._pending[change.key] = change
            return was_empty and bool(changes)

    def announce_start(self) -> None:
        """Drop queued changes, which were meant for the previous circuit."""
        with self._pending_lock:
            self._pending.clear()
            self._starts_queued += 1

    def _guard(self, action: Callable[[NgspiceSession], None]) -> None:
        """Run an action on the session and report any error."""
        try:
            if self._session is None:
                self._session = NgspiceSession(self._library, _Relay(self), self._compatibility)
            action(self._session)
        except NgspiceError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            logger.exception("unexpected error in the simulation worker")
            self.failed.emit(f"internal error: {exc}")
        self._watch()

    def _watch(self) -> None:
        """Poll for completion only while something is running."""
        if self._poll_timer is None:
            self._poll_timer = QTimer(self)
            self._poll_timer.setInterval(_POLL_MS)
            self._poll_timer.timeout.connect(self._poll)
        running = self._session is not None and self._session.state is SimulationState.RUNNING
        if running and not self._poll_timer.isActive():
            self._poll_timer.start()
        elif not running:
            self._poll_timer.stop()

    @Slot()
    def _poll(self) -> None:
        def poll(session: NgspiceSession) -> None:
            session.poll()
            self._report_failure(session)

        self._guard(poll)

    def _report_failure(self, session: NgspiceSession) -> None:
        if session.state is SimulationState.FAILED:
            self.failed.emit("\n".join(session.errors) or "the simulation failed")

    @Slot(object, object)
    def start(self, lines: Sequence[str], options: RunOptions) -> None:
        def start(session: NgspiceSession) -> None:
            try:
                session.load(lines)
            except NgspiceError:
                self.loaded.emit(False)
                raise
            self.loaded.emit(True)
            session.run(options)
            # Most runs of a series are over before the first poll would come.
            if session.wait(_SHORT_RUN) is not SimulationState.RUNNING:
                self._report_failure(session)

        with self._pending_lock:
            self._starts_queued -= 1
        self._guard(start)

    @Slot()
    def pause(self) -> None:
        def pause(session: NgspiceSession) -> None:
            session.halt()

        self._guard(pause)

    @Slot()
    def resume(self) -> None:
        self._guard(lambda session: session.resume())

    @Slot()
    def stop(self) -> None:
        self._guard(lambda session: session.stop())

    @Slot()
    def apply_changes(self) -> None:
        """Apply queued changes, unless the last ones were very recent.

        Halting takes ngspice about 100 ms, so while a slider is dragged the
        changes are collected and the simulation gets time to run in between.
        """
        if self._alter_timer is None:
            self._alter_timer = QTimer(self)
            self._alter_timer.setSingleShot(True)
            self._alter_timer.setInterval(_ALTER_INTERVAL_MS)
            self._alter_timer.timeout.connect(self._apply_now)
        if not self._alter_timer.isActive():
            self._apply_now()

    @Slot()
    def _apply_now(self) -> None:
        with self._pending_lock:
            if self._starts_queued:
                return  # the changes are for the circuit about to be loaded
            changes = list(self._pending.values())
            self._pending.clear()
        if not changes:
            return

        def apply(session: NgspiceSession) -> None:
            for message in session.alter(changes):
                self.failed.emit(message)

        self._guard(apply)
        assert self._alter_timer is not None
        self._alter_timer.start()

    @Slot()
    def shut_down(self) -> None:
        """Release everything; runs in the worker thread before it ends."""
        for timer in (self._poll_timer, self._alter_timer):
            if timer is not None:
                timer.stop()
        session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except NgspiceError:
                logger.exception("ngspice did not shut down cleanly")


class SimulationEngine(QObject):
    """Runs simulations without blocking the UI.

    Requests return at once and are carried out in order. Results arrive as
    signals in the engine's own thread. Sample data is not sent as signals:
    keep the :class:`PlotData` from ``plot_started`` and read it when drawing.
    It stays valid until the next start, or until you close it yourself if you
    set its ``is_kept``.

    Signals:
        log: A line of output, and whether it came from the error stream.
        progress: Percentage done.
        plot_started: A :class:`PlotData` that is about to receive data.
        state_changed: The new :class:`SimulationState`.
        failed: A message for the user.
        loaded: Whether a circuit was accepted. There is exactly one for each
            start; what is reported before it belongs to the previous run.
    """

    log = Signal(str, bool)
    progress = Signal(float)
    plot_started = Signal(object)
    state_changed = Signal(object)
    failed = Signal(str)
    loaded = Signal(bool)

    _start = Signal(object, object)
    _pause = Signal()
    _resume = Signal()
    _stop = Signal()
    _apply = Signal()

    def __init__(
        self,
        library: NgspiceLibrary | None = None,
        compatibility: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = SimulationState.IDLE
        self._has_own_library = library is not None
        self._thread = QThread(self)
        self._thread.setObjectName("ngspice-engine")
        self._worker = _Worker(library, compatibility)
        self._worker.moveToThread(self._thread)
        self._start.connect(self._worker.start)
        self._pause.connect(self._worker.pause)
        self._resume.connect(self._worker.resume)
        self._stop.connect(self._worker.stop)
        self._apply.connect(self._worker.apply_changes)
        self._worker.log.connect(self.log)
        self._worker.progress.connect(self.progress)
        self._worker.plot_started.connect(self.plot_started)
        self._worker.failed.connect(self.failed)
        self._worker.loaded.connect(self.loaded)
        self._worker.state_changed.connect(self._on_state)
        self._thread.start()

    @property
    def has_own_library(self) -> bool:
        """Whether it was given an ngspice, which other processes would not have."""
        return self._has_own_library

    @property
    def state(self) -> SimulationState:
        """The latest reported state."""
        return self._state

    @Slot(object)
    def _on_state(self, state: SimulationState) -> None:
        self._state = state
        self.state_changed.emit(state)

    def start(self, lines: Sequence[str], options: RunOptions = RunOptions()) -> None:
        """Load a deck, as in ``Netlist.lines``, and run its analyses."""
        self._worker.announce_start()
        self._start.emit(list(lines), options)

    def start_realtime(
        self,
        lines: Sequence[str],
        step: float,
        speed: float = 1.0,
        save: tuple[str, ...] = (),
        ring_rows: int = REALTIME_ROWS,
    ) -> None:
        """Run continuously at ``speed`` simulated seconds per second.

        Only the latest ``ring_rows`` time points are kept.
        """
        self.start(realtime_deck(lines, step), RunOptions(speed=speed, ring_rows=ring_rows, save=save))

    def alter(self, *changes: Alteration) -> None:
        """Change values, live if a simulation is running.

        Call this as often as you like: if changes come faster than ngspice
        can take them, only the latest value of each parameter is used.
        """
        if self._worker.enqueue(changes):
            self._apply.emit()

    def pause(self) -> None:
        """Pause the simulation."""
        self._pause.emit()

    def resume(self) -> None:
        """Continue a paused simulation."""
        self._resume.emit()

    def stop(self) -> None:
        """End the simulation, keeping its data."""
        self._stop.emit()

    def shut_down(self) -> None:
        """Stop the simulation and the thread. Call before the application exits."""
        if not self._thread.isRunning():
            return
        QMetaObject.invokeMethod(self._worker, "shut_down", Qt.ConnectionType.BlockingQueuedConnection)
        self._thread.quit()
        self._thread.wait()
