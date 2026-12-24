"""Result files, the command line, and control by other programs."""

from __future__ import annotations

import csv
import json
import math
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pytestqt.qtbot import QtBot

from core import cli
from core.analysis.dataset import Dataset, curve
from core.analysis.expression import parse_expression
from core.analysis.raw_file import RawFileError, read_raw, write_raw
from core.api import Circuit
from core.client import Simulator, SimulatorError
from core.engine.bindings import NgspiceError, load_library
from core.engine.buffers import FileStore
from core.engine.session import PlotData, SimulationState
from tests.test_analysis import dataset
from tests.test_api import low_pass
from tests.test_ui import fill, real_window, settings, window  # noqa: F401
from ui.main_window import MainWindow

ROOT = Path(__file__).resolve().parent.parent
FILTER = "filter\nV1 in 0 DC 0 AC 1 SIN(0 1 1k)\nR1 in out {r}\nC1 out 0 100n\n.param r=1k\n.tran 5u 2m\n.meas tran top MAX V(out)\n.end\n"


@pytest.fixture
def ngspice() -> Iterator[None]:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


# -- result files ------------------------------------------------------------------- #


def header(plot: str, flags: str, points: int, variables: Sequence[tuple[str, str]], extra: str = "") -> str:
    listed = "".join(f"\t{index}\t{name}\t{unit}\n" for index, (name, unit) in enumerate(variables))
    return (
        f"Title: * made up\nDate: today\nPlotname: {plot}\nFlags: {flags}\nNo. Variables: {len(variables)}\n"
        f"No. Points: {points:12d}\n{extra}Command: test\nVariables:\n{listed}Binary:\n"
    )


def rows(*columns: tuple[str, Any]) -> bytes:
    """Return columns of given number formats row by row."""
    table = np.empty(len(columns[0][1]), dtype=[(str(index), kind) for index, (kind, _) in enumerate(columns)])
    for index, (_, values) in enumerate(columns):
        table[str(index)] = values
    return table.tobytes()


T = np.array([0.0, 1.0, 2.0, 3.0])
SIGNALS = (("time", "time"), ("V(Out)", "voltage"), ("I(R1)", "device_current"))


def test_ltspice_results(tmp_path: Path) -> None:
    path = tmp_path / "a.raw"
    text = header("Transient Analysis", "real forward", 4, SIGNALS, "Offset: 1.0e+0\n")
    path.write_bytes(text.encode("utf-16-le") + rows(("<f8", [0, 1, -2, 3]), ("<f4", [5, 6, 7, 8]), ("<f4", T / 1000)))
    (data,) = read_raw(path)
    assert data.kind == ".tran" and data.names() == ["V(Out)", "I(R1)"] and data.source == "a.raw"
    assert data.x(0, 4).tolist() == [1, 2, 3, 4], "a minus sign is a mark, and the offset is added"
    assert data.read("v(out)").tolist() == [5, 6, 7, 8] and data.read("I(R1)", 1, 3) == pytest.approx([1e-3, 2e-3])
    data.close()

    path.write_bytes(header("Transient Analysis", "real double", 4, SIGNALS).encode("utf-16-le") + rows(*(("<f8", T * k) for k in (1, 2, 3))))
    assert read_raw(path)[0].read("I(R1)").tolist() == [0, 3, 6, 9]
    columns = np.asarray(T, "<f8").tobytes() + np.asarray(T * 2, "<f4").tobytes() + np.asarray(T * 3, "<f4").tobytes()
    path.write_bytes(header("Transient Analysis", "real fastaccess", 4, SIGNALS).encode("utf-16-le") + columns)
    assert read_raw(path)[0].read("I(R1)").tolist() == [0, 3, 6, 9]


def test_ltspice_steps(tmp_path: Path) -> None:
    path = tmp_path / "a.raw"
    text = header("Transient Analysis", "real forward stepped", 5, SIGNALS).encode("utf-16-le")
    path.write_bytes(text + rows(("<f8", [0, 1, 2, 0, 1]), ("<f4", [1, 2, 3, 4, 5]), ("<f4", [0] * 5)))
    assert [data.step for data in read_raw(path)] == [{"run": 1}, {"run": 2}]
    path.with_suffix(".log").write_text("Circuit: x\n.step r=1K temp=27\n.step r=2K temp=27\n", encoding="utf-8")
    first, second = read_raw(path)
    assert first.step == {"r": 1000, "temp": 27} and second.step["r"] == 2000
    assert first.read("V(out)").tolist() == [1, 2, 3] and second.read("V(out)").tolist() == [4, 5]


def test_ltspice_ac_and_pin_currents(tmp_path: Path) -> None:
    path = tmp_path / "a.raw"
    names = (("frequency", "frequency"), ("V(out)", "voltage"), ("Ib(Q1)", "device_current"), ("Ix(u1:A)", "subckt_current"))
    path.write_bytes(
        header("AC Analysis", "complex forward log", 2, names).encode("utf-16-le")
        + rows(("<c16", [1, 10]), ("<c16", [1j, 2]), ("<c16", [3, 4]), ("<c16", [5, 6j]))
    )
    (data,) = read_raw(path)
    assert data.names() == ["V(out)", "I(Q1:B)", "I(u1:A)"] and data.x(0, 2).tolist() == [1, 10]
    assert data.read("V(out)").tolist() == [1j, 2] and data.read("Ib(Q1)").tolist() == [3, 4] and data.read("I(U1:a)")[1] == 6j


def test_qspice_results(tmp_path: Path) -> None:
    path = tmp_path / "a.qraw"
    names = (("Time", "time"), ("V(out)", "voltage"), ("R", "parameter"), ("P(R1)", "power"))
    path.write_bytes(
        header("Transient Analysis", "real", 4, names, "Abscissa: 0 1\n").encode()
        + rows(("<f8", [0, 1, 0, 1]), ("<f8", T), ("<f8", [5, 5, 6, 6]), ("<f8", T))
    )
    first, second = read_raw(path)
    assert first.step == {"R": 5} and second.read("V(out)").tolist() == [2, 3] and second.names() == ["V(out)", "P_R1"]
    assert parse_expression("P_R1*2").evaluate(second, 0, 2).tolist() == [4, 6]
    path = tmp_path / "b.qraw"
    names = (("Frequency", "frequency"), ("V(out)", "voltage"))
    path.write_bytes(header("AC Analysis", "complex", 2, names, "Abscissa: 1 10\n").encode() + rows(("<f8", [1, 10]), ("<c16", [1j, 2])))
    assert read_raw(path)[0].x(0, 2).tolist() == [1, 10] and read_raw(path)[0].read("V(out)").tolist() == [1j, 2]


def test_ngspice_results_as_text_and_several_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "a.raw"
    listed = header("DC transfer characteristic", "real", 2, (("v(v-sweep)", "voltage"), ("v(out)", "voltage"), ("v1#branch", "current")))
    binary = header("Operating Point", "real", 1, (("out", "voltage"), ("@r1[i]", "current")))
    path.write_bytes(listed.replace("Binary", "Values").encode() + b"0\t0\n\t1\n\t2\n\n1\t1\n\t3\n\t4\n\n" + binary.encode() + rows(("<f8", [7]), ("<f8", [8])))
    sweep, point = read_raw(path)
    assert sweep.x_name == "v-sweep" and sweep.read("V(out)").tolist() == [1, 3] and sweep.read("I(V1)").tolist() == [2, 4]
    assert point.names() == ["V(out)", "I(R1)"] and point.read("I(R1)").tolist() == [8] and point.x_name == "point"


def test_damaged_result_files(tmp_path: Path) -> None:
    path = tmp_path / "a.raw"
    path.write_bytes(header("Transient Analysis", "real", 100, SIGNALS).encode() + rows(("<f8", T), ("<f8", T), ("<f8", T)) + b"half")
    assert len(read_raw(path)[0]) == 4, "a simulation that was cut short"
    for content in (b"", b"hello\n", b"Title: x\nVariables:\nBinary:\n", b"\x00" * 50, header("x", "real", 1, SIGNALS).replace("Binary", "Values").encode()):
        path.write_bytes(content)
        with pytest.raises(RawFileError):
            read_raw(path)


def test_results_survive_being_written(tmp_path: Path) -> None:
    real = dataset({"time": T, "a": T**2, "@r1[i]": -T}, ".tran 1 3")
    real.step = {"r": 4700.0, "temp": 27.0}
    response = dataset({"frequency": [1, 10], "a": [1 + 2j, 3]}, ".ac dec 1 1 10")
    path = tmp_path / "b.raw"
    assert write_raw(path, [real, response], "two\nlines") == 2
    first, second = read_raw(path)
    assert first.analysis == ".tran 1 3" and first.step == real.step and first.read("V(a)").tolist() == (T**2).tolist()
    assert second.kind == ".ac" and second.read("V(a)").tolist() == [1 + 2j, 3]
    assert write_raw(tmp_path / "c.raw", [real, response], signals=["V(a)", "V(none)"]) == 2
    with pytest.raises(RawFileError):
        write_raw(tmp_path / "d.raw", [real], signals=["V(none)"])
    assert sorted(item.name for item in tmp_path.iterdir()) == ["b.raw", "c.raw"]


def test_a_large_result_is_drawn_before_it_has_been_read() -> None:
    count = 3_000_000
    y = np.zeros(count)
    y[2_345_678] = 9
    data = Dataset(PlotData("t", "", ("time", "a"), False, FileStore([np.arange(count) * 1.0, y])), ".tran 1 1")
    expression = parse_expression("V(a)")
    x, values = curve(data, expression, buckets=500, budget=0)
    assert 0 < data.unread < 1 and x[-1] > 0.99 * count and len(x) < 5000 and np.all(np.diff(x) >= 0)
    for _ in range(100):
        data.unread = 0
        x, values = curve(data, expression, buckets=500, budget=0)
        if not data.unread:
            break
    assert data.unread == 0 and values.max() == 9 and abs(x[values.argmax()] - 2_345_678) < count / 400


# -- command line ---------------------------------------------------------------------- #


@pytest.fixture
def circuit(tmp_path: Path) -> Path:
    path = tmp_path / "filter.cir"
    path.write_text(FILTER, encoding="utf-8")
    return path


@pytest.mark.usefixtures("ngspice")
def test_batch_run(circuit: Path, capsys: pytest.CaptureFixture[str]) -> None:
    outputs = [circuit.with_suffix(suffix) for suffix in (".raw", ".csv", ".json")]
    options = [item for path in outputs for item in ("-o", str(path))]
    code = cli.main([str(circuit), "--param", "r=2k", "-m", "RMS V(in)", "--signals", "V(out),V(in,out)*I(R1)", *options])
    figures = dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())
    assert code == cli.OK and float(figures["RMS V(in)"]) == pytest.approx(math.sqrt(0.5), rel=1e-3)
    assert 0.6 < float(figures["top"]) < 0.75, "the parameter was changed"
    assert read_raw(outputs[0])[0].names() == ["V(out)"]
    with outputs[1].open(encoding="utf-8", newline="") as file:
        assert next(csv.reader(file)) == ["time [s]", "V(out) [V]", "V(in,out)*I(R1) [W]"]
    content = json.loads(outputs[2].read_text(encoding="utf-8"))
    run = content["runs"][0]
    assert len(run["signals"]["time"]) == len(run["signals"]["V(out)"]) > 100 and content["measurements"]["top"] < 0.75


@pytest.mark.usefixtures("ngspice")
def test_batch_run_with_another_analysis_and_steps(circuit: Path, capsys: pytest.CaptureFixture[str]) -> None:
    circuit.write_text(FILTER.replace(".tran", ".step param r list 1k 2k 4k\n.tran"), encoding="utf-8")
    assert cli.main([str(circuit), "-q"]) == cli.OK
    found = capsys.readouterr()
    tops = [float(value) for value in found.out.partition("=")[2].split(",")]
    assert len(tops) == 3 and tops == sorted(tops, reverse=True)
    assert cli.main([str(circuit), "-a", ".ac dec 10 10 10k", "-m", "MAX mag(V(out))", "-o", str(circuit.with_suffix(".csv"))]) == cli.OK
    assert "MAX mag(V(out)) = 0.99" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        (["nothing.cir"], "there is no file"),
        (["{}", "--set", "R1"], "NAME=VALUE"),
        (["{}", "-o", "a.xyz"], "must end with"),
        (["{}", "--threads", "0"], "at least 1"),
        (["{}", "--nonsense"], "unrecognized"),
    ],
)
def test_wrong_commands(circuit: Path, arguments: list[str], words: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([text.format(circuit) for text in arguments]) == cli.WRONG
    assert words in capsys.readouterr().err


@pytest.mark.usefixtures("ngspice")
def test_failures_have_their_own_code(circuit: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([str(circuit), "--set", "R9=1k"]) == cli.FAILED and "no part called R9" in capsys.readouterr().err
    assert cli.main([str(circuit), "-m", "MAX V(nowhere)"]) == cli.FAILED
    assert cli.main([str(circuit), "-a", ".ac dec 10 10 1M"]) == cli.FAILED and "write Meg" in capsys.readouterr().err


@pytest.mark.usefixtures("ngspice")
def test_batch_run_does_not_load_the_window(circuit: Path) -> None:
    code = (
        "import sys, runpy; sys.argv = ['main.py', '-b', *sys.argv[1:]]\n"
        "try: runpy.run_path('main.py', run_name='__main__')\n"
        "except SystemExit as exc: assert not exc.code and not any(name.startswith('PySide6') for name in sys.modules)"
    )
    done = subprocess.run([sys.executable, "-c", code, str(circuit)], cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0 and done.stdout.startswith("top = "), done.stderr


# -- control by other programs ------------------------------------------------------------- #


@pytest.mark.usefixtures("ngspice")
def test_a_program_controls_the_simulation(circuit: Path) -> None:
    with Simulator.launch(circuit) as simulator:
        assert simulator.title == "filter" and simulator["r1"] == "{r}" and simulator.directives()
        simulator.run(timeout=30)
        before = simulator.measurements()[0]["top"]
        out = simulator.read("V(out)")
        assert len(out) == len(simulator.x()) == simulator.results()[0]["points"] and out.max() == pytest.approx(before, rel=1e-6)
        assert np.allclose(simulator.read("V(in)-V(out)"), simulator.read("V(in)") - out)
        assert simulator.read("integ(V(out))")[-1] == pytest.approx(simulator.measure("INTEG V(out)"), rel=1e-6)
        simulator.set({"R1": 4700, "r": "2k"})
        assert simulator.value("R1") == 4700
        simulator.run(timeout=30)
        assert simulator.measure("MAX V(out)") < before
        simulator.run(".ac dec 10 10 100k", timeout=30)
        assert [run["analysis"] for run in simulator.results()] == [".ac dec 10 10 100k"] and np.iscomplexobj(simulator.read("V(out)"))
        for action in (lambda: simulator.set({"R1": 1, "R77": 5}), lambda: simulator.read("V(nowhere)"), lambda: simulator.read("V(out)", 9),
                       lambda: simulator.set_analysis(".model x d")):  # fmt: skip
            with pytest.raises(SimulatorError):
                action()
        assert simulator.value("R1") == 4700, "nothing is changed if a name is wrong"


@pytest.mark.usefixtures("ngspice")
def test_values_change_during_a_simulation(tmp_path: Path) -> None:
    path = tmp_path / "divider.cir"
    path.write_text("divider\nV1 in 0 10\nR1 in out 1k\nR2 out 0 1k\n.end\n", encoding="utf-8")
    with Simulator.launch(path) as simulator:
        simulator.realtime(1e-5, 1e-2)

        def wait_for(expected: float) -> float:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    moment, value = simulator.latest("V(out)")
                except SimulatorError:
                    continue  # it has only just begun
                if value == pytest.approx(expected, rel=1e-3):
                    return moment
            pytest.fail(f"V(out) never became {expected}")

        first = wait_for(5)
        assert simulator.set({"R2": 3000}), "the simulation goes on"
        assert wait_for(7.5) > first, "time does not start over"
        simulator.pause()
        assert simulator.state()["state"] == "paused"
        simulator.resume()
        simulator.stop()
        assert not simulator.state()["is_active"]


def test_strangers_are_turned_away(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    window.remote_action.trigger()
    assert window.remote.is_open
    port = window.remote._server.serverPort()
    for greeting in (b'{"token": "guess"}\n', b'{"command": "parts"}\n', b"GET / HTTP/1.1\r\n\r\n", b"x" * 5000):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as stranger:
            stranger.sendall(greeting)
            stranger.setblocking(False)

            def is_closed(stranger: socket.socket = stranger) -> bool:
                try:
                    return stranger.recv(100) == b""
                except BlockingIOError:
                    return False
                except OSError:
                    return True

            qtbot.waitUntil(is_closed, timeout=5000)
    window.remote_action.trigger()
    assert not window.remote.is_open


@pytest.mark.ngspice
def test_the_window_can_be_controlled(qtbot: QtBot, real_window: MainWindow, tmp_path: Path) -> None:  # noqa: F811
    fill(real_window, low_pass(".tran 5u 1m"))
    details = real_window.remote.open(tmp_path / "server.json")
    assert json.loads((tmp_path / "server.json").read_text(encoding="utf-8")) == details
    script = (
        "import sys; from core.client import Simulator\n"
        "s = Simulator.connect(sys.argv[1]); s['R1'] = 2000; s.run(timeout=30); print(s.measure('MAX V(out)')); s.close()"
    )
    program = subprocess.Popen([sys.executable, "-c", script, str(tmp_path / "server.json")], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    qtbot.waitUntil(lambda: program.poll() is not None, timeout=40_000)
    assert program.stdout is not None and float(program.stdout.read()) > 0 and program.returncode == 0
    program.stdout.close()
    assert real_window.simulation.state is SimulationState.FINISHED
    real_window.document.undo_stack.undo()
    assert Circuit(real_window.document.project)["R1"].value != "2k", "it can be undone"
    real_window.remote.close()
    assert not (tmp_path / "server.json").exists()


# -- in the window ----------------------------------------------------------------------------- #


@pytest.mark.ngspice
def test_results_are_saved_and_opened(  # noqa: F811
    qtbot: QtBot, real_window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = real_window
    fill(window, low_pass(".tran 5u 1m", ".step param unused 1 2 1"))
    assert not window.save_results()
    window.run()
    qtbot.waitUntil(lambda: len(window.simulation.datasets) >= 2 and not window.simulation.is_active, timeout=20_000)
    path = tmp_path / "kept.raw"
    monkeypatch.setattr(window, "_ask_path", lambda *_arguments: path)
    assert window.save_results() and window.load(path)
    assert window.waveforms.analysis_field.currentText() == "kept.raw: .tran 5u 1m" and len(window.waveforms.results) == 2
    window.plot("V(out)")
    kept, simulated = window.waveforms.results[0], window.simulation.datasets[0]
    assert np.array_equal(kept.read("V(out)"), simulated.read("V(out)"))
    window.close_results()
    assert "kept" not in window.waveforms.analysis_field.currentText()
    path.unlink()  # it is not in use any more


def test_processor_use_is_remembered(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    from PySide6.QtWidgets import QInputDialog

    from core.engine import resources

    monkeypatch.setenv(resources.PROCESSORS_VARIABLE, "2")
    answer: Callable[..., tuple[int, bool]] = lambda *_arguments: (1, True)
    monkeypatch.setattr(QInputDialog, "getInt", answer)
    window.processors_action.trigger()
    assert resources.processors() == 1 and int(str(window._settings.value("processors"))) == 1
