"""Tests of the ngspice engine.

Tests that use the ``library`` fixture run on both the fake library and the
real one, so that the fake cannot drift away from what ngspice does.
"""

from __future__ import annotations

import math
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import pytest
from pytestqt.qtbot import QtBot

from core.engine import bindings
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library, ngspice_path
from core.engine.buffers import RingBuffer
from core.engine.engine import SimulationEngine
from core.engine.session import (
    Alteration,
    NgspiceSession,
    PlotData,
    RunOptions,
    SessionListener,
    SimulationState,
    realtime_deck,
)
from core.models import NetlistGenerator
from tests.fake_ngspice import FakeNgspice
from tests.test_models import attenuator_project

State = SimulationState
LONG = ".tran 10u 1000 0 10u"


def rc(analysis: str, source: str = "DC 1") -> list[str]:
    """A 1 ms RC low-pass filter."""
    return ["rc", f"V1 in 0 {source}", "R1 in out 1k", "C1 out 0 1u", *analysis.splitlines(), ".end"]


class Recorder(SessionListener):
    """Remembers everything the session reports."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, bool]] = []
        self.states: list[State] = []
        self.plots: list[PlotData] = []
        self.progress: list[float] = []

    def on_log(self, text: str, is_error: bool) -> None:
        self.lines.append((text, is_error))

    def on_state(self, state: State) -> None:
        self.states.append(state)

    def on_plot(self, plot: PlotData) -> None:
        self.plots.append(plot)

    def on_progress(self, percent: float) -> None:
        self.progress.append(percent)


def real_library() -> NgspiceLibrary:
    try:
        return load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))


@pytest.fixture(params=["fake", pytest.param("real", marks=pytest.mark.ngspice)])
def library(request: pytest.FixtureRequest) -> NgspiceLibrary:
    return NgspiceLibrary(FakeNgspice()) if request.param == "fake" else real_library()


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def session(library: NgspiceLibrary, recorder: Recorder) -> Iterator[NgspiceSession]:
    session = NgspiceSession(library, recorder)
    yield session
    session.close()


@pytest.fixture
def real_session() -> Iterator[NgspiceSession]:
    session = NgspiceSession(real_library())
    yield session
    session.close()


def wait_for_rows(session: NgspiceSession, count: int, timeout: float = 5) -> PlotData:
    """Wait until the first plot has at least ``count`` rows."""
    deadline = time.monotonic() + timeout
    while not session.plots or len(session.plots[0]) < count:
        assert time.monotonic() < deadline, f"{session.poll()}: {session.errors}"
        time.sleep(0.002)
    return session.plots[0]


# -- decks and values (no library) --------------------------------------------- #


def test_alteration_commands() -> None:
    assert Alteration("R1", 2200).command() == "alter r1 = 2200.0"
    assert Alteration("V1", (0, 1, 50.5), "SIN").command() == "alter @v1[sin] = [ 0.0 1.0 50.5 ]"
    assert Alteration("DMOD", 1e-12, "IS", is_model=True).command() == "altermod dmod is = 1e-12"
    assert Alteration("R1", 1).key == Alteration("r1", 2).key != Alteration("r1", 1, "tc1").key


@pytest.mark.parametrize(
    "arguments",
    [("", 1.0), ("r1 = 5; quit", 1.0), ("r1", float("nan")), ("r1", (1.0, math.inf)), ("m", 1.0, "", True)],
)
def test_invalid_alterations(arguments: tuple[object, ...]) -> None:
    with pytest.raises(ValueError):
        Alteration(*arguments)  # type: ignore[arg-type]


def test_realtime_deck_replaces_the_analyses() -> None:
    deck = [
        ".tran title", "R1 a 0 1k", ".tran 1u 1m", "+ 0 1u", ".model d d(is=1f", "+ rs=1)", ".ac dec 1 1 10",
        ".control", "run", ".endc", ".param x=1", ".END",
    ]  # fmt: skip
    assert realtime_deck(deck, 1e-5) == [
        ".tran title", "R1 a 0 1k", ".model d d(is=1f", "+ rs=1)", ".param x=1",
        ".tran 1e-05 1000000.0 0 1e-05", ".end",
    ]  # fmt: skip
    with pytest.raises(ValueError):
        realtime_deck(deck, 0)


def test_plot_name_resolution() -> None:
    plot = PlotData("tran1", "t", ["v1#branch", "@r1[i]", "out", "time"], False, RingBuffer(4, 1))
    assert plot.scale == "time"
    assert plot.resolve("V(OUT)") == plot.resolve("out") == "out"
    assert plot.resolve("I(V1)") == "v1#branch"
    assert plot.resolve("i( r1 )") == "@r1[i]"
    assert "I(R2)" not in plot and "V(a,b)" not in plot
    with pytest.raises(KeyError):
        plot.read("nope")


def test_run_options_validation() -> None:
    with pytest.raises(ValueError):
        RunOptions(speed=0)


# -- library loading ------------------------------------------------------------ #


def test_missing_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NgspiceError, match="file not found"):
        load_library(tmp_path / "none.dll")
    bad = tmp_path / "bad.dll"
    bad.write_bytes(b"not a library")
    monkeypatch.setenv(bindings.LIBRARY_VARIABLE, str(bad))
    with pytest.raises(NgspiceError, match="cannot load"):
        load_library()
    with pytest.raises(NgspiceError, match="no function ngSpice_Init"):
        NgspiceLibrary(object())


# -- running, on both libraries --------------------------------------------------- #


def test_transient(session: NgspiceSession, recorder: Recorder) -> None:
    session.load(rc(".tran 10u 5m uic"))
    assert session.state is State.READY
    session.run()
    assert session.wait(10) is State.FINISHED
    (plot,) = session.plots
    assert plot.scale == "time" and set(plot.vectors) == {"time", "in", "out", "v1#branch"}
    time_axis, out = plot.read("time"), plot.read("V(out)")
    assert len(time_axis) == len(plot) >= 500
    assert np.all(np.diff(time_axis) >= 0) and time_axis[-1] == pytest.approx(5e-3, rel=0.01)
    np.testing.assert_allclose(out, 1 - np.exp(-time_axis / 1e-3), atol=0.01)
    np.testing.assert_allclose(plot.read("I(V1)"), -(1 - out) / 1e3, atol=1e-9)
    np.testing.assert_array_equal(plot.read("out", 10, 20), out[10:20])
    assert recorder.states == [State.READY, State.RUNNING, State.FINISHED]
    assert recorder.plots == [plot]
    assert not any("Reference" in line for line, _ in recorder.lines)


def test_several_analyses_and_complex_data(session: NgspiceSession) -> None:
    session.load(rc(".op\n.ac dec 10 1 100k", "DC 2 AC 1"))
    session.run()
    assert session.wait(10) is State.FINISHED
    plots = {plot.name[:2]: plot for plot in session.plots}
    assert plots["op"].scale is None
    assert plots["op"].read("out") == pytest.approx([2.0])
    ac = plots["ac"]
    assert ac.is_complex and ac.scale == "frequency"
    frequency = ac.read("frequency").real
    assert len(frequency) == 51
    np.testing.assert_allclose(ac.read("V(out)"), 1 / (1 + 2j * np.pi * frequency * 1e-3), rtol=1e-6)
    with pytest.raises(ValueError):
        ac.latest(["out"])


def test_running_twice_restarts(session: NgspiceSession) -> None:
    session.load(rc(".tran 10u 1m uic"))
    for _ in range(2):
        session.run()
        assert session.wait(10) is State.FINISHED
        assert session.plots[0].read("time")[0] < 1e-4


def test_live_alteration_keeps_the_state(session: NgspiceSession, recorder: Recorder) -> None:
    """The bg_halt, alter, bg_resume loop: values change, the charge does not."""
    session.load(rc(".tran 10u 40m 0 10u uic"))
    session.run(RunOptions(speed=0.1))
    wait_for_rows(session, 100)
    assert session.alter([Alteration("V1", 3), Alteration("R1", 2000)]) == []
    assert session.state is State.RUNNING
    assert session.wait(10) is State.FINISHED

    (plot,) = session.plots  # resuming continues the same plot
    assert recorder.plots == [plot]
    t, source, out = plot.read("time"), plot.read("in"), plot.read("out")
    assert np.all(np.diff(t) >= 0)
    change = int(np.argmax(source > 2))
    assert change >= 100
    assert abs(out[change] - out[change - 1]) < 0.05, "the capacitor voltage must not jump"
    expected = 3 + (out[change - 1] - 3) * np.exp(-(t[change:] - t[change - 1]) / 2e-3)
    np.testing.assert_allclose(out[change:], expected, atol=0.02)


def test_altering_a_source_waveform(session: NgspiceSession) -> None:
    session.load(rc(LONG, "SIN(0 1 100)"))
    session.run(RunOptions(speed=0.1))
    plot = wait_for_rows(session, 50)
    session.alter([Alteration("V1", (1, 2, 200), "sin")])
    rows = len(plot)
    wait_for_rows(session, rows + 100)
    session.stop()
    t, source = plot.read("time", rows + 5), plot.read("in", rows + 5)
    np.testing.assert_allclose(source, 1 + 2 * np.sin(2 * np.pi * 200 * t), atol=1e-6)


def test_rejected_alteration_does_not_stop_the_rest(session: NgspiceSession) -> None:
    session.load(rc(LONG))
    session.run(RunOptions(speed=1))
    wait_for_rows(session, 5)
    (message,) = session.alter([Alteration("Rnone", 1), Alteration("V1", 5)])
    assert "rnone" in message
    assert session.state is State.RUNNING
    rows = len(session.plots[0])
    assert wait_for_rows(session, rows + 5).read("in")[-1] == 5


def test_pause_and_resume(session: NgspiceSession) -> None:
    session.load(rc(LONG))
    session.run()
    wait_for_rows(session, 5)
    with pytest.raises(NgspiceError, match="running"):
        session.command("alter r1 = 1")
    with pytest.raises(NgspiceError, match="running"):
        session.vector("out")
    assert session.halt() is State.PAUSED
    rows = len(session.plots[0])
    time.sleep(0.05)
    assert len(session.plots[0]) == rows
    session.resume()
    wait_for_rows(session, rows + 5)
    session.stop()
    assert session.state is State.FINISHED
    with pytest.raises(NgspiceError, match="no paused"):
        session.resume()


def test_repeated_halts_never_lose_the_simulation(session: NgspiceSession) -> None:
    session.load(rc(LONG))
    session.run(RunOptions(ring_rows=1000))
    for index in range(8):
        time.sleep(0.001 * index)
        assert session.halt() is State.PAUSED
        session.resume()
    session.stop()
    times = session.plots[0].read("time")
    assert np.all(np.diff(times) >= 0) and len(session.plots) == 1


def test_several_analyses_cannot_be_resumed(session: NgspiceSession) -> None:
    """ngspice would destroy the state and return stale data."""
    session.load(rc(".op\n" + LONG))
    session.run(RunOptions(speed=1))
    wait_for_rows(session, 1)
    with pytest.raises(NgspiceError, match="several analyses"):
        session.alter([Alteration("V1", 2)])
    assert session.state is State.RUNNING, "the running simulation must be left alone"
    assert session.halt() is State.PAUSED
    with pytest.raises(NgspiceError, match="several analyses"):
        session.resume()
    assert session.alter([Alteration("V1", 2)]) == []  # for the next run
    session.run(RunOptions(speed=1))
    assert wait_for_rows(session, 1).read("out") == pytest.approx([2.0])


def test_real_time_pace(session: NgspiceSession) -> None:
    session.load(realtime_deck(rc(".op"), 1e-3))
    session.run(RunOptions(speed=2.0, ring_rows=100))
    wait_for_rows(session, 2)
    plot = session.plots[0]
    begin, wall = plot.read("time")[-1], time.perf_counter()
    time.sleep(0.6)
    simulated, elapsed = plot.read("time")[-1] - begin, time.perf_counter() - wall
    assert simulated / elapsed == pytest.approx(2.0, rel=0.2)
    first, data = plot.latest(["V(out)", "time"])
    assert len(data["time"]) <= 100 and first == len(plot) - len(data["time"]) or first > 0
    assert session.halt() is State.PAUSED


def test_circuit_errors(session: NgspiceSession) -> None:
    with pytest.raises(NgspiceError, match="unimplemented dot command"):
        session.load(rc(".bogus 1\n.op"))
    assert session.state is State.IDLE
    with pytest.raises(NgspiceError, match="no circuit"):
        session.run()
    with pytest.raises(NgspiceError, match="no circuit"):
        session.alter([])
    with pytest.raises(NgspiceError, match=r"end with \.end"):
        session.load(["title"])
    session.load(rc(".op"))
    session.run()
    assert session.wait(5) is State.FINISHED


def test_run_failures(session: NgspiceSession) -> None:
    session.load(["loop", "V1 a 0 1", "V2 a 0 2", ".tran 1u 1m", ".end"])
    session.run()
    assert session.wait(10) is State.FAILED
    assert "imestep too small" in "\n".join(session.errors)
    session.load(["nothing to do", "V1 a 0 1", "R1 a 0 1", ".end"])
    session.run()
    assert session.wait(5) is State.FAILED


def test_recovery_after_ngspice_gives_up(session: NgspiceSession) -> None:
    """A missing include file makes ngspice ask to be unloaded."""
    with pytest.raises(NgspiceError, match="nosuch.lib"):
        session.load(rc(".include nosuch.lib\n.op"))
    session.load(rc(".op"))
    session.run()
    assert session.wait(5) is State.FINISHED
    assert session.plots[0].read("out") == pytest.approx([1.0])


def test_sessions_take_turns(library: NgspiceLibrary) -> None:
    first, second = NgspiceSession(library), NgspiceSession(library)
    try:
        for session in (first, second, first, second):
            session.load(rc(".tran 10u 1m"))
            session.run()
            assert session.wait(5) is State.FINISHED and session.plots
        with pytest.raises(NgspiceError, match="no circuit"):
            first.run()  # ngspice has the circuit of the other one
        first.close()
        second.run()
        assert second.wait(5) is State.FINISHED, "closing the first leaves the circuit of the second alone"
        first.load(rc(LONG))
        first.run()
        with pytest.raises(NgspiceError, match="another simulation"):
            second.load(rc(".tran 10u 1m"))
        assert first.poll() is State.RUNNING
    finally:
        first.close()
        second.close()


def test_commands(session: NgspiceSession) -> None:
    with pytest.raises(NgspiceError, match="no such command"):
        session.command("frobnicate")
    assert session.command("set opensimeda=1") == []


def test_ngspice_keeps_only_the_latest_point(session: NgspiceSession) -> None:
    session.load(rc(".tran 10u 1m uic"))
    session.run()
    session.wait(5)
    assert "out" in session.vector_names()
    np.testing.assert_array_equal(session.vector("out"), session.plots[0].read("out")[-1:])
    with pytest.raises(NgspiceError, match="no vector"):
        session.vector("nope")


def test_large_data_goes_to_disk(session: NgspiceSession) -> None:
    session.load(rc(".tran 10u 30m 0 10u uic"))
    session.run(RunOptions(ram_limit=0))
    assert session.wait(20) is State.FINISHED
    plot = session.plots[0]
    assert plot.buffer.on_disk  # type: ignore[attr-defined]
    np.testing.assert_allclose(plot.read("out"), 1 - np.exp(-plot.read("time") / 1e-3), atol=0.01)


def test_failing_listener_stops_the_run(library: NgspiceLibrary) -> None:
    class Broken(SessionListener):
        def on_plot(self, plot: PlotData) -> None:
            raise RuntimeError("broken listener")

    session = NgspiceSession(library, Broken())
    session.load(rc(LONG))
    session.run()
    assert session.wait(5) is State.FAILED
    assert "broken listener" in session.errors[0]
    session.close()


# -- behaviour that only one library can show ---------------------------------------- #


def test_digital_events_from_c_structures() -> None:
    session = NgspiceSession(NgspiceLibrary(FakeNgspice()))
    assert session.digital_nodes() == ["clk"]
    events = session.digital_events("clk")
    np.testing.assert_allclose(events.times, [0, 1e-6, 2e-6])
    assert events.values == ("0s", "1s", "Uu")
    with pytest.raises(NgspiceError):
        session.digital_events("none")
    session.close()


def test_memory_is_not_duplicated_in_ngspice() -> None:
    fake = FakeNgspice()
    session = NgspiceSession(NgspiceLibrary(fake), compatibility="ltpsa")
    session.load(rc(".op"))
    session.run(RunOptions(save=("@r1[i]",)))
    session.wait(5)
    start = fake.commands.index("bg_run")
    assert fake.commands[start - 3 : start] == ["save none", "set no_mem_check", "save @r1[i]"]
    assert fake.commands[0] == "set ngbehavior=ltpsa"
    session.close()


@pytest.mark.ngspice
def test_mixed_signal(real_session: NgspiceSession) -> None:
    deck = """mixed
V1 a 0 PULSE(0 5 0 1n 1n 5u 10u)
A1 [a] [da] adc
A2 da db inv
A3 [db] [b] dac
R1 b 0 1k
.model adc adc_bridge(in_low=1 in_high=2)
.model inv d_inverter
.model dac dac_bridge(out_low=0 out_high=5)
.tran 1u 20u
.end"""
    real_session.load(deck.splitlines())
    real_session.run()
    assert real_session.wait(10) is State.FINISHED
    assert sorted(real_session.digital_nodes()) == ["da", "db"]
    events = real_session.digital_events("db")
    assert {"0s", "1s"} <= set(events.values)
    assert np.all(np.diff(events.times) >= 0)
    plot = real_session.plots[0]
    np.testing.assert_allclose(np.interp([2e-6, 8e-6], plot.read("time"), plot.read("b")), [0, 5], atol=1e-3)


@pytest.mark.ngspice
def test_device_currents_and_models(real_session: NgspiceSession) -> None:
    deck = ["diode", "V1 in 0 1", "R1 in a 1k", "D1 a 0 dm", ".model dm D(IS=1e-14)", LONG, ".end"]
    real_session.load(deck)
    real_session.run(RunOptions(save=("@r1[i]", "@d1[id]"), speed=1))
    plot = wait_for_rows(real_session, 5)
    np.testing.assert_allclose(plot.read("I(R1)"), plot.read("I(D1)"), rtol=1e-3)
    before = plot.read("a")[-1]
    assert real_session.alter([Alteration("dm", 1e-10, "is", is_model=True)]) == []
    rows = len(plot)
    assert wait_for_rows(real_session, rows + 5).read("a")[-1] < before - 0.1


@pytest.mark.ngspice
def test_generated_netlist(real_session: NgspiceSession) -> None:
    project = attenuator_project()
    project.root_sheet.add_text(".op")
    netlist = NetlistGenerator(project).generate()
    real_session.load(netlist.lines)
    real_session.run()
    assert real_session.wait(5) is State.FINISHED
    assert real_session.plots[0].read("V(c)") == pytest.approx([2.0])


@pytest.mark.ngspice
def test_throughput(real_session: NgspiceSession) -> None:
    """Callbacks must stay cheap: 100k points took 2 s before pinning the GIL state."""
    real_session.load(rc(".tran 1u 0.1 0 1u uic"))
    begin = time.perf_counter()
    real_session.run()
    assert real_session.wait(30) is State.FINISHED
    rate = len(real_session.plots[0]) / (time.perf_counter() - begin)
    print(f"{rate:,.0f} points/s")
    assert rate > 40_000


@pytest.mark.ngspice
def test_codemodels_in_awkward_folders(real_session: NgspiceSession, tmp_path: Path) -> None:
    folder = tmp_path / "m\u00f8d els"
    folder.mkdir()
    source = next(path for path in real_library().codemodels if path.name == "xtraevt.cm")
    path = ngspice_path(Path(shutil.copy(source, folder / "copied model.cm")))
    if path is None:
        pytest.skip("this volume has no short file names")
    real_session.command(f"codemodel {path}")


# -- Qt front end --------------------------------------------------------------------- #


@pytest.fixture
def engine(library: NgspiceLibrary, qtbot: QtBot) -> Iterator[SimulationEngine]:
    engine = SimulationEngine(library)
    yield engine
    engine.shut_down()


def in_state(engine: SimulationEngine, state: State) -> Callable[[], bool]:
    return lambda: engine.state is state


def test_engine_runs_in_the_background(engine: SimulationEngine, qtbot: QtBot) -> None:
    plots: list[PlotData] = []
    threads: set[int] = set()
    engine.plot_started.connect(plots.append)
    engine.log.connect(lambda _text, _error: threads.add(threading.get_ident()))
    begin = time.perf_counter()
    engine.start(rc(".tran 10u 5m uic"))
    assert time.perf_counter() - begin < 0.05
    qtbot.waitUntil(in_state(engine, State.FINISHED), timeout=10_000)
    assert plots[0].read("out")[-1] == pytest.approx(1 - math.exp(-5), abs=0.01)
    assert threads == {threading.get_ident()}, "signals must arrive in the UI thread"


@pytest.mark.parametrize("option", ["cshunt=1n", "interp"])
def test_options_do_not_reach_the_next_circuit(real_session: NgspiceSession, option: str) -> None:
    def run(*lines: str) -> tuple[int, float]:
        real_session.load(rc("\n".join([*lines, ".tran 10u 5m uic"])))
        real_session.run()
        assert real_session.wait(10) is State.FINISHED
        (plot,) = real_session.plots
        return len(plot), float(plot.read("I(V1)")[0])

    before = run()
    assert run(f".options {option}") != before
    assert run() == before


def test_engine_live_slider(engine: SimulationEngine, qtbot: QtBot) -> None:
    """Drag a slider quickly: the UI never blocks and the last value wins."""
    plots: list[PlotData] = []
    engine.plot_started.connect(plots.append)
    engine.start_realtime(rc(".op"), step=1e-3)
    engine.alter(Alteration("V1", 9))  # sent before the circuit is even loaded
    qtbot.waitUntil(lambda: bool(plots) and len(plots[0]) > 3 and plots[0].read("in")[-1] == 9, timeout=5000)
    slowest = 0.0
    for value in range(100):
        begin = time.perf_counter()
        engine.alter(Alteration("V1", value / 10), Alteration("R1", 1000 + value))
        slowest = max(slowest, time.perf_counter() - begin)
        qtbot.wait(3)
    assert slowest < 0.05
    qtbot.waitUntil(lambda: plots[0].read("in")[-1] == 9.9, timeout=5000)
    seen = np.unique(plots[0].read("in"))
    assert len(seen) >= 4, "the simulation must keep running while dragging"
    # It pauses for a moment at each change, of which the last may still be on its way.
    qtbot.waitUntil(in_state(engine, State.RUNNING), timeout=5000)
    assert len(plots) == 1


def test_engine_pause_resume_stop(engine: SimulationEngine, qtbot: QtBot) -> None:
    states: list[State] = []
    engine.state_changed.connect(states.append)
    engine.start_realtime(rc(".op"), step=1e-3)
    qtbot.waitUntil(in_state(engine, State.RUNNING), timeout=5000)
    engine.pause()
    qtbot.waitUntil(in_state(engine, State.PAUSED), timeout=5000)
    engine.resume()
    qtbot.waitUntil(in_state(engine, State.RUNNING), timeout=5000)
    engine.stop()
    qtbot.waitUntil(in_state(engine, State.FINISHED), timeout=5000)
    assert states[:3] == [State.READY, State.RUNNING, State.PAUSED]


def test_engine_reports_errors(engine: SimulationEngine, qtbot: QtBot) -> None:
    messages: list[str] = []
    engine.failed.connect(messages.append)
    engine.resume()
    engine.start(rc(".bogus\n.op"))
    engine.start(["loop", "V1 a 0 1", "V2 a 0 2", ".tran 1u 1m", ".end"])
    qtbot.waitUntil(lambda: len(messages) >= 3, timeout=10_000)
    assert "no paused" in messages[0] and "bogus" in messages[1] and "imestep too small" in messages[2]


def test_engine_shuts_down_while_running(library: NgspiceLibrary, qtbot: QtBot) -> None:
    engine = SimulationEngine(library)
    engine.start_realtime(rc(".op"), step=1e-3)
    qtbot.waitUntil(in_state(engine, State.RUNNING), timeout=5000)
    engine.shut_down()
    engine.shut_down()


@pytest.mark.ngspice
def test_rejected_circuits_do_not_spoil_later_ones() -> None:
    """ngspice gives up for good after some errors, so it has to be loaded again."""
    real = real_library()
    divider = ["t", "V1 a 0 10", "R1 a b 1k", "R2 b 0 1k", ".tran 1u 1m", ".end"]
    rejected = (
        ["t", "V1 a 0 10", "R1 a b {nonsense}", "R2 b 0 1k", ".op", ".end"],
        ["t", "V1 a 0 10", "X1 a b nowhere", "R2 b 0 1k", ".op", ".end"],
    )
    session = NgspiceSession(real)
    for deck in (*rejected, *rejected):
        with pytest.raises(NgspiceError, match="nonsense|nowhere"):
            session.load(deck)
        session.load(divider)
        session.run()
        assert session.wait(10) is SimulationState.FINISHED
        assert session.plots[0].read("b", 0)[-1] == pytest.approx(5)
    with pytest.raises(NgspiceError):
        session.load(rejected[0])
    session.close()

    session = NgspiceSession(real)  # also in the next one
    session.load(divider)
    session.run()
    assert session.wait(10) is SimulationState.FINISHED
    session.close()


@pytest.mark.parametrize("status", [0, 1])
def test_callbacks_outlive_every_call(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """ctypes frees a callback nothing refers to, and ngspice would then jump into freed memory."""
    library = NgspiceLibrary(FakeNgspice())
    old = NgspiceSession(library)
    before = library.callbacks
    assert before
    call = library.call
    held: list[bool] = []

    def watch(name: str, *arguments: object) -> int:
        result = call(name, *arguments)
        if name == "ngSpice_Init":
            given = [item for item in arguments if item is not None]
            held.append(all(any(item is kept for kept in library.callbacks) for item in (*given, *before)))
            return status
        return int(result)

    monkeypatch.setattr(library, "call", watch)
    if status:
        with pytest.raises(NgspiceError):
            NgspiceSession(library)
        assert set(map(id, before)) <= set(map(id, library.callbacks)), "ngspice may still use the old ones"
    else:
        NgspiceSession(library).close()
        assert not set(map(id, before)) & set(map(id, library.callbacks))
    assert held == [True]
    del old


def test_nodes_with_numbers_can_be_read(real_session: NgspiceSession) -> None:
    real_session.load(["numbers", "V1 1 0 2", "R1 1 out 1k", "R2 out 0 1k", ".op", ".end"])
    real_session.run()
    assert real_session.wait(10)
    plot = real_session.plots[-1]
    assert {"1", "out"} <= set(plot.vectors)
    assert plot.read("1")[-1] == plot.read("V(1)")[-1] == pytest.approx(2)
