"""Runs at the same time, the choice of solver, ``.save``, and the use of memory and disk."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest

from core import parallel
from core.analysis.dataset import Dataset, SignalNames
from core.analysis.deck import AnalysisError, parse_deck
from core.analysis.plan import AnalysisPlan, Job, Schedule, kept_vectors
from core.api import Circuit, ScriptError
from core.engine import resources
from core.engine.bindings import NgspiceError, load_library
from core.engine.buffers import SampleStore
from core.engine.session import NgspiceSession, RunOptions
from core.engine.tuning import KLU_ELEMENTS, Size, size_of, tune
from core.models import Netlist
from core.parallel import LostError, Series, WorkerPool, is_worthwhile
from tests.test_api import low_pass

BROKEN = (sys.executable, "-c", "print('hello')")


@pytest.fixture
def ngspice() -> Iterator[None]:
    """Skip without ngspice, and leave no processes behind."""
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


@pytest.fixture
def shares(monkeypatch: pytest.MonkeyPatch) -> None:
    """Share out even the shortest of runs, between two processes."""
    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "2")
    monkeypatch.setattr(parallel, "_START_COST", -1.0)
    monkeypatch.setattr(parallel, "_WARM_COST", -1.0)


def with_tolerances(*directives: str) -> Circuit:
    circuit = Circuit(low_pass(*directives))
    circuit["R1"].tolerance, circuit["C1"].tolerance = "5%", "10%"
    return circuit


def numbers(circuit: Circuit) -> list[tuple[str, bytes]]:
    results = circuit.run()
    return [(data.label, data.read("V(out)").tobytes()) for data in results.runs if hasattr(data, "plot")]


# -- series ------------------------------------------------------------------------ #


@pytest.mark.usefixtures("ngspice", "shares")
@pytest.mark.parametrize(
    "directives",
    [(".tran 10u 1m", ".mc 9 seed=4"), (".op", ".step param unused 1 5 1"), (".ac dec 10 10 100k", ".wc V(out)")],
)
def test_the_numbers_do_not_depend_on_the_processes(directives: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    shared = numbers(with_tolerances(*directives))
    assert parallel._shared is not None
    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "1")
    alone = numbers(with_tolerances(*directives))
    assert shared == alone and len(shared) == {".tran": 10, ".op": 5, ".ac": 5}[directives[0].split()[0]]


@pytest.mark.usefixtures("ngspice", "shares")
def test_progress_and_stopping() -> None:
    circuit = with_tolerances(".tran 1u 20m 0 1u", ".mc 40")
    told: list[tuple[int, int]] = []
    circuit.progress = lambda done, runs: told.append((done, runs))
    circuit.is_cancelled = lambda: len(told) >= 4
    with pytest.raises(ScriptError, match="stopped"):
        circuit.run()
    assert told[:3] == [(1, 41), (2, 41), (3, 41)] and len(told) < 20
    circuit.is_cancelled = lambda: False
    assert len(circuit.run(".op").runs) >= 41  # it can be used again


@pytest.mark.usefixtures("ngspice", "shares")
def test_failed_runs_leave_the_others_alone() -> None:
    circuit = Circuit(low_pass(".op", ".step param r list 1k 2k 0 3k"))
    circuit["R1"].value = "{1/(r-2k)*1k}"  # divides by zero once
    results = circuit.run()
    assert len([data for data in results.runs if hasattr(data, "plot")]) == 3
    assert "1 of 4 runs failed" in results.messages[-1]


@pytest.mark.usefixtures("shares")
def test_without_working_processes_the_runs_are_given_back() -> None:
    netlist = Netlist("t", ["V1 a 0 1", "R1 a 0 1k", ".op", ".step R1 1 5 1"])
    schedule = Schedule(AnalysisPlan(netlist))
    pool = WorkerPool(2, BROKEN)
    series = Series(schedule, pool, lambda _job, _plots: [])
    with pytest.raises(LostError):
        for _ in range(200):
            series.advance(0.1)
    pool.close()
    found = [item for item in iter(schedule.take, None)]
    assert [number for number, _ in found] == [0, 1, 2, 3, 4]


@pytest.mark.usefixtures("ngspice")
def test_a_process_that_dies_is_replaced() -> None:
    job = Job(("t", "V1 a 0 1", "R1 a 0 1k", ".op", ".end"), ".op")
    pool = WorkerPool(1)
    pool.submit(0, job)
    assert not pool.collect(30)[0].error
    process = pool._workers[0].process
    assert process is not None
    process.kill()
    process.wait()
    pool.submit(1, job)
    outcome = pool.collect(30)[0]
    assert outcome.number == 1 and outcome.plots[0].read("a")[0] == pytest.approx(1)
    outcome.plots[0].close()
    pool.close()


@pytest.mark.usefixtures("ngspice")
def test_processes_end_with_the_program() -> None:
    code = (
        "from core.parallel import *; from core.analysis.plan import Job; import os\n"
        "p = WorkerPool(1); p.submit(0, Job(('t', 'V1 a 0 1', 'R1 a 0 1k', '.op', '.end'), '.op')); p.collect(30)\n"
        "print(p._workers[0].process.pid, p._folder.name, flush=True); os._exit(3)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    process, folder = done.stdout.strip().split(maxsplit=1)
    deadline = time.monotonic() + 10
    while (resources.is_running(int(process)) or Path(folder).exists()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not resources.is_running(int(process)) and not Path(folder).exists()


def test_when_processes_are_worth_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "2")
    assert is_worthwhile(100, 0.5) and not is_worthwhile(100, 0.001) and not is_worthwhile(1, 60)
    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "1")
    assert not is_worthwhile(100, 0.5)


def test_the_last_runs_of_a_worst_case_wait_for_the_first() -> None:
    netlist = Netlist("t", ["V1 a 0 1", "R1 a b 1k", "R2 b 0 1k", ".op", ".wc V(b)"])
    schedule = Schedule(AnalysisPlan(netlist, tolerances={"R1": 0.1, "R2": 0.1}))
    taken = [schedule.take() for _ in range(4)]
    assert [item[1].step["run"] for item in taken if item is not None] == [0, 1, 2] and taken[3] is None
    for number in range(3):
        schedule.give(number, None)
    with pytest.raises(AnalysisError, match="every run"):
        schedule.take()
    assert schedule.is_done


# -- .save --------------------------------------------------------------------------- #


def test_what_save_asks_for() -> None:
    names = SignalNames(currents={"r1": (("@r1[i]", 1),), "q1:b": (("@q1[ib]", 1),), "q1:c": (("@q1[ic]", 1),)})

    def kept(*lines: str) -> tuple[str, ...] | None:
        return kept_vectors(parse_deck(lines), names)

    assert kept(".save V(Out) I(R1)") == ("out", "@r1[i]")
    assert kept(".save V(a,b) Ib(Q1)") == ("a", "b", "@q1[ib]")
    assert kept(".save I(Q1:*)", ".probe v(x)") == ("@q1[ib]", "@q1[ic]", "x")
    assert kept(".save out", ".meas tran m MAX V(in)*I(V1)") == ("out", "in", "v1#branch", "@v1[i]", "@v1[id]")
    assert kept(".save all @m1[id]") is None


@pytest.mark.usefixtures("ngspice")
def test_only_what_is_asked_for_is_recorded() -> None:
    results = Circuit(low_pass(".tran 10u 1m", ".save V(out) I(R1)")).run()
    assert results.names() == ["V(out)", "I(R1)"]
    assert results["I(R1)"].shape == results.x().shape
    everything = Circuit(low_pass(".tran 10u 1m")).run()
    assert np.array_equal(everything["V(out)"], results["V(out)"])
    assert "V(in)" in Circuit(low_pass(".op", ".save V(nothing)")).run().names()
    response = Circuit(low_pass(".ac dec 5 10 10k", ".save I(R1)")).run()
    assert response.names() == ["I(R1)"] and np.iscomplexobj(response["I(R1)"])


# -- solver ---------------------------------------------------------------------------- #


def test_size_counts_what_is_inside_subcircuits() -> None:
    deck = ["t", ".subckt inner a b params: w=1", "M1 a b 0 0 n", "R1 a b 1", ".ends", ".subckt outer a",
            "X1 a 0 inner w=2", "X2 a 0 inner params: w=3", ".ends", "Xa 1 outer", "Xb 2 outer", "V1 1 0 1", ".end"]  # fmt: skip
    assert size_of(deck) == Size(9, 4)


def test_large_circuits_get_the_fast_solver() -> None:
    large = ["t", *(f"R{i} {i} {i + 1} 1k" for i in range(KLU_ELEMENTS)), ".tran 1u 1m", ".end"]
    deck, threads = tune(large)
    assert deck[-2:] == [".options klu", ".end"] and threads == 1
    assert tune([*large[:-1], ".options sparse", ".end"])[0][-2] == ".options sparse"
    assert tune([*large[:-2], ".noise V(1) V1 dec 1 1 10", ".end"])[0][-2].startswith(".noise")
    assert tune(["t", "R1 1 0 1", ".op", ".end"]) == (["t", "R1 1 0 1", ".op", ".end"], 1)


def test_threads_are_for_many_bsim_transistors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "1")
    parts = [f"M{i} d g 0 0 n" for i in range(150)]
    assert tune(["t", *parts, ".model n nmos level=14", ".end"])[1] == 1
    if (os.cpu_count() or 1) > 1:
        monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "2")
        assert tune(["t", *parts, ".model n nmos level=14", ".end"])[1] == 2
        assert tune(["t", *parts, ".model n nmos level=1", ".end"])[1] == 1


@pytest.mark.usefixtures("ngspice")
def test_both_solvers_agree() -> None:
    size = 16
    grid = [f"R{i}_{j}{d} n{i}_{j} n{i + a}_{j + b} 1k" for i in range(size) for j in range(size)
            for d, a, b in (("a", 1, 0), ("b", 0, 1)) if i + a < size and j + b < size]  # fmt: skip
    deck = ["t", "V1 n0_0 0 1", *grid, "Rl n15_15 0 1k", ".op", ".end"]
    session, found = NgspiceSession(), []
    for lines in (deck, [*deck[:-1], ".options sparse", ".end"]):
        session.load(lines)
        session.run()
        session.wait(20)
        found.append(session.plots[0].read("n15_15")[0])
    session.close()
    assert found[0] == pytest.approx(found[1], rel=1e-9) and 0 < found[0] < 1


# -- memory and disk ------------------------------------------------------------------- #


def fill(store: SampleStore, rows: int) -> None:
    for row in range(rows):
        store.slot()[:] = row
        store.commit()


def test_finished_runs_take_no_more_memory_than_they_need() -> None:
    before = resources.memory.used
    store = SampleStore(2)
    fill(store, 3000)
    assert resources.memory.used - before > 1_000_000
    store.trim()
    assert resources.memory.used - before == 2048 * 2 * 8
    assert np.array_equal(store.read(1), np.arange(3000.0))
    store.close()
    assert resources.memory.used == before


def test_results_go_to_disk_when_the_memory_is_used_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(resources, "memory", resources.Budget(1000))
    store = SampleStore(2, directory=tmp_path)
    fill(store, 3000)
    assert store.on_disk and np.array_equal(store.read(0), np.arange(3000.0))
    store.close()
    assert not any(tmp_path.iterdir())


@pytest.mark.usefixtures("ngspice")
def test_a_full_disk_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resources, "DISK_RESERVE", 1 << 60)
    session = NgspiceSession()
    session.load(["t", "V1 a 0 SIN(0 1 1k)", "R1 a 0 1k", ".tran 1u 20m 0 1u", ".end"])
    session.run(RunOptions(ram_limit=0))
    session.wait(20)
    assert session.state.value == "failed" and "nearly full" in session.errors[0]
    session.close()


def test_what_a_crash_left_behind_is_removed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(resources.FOLDER_VARIABLE, str(tmp_path))
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    old, other = tmp_path / f"opensimeda-p{ended.pid}-abc", tmp_path / "opensimeda-pictures"
    old.mkdir()
    (old / "chunk.bin").write_bytes(b"x")
    other.mkdir()
    mine = resources.new_folder()
    assert resources.clean_up() == 1
    assert not old.exists() and other.exists() and Path(mine.name).exists()
    mine.cleanup()


@pytest.mark.usefixtures("ngspice")
def test_fifty_simulations_leave_nothing_behind() -> None:
    if sys.platform != "win32":
        pytest.skip("reads the memory use from Windows")
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD), *((f"n{i}", ctypes.c_size_t) for i in range(9))]

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = ctypes.c_void_p

    def private() -> int:
        found = Counters(size=ctypes.sizeof(Counters))
        kernel.K32GetProcessMemoryInfo(ctypes.c_void_p(kernel.GetCurrentProcess()), ctypes.byref(found), found.size)
        return int(found.n8)

    circuit = Circuit(low_pass(".tran 2u 10m 0 2u"))
    for _ in range(10):
        circuit.run()
    before, taken = private(), resources.memory.used
    for _ in range(50):
        assert len(circuit.run()["V(out)"]) > 4000
    assert resources.memory.used == taken
    assert private() - before < 8_000_000  # each run has 0.25 MB of results
    left = [folder for folder in Path(tempfile.gettempdir()).glob(f"opensimeda-p{os.getpid()}-*") if any(folder.iterdir())]
    assert not left


def test_datasets_of_a_file_cannot_grow() -> None:
    from core.engine.buffers import FileStore

    store = FileStore([np.arange(5.0), np.arange(5) * 2], {1: lambda values: -values})
    assert len(store) == 5 and store.width == 2 and store.read(1, 1, 3).tolist() == [-2, -4]
    with pytest.raises(TypeError):
        store.slot()
    store.close()
    assert len(store) == 0 and not isinstance(store, Dataset)
