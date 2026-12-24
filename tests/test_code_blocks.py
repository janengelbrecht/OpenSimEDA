"""Code blocks: their languages, their part in a simulation, and the approval they need.

Tests that use the ``library`` fixture run on both the fake library and the
real one. Those of compilers are skipped where there is none, or where it has
not built its own library yet, which takes minutes.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import numpy as np
import pytest

from core.analysis.deck import parse_deck, without_commands
from core.api import Circuit, ScriptError
from core.code import compilers as compilers_module
from core.code import runtime, security
from core.code.blocks import (
    LANGUAGES,
    SOURCE,
    BlockSpec,
    CodeError,
    interface,
    make_component,
    netlist_lines,
    specs,
)
from core.code.compilers import CompileError, c_compiler, compile_c, compile_verilog_a, missing_compiler, verilog_a_compiler
from core.code.examples import TEMPLATES
from core.code.security import NotApprovedError, approve, digest, findings
from core.code.verilog import Design, VerilogError
from core.dialect import translate
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.engine.session import NgspiceSession, SessionListener, SimulationState, realtime_deck
from core.live_edit import live_changes
from core.models import Component, NetlistGenerator, Point, PortDirection, Project, Schematic, SymbolKind, TextKind
from core.symbols import BUILTIN_SYMBOLS as S
from core.symbols import make_box_symbol
from io_parsers.formats import import_file
from io_parsers.qspice import export_project
from tests.conftest import HOME
from tests.fake_ngspice import FakeNgspice

GAIN = '''OUTPUTS = ["y", "q: bool"]
PARAMETERS = {"gain": 2.0}

def step(time, u, clk: bool):
    return gain * u, clk
'''


@pytest.fixture(autouse=True)
def nothing_approved() -> Iterator[None]:
    """No test may depend on what another has approved."""
    security.forget()
    yield
    security.forget()


@pytest.fixture(params=["fake", pytest.param("real", marks=pytest.mark.ngspice)])
def library(request: pytest.FixtureRequest) -> NgspiceLibrary:
    if request.param == "fake":
        return NgspiceLibrary(FakeNgspice())
    try:
        return load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))


class Listener(SessionListener):
    def __init__(self) -> None:
        self.lines: list[str] = []

    def on_log(self, text: str, is_error: bool) -> None:
        self.lines.append(text)


@pytest.fixture
def listener() -> Listener:
    return Listener()


@pytest.fixture
def session(library: NgspiceLibrary, listener: Listener) -> Iterator[NgspiceSession]:
    session = NgspiceSession(library, listener)
    yield session
    session.close()


@pytest.fixture
def compilers(monkeypatch: pytest.MonkeyPatch) -> None:
    if not c_compiler() or not (HOME / "code" / "zig").is_dir() and "ziglang" in c_compiler():
        pytest.skip("no C compiler that is ready")
    monkeypatch.setenv("OPENSIMEDA_HOME", str(HOME))


def deck(language: str, source: str, nodes: Sequence[str], *lines: str, is_approved: bool = True, **params: str) -> list[str]:
    """Return a deck with one block, U1."""
    part = make_component("block", language, source, params)
    if is_approved:
        approve([digest(language, source)])
    return ["t", *netlist_lines(part, "U1", nodes), *lines, ".end"]


def simulate(session: NgspiceSession, lines: Sequence[str]) -> SimulationState:
    session.load(lines)
    session.run()
    return session.wait(30)


def at(session: NgspiceSession, name: str, *times: float) -> list[float]:
    plot = session.plots[-1]
    return [float(value) for value in np.interp(times, plot.read("time"), plot.read(name))]


# -- what a source says ------------------------------------------------------------ #


def test_python_interface() -> None:
    found = interface("python", GAIN)
    assert [(port.name, port.is_input, port.is_digital) for port in found.ports] == [
        ("u", True, False), ("clk", True, True), ("y", False, False), ("q", False, True),
    ]  # fmt: skip
    assert dict(found.parameters) == {"gain": "2.0"}


@pytest.mark.parametrize(
    ("language", "source", "line", "said"),
    [
        ("python", "OUTPUTS = ['y']\ndef step(t, u)\n    return u", 2, "expected ':'"),
        ("python", "OUTPUTS = names()\ndef step(t, u): return u", 1, "must be written out"),
        ("python", "OUTPUTS = ['y']", 0, "no function called step"),
        ("python", "def step(t, u): return u", 0, "outputs are missing"),
        ("python", "OUTPUTS = ['u']\ndef step(t, u): return u", 0, "two pins are called u"),
        ("python", "OUTPUTS = ['y']\nPARAMETERS = {'edge': 1}\ndef step(t, u): return u", 0, "cannot be called edge"),
        ("c", "int x;", 0, "there is no function"),
        ("c", "\nvoid step(double t, char *u) {}", 2, "must be of the form"),
        ("c", "void step(float t, double *y) {}", 1, "first argument"),
        ("verilog", "module m(input a, output reg q);\nalways @(posedge a) q <= ;\nendmodule", 2, "."),
        ("veriloga", "real x;", 0, "there is no module"),
        ("cobol", "", 0, "not known"),
    ],
)
def test_mistakes_have_a_line(language: str, source: str, line: int, said: str) -> None:
    with pytest.raises(CodeError, match=said) as caught:
        interface(language, source)
    assert caught.value.line == line


def test_the_form_of_qspice_is_understood() -> None:
    found = interface("cpp", QSPICE_CODE)
    assert [(port.name, port.is_input) for port in found.ports] == [("IN", True), ("OUT", False)]
    assert dict(found.parameters) == {"gain": "0"}
    with pytest.raises(CodeError, match="parameter with a text") as caught:
        interface("cpp", QSPICE_CODE.replace("double gain   = data[1].d", "const char *gain = data[1].str"))
    assert caught.value.line == 6


@pytest.mark.parametrize("language", LANGUAGES)
def test_examples_can_be_placed(language: str) -> None:
    for title, source in TEMPLATES[language].items():
        part = make_component(title, language, source)
        lines = netlist_lines(part, "U1", [f"n{index}" for index in range(len(part.symbol.pins))])
        assert lines[0].startswith("*%code ") and all(ord(char) < 128 for line in lines for char in line)


def test_a_spec_survives_the_netlist() -> None:
    spec = BlockSpec("U1", "python", "# æ\n\"'\\", 3.3, 2e-9, 1e-6, ("a",))
    assert specs(["t", f"*%code {spec.text}", ".end"]) == {spec.key: spec}
    with pytest.raises(CodeError, match="damaged"):
        specs(["*%code {}"])


def test_blocks_stay_when_analyses_are_sorted_out() -> None:
    lines = deck("python", GAIN, ["a", "c", "y", "q"], ".control", "shell echo hi", ".endc", ".tran 1u 1m")
    assert parse_deck(lines[1:]).circuit == lines[1:-5]
    assert without_commands(lines) == [*lines[:-5], ".tran 1u 1m", ".end"]


def test_settings_are_checked() -> None:
    nodes = ["a", "b", "c", "d"]
    for params, said in (({"vdd": "0"}, "vdd must be positive"), ({"edge": "x"}, "edge must be a number"),
                         ({"gain": "much"}, "gain must be a number")):  # fmt: skip
        with pytest.raises(CodeError, match=said):
            netlist_lines(make_component("b", "python", GAIN, params), "U1", nodes)
    assert any(line.endswith(" {2*k}") for line in netlist_lines(make_component("b", "python", GAIN, {"gain": "{2*k}"}), "U1", nodes))


def test_the_translator_leaves_blocks_alone() -> None:
    lines = deck("python", GAIN, ["a", "c", "y", "q"], ".tran 1u 1m")
    assert [line for line in translate(lines).lines if "_cb_" in line or "code" in line] == lines[1:-2]
    assert [line for line in realtime_deck(lines, 1e-6) if "_cb_" in line or "code" in line] == lines[1:-2]


# -- Verilog ------------------------------------------------------------------------- #


def test_verilog_runs_in_time() -> None:
    design = Design("""`timescale 1us/1ns
module top(input rst, output reg [2:0] q);
  reg clk;
  initial begin clk = 0; q = 0; end
  always #5 clk = ~clk;
  always @(posedge clk or posedge rst) if (rst) q <= 0; else q <= q + 1;
endmodule""")
    running = design.start(lambda _text: None)
    running.advance(0, {0: 0})
    running.advance(26e-6, {0: 0})
    assert running.get(1) == 3 and running.next_time == pytest.approx(30e-6)
    running.advance(27e-6, {0: 1})
    assert running.get(1) == 0


def test_verilog_that_never_waits_is_stopped() -> None:
    running = Design("module m(output reg q);\ninitial forever #0 q = 1;\nendmodule").start(lambda _text: None)
    with pytest.raises(VerilogError):
        running.advance(0, {})


# -- in a simulation -------------------------------------------------------------------- #


def test_a_block_runs_with_the_circuit(session: NgspiceSession) -> None:
    lines = deck("python", GAIN, ["a", "c", "y", "q"], "V1 a 0 SIN(0 1 1k)", "V2 c 0 DC 5", "R1 y 0 1k", "R2 q 0 1k",
                 ".tran 1u 1m", gain="3", rout="0")  # fmt: skip
    assert simulate(session, lines) is SimulationState.FINISHED, session.errors
    peak, trough = at(session, "y", 0.25e-3, 0.75e-3)
    assert peak == pytest.approx(3, rel=0.02) and trough == pytest.approx(-3, rel=0.02)
    assert at(session, "q", 0.5e-3) == pytest.approx([5], rel=1e-3)


def test_verilog_counts_the_edges_of_a_circuit(session: NgspiceSession) -> None:
    lines = deck("verilog", TEMPLATES["verilog"]["Counter"], ["c", "0", "q3", "q2", "q1", "q0", "cy"],
                 "V1 c 0 SIN(2.5 5 10k)", *(f"R{node} {node} 0 1k" for node in ("q3", "q2", "q1", "q0", "cy")), ".tran 1u 1m")  # fmt: skip
    assert simulate(session, lines) is SimulationState.FINISHED, session.errors
    numbers = [sum(2**bit * (at(session, f"q{bit}", time)[0] > 2.5) for bit in range(4)) for time in (0.35e-3, 0.65e-3, 0.99e-3)]
    # The clock is high at the beginning already, so its first rising edge comes after one period.
    assert numbers[1] - numbers[0] == 3 and numbers[2] in (0, 9, (numbers[1] + 3) % 10)


def test_samples_hold_their_value(session: NgspiceSession) -> None:
    source = 'OUTPUTS = ["y"]\ncalls = 0\n\ndef step(time, u):\n    global calls\n    calls += 1\n    return calls\n'
    lines = deck("python", source, ["a", "y"], "V1 a 0 SIN(0 1 1k)", "R1 y 0 1k", ".tran 1u 1m", sample="100u", rout="0")
    assert simulate(session, lines) is SimulationState.FINISHED, session.errors
    assert at(session, "y", 0.15e-3, 0.55e-3, 0.95e-3) == pytest.approx([2, 6, 10], rel=1e-3)


def test_each_run_starts_afresh(session: NgspiceSession) -> None:
    source = 'OUTPUTS = ["y"]\ntotal = 0.0\n\ndef step(time, u):\n    global total\n    total += 1\n    return min(total, 5)\n'
    session.load(deck("python", source, ["a", "y"], "V1 a 0 DC 1", "R1 y 0 1k", ".tran 1u 20u", rout="0"))
    first = []
    for _ in range(2):
        session.run()
        assert session.wait(20) is SimulationState.FINISHED
        first.append(float(session.plots[-1].read("y")[1]))
    assert first[0] == pytest.approx(first[1]) and first[0] < 4


def test_mistakes_while_running_stop_the_simulation(session: NgspiceSession, listener: Listener) -> None:
    source = 'OUTPUTS = ["y"]\n\ndef step(time, u):\n    return 1 / (time < 5e-6)\n'
    lines = deck("python", source, ["a", "y"], "V1 a 0 DC 1", "R1 y 0 1k", ".tran 1u 1m")
    assert simulate(session, lines) is SimulationState.FAILED
    assert any("U1, line 4: ZeroDivisionError" in text for text in session.errors)
    # The next circuit is none the worse for it.
    assert simulate(session, ["t", "V1 a 0 DC 1", "R1 a 0 1k", ".tran 1u 20u", ".end"]) is SimulationState.FINISHED


def test_outputs_that_are_not_numbers(session: NgspiceSession) -> None:
    source = 'OUTPUTS = ["y"]\n\ndef step(time, u):\n    return float("nan")\n'
    assert simulate(session, deck("python", source, ["a", "y"], "V1 a 0 DC 1", "R1 y 0 1k", ".tran 1u 1m")) is SimulationState.FAILED
    assert any("not a finite number" in text for text in session.errors)


def test_blocks_do_not_run_without_a_transient(session: NgspiceSession, listener: Listener) -> None:
    lines = deck("python", GAIN, ["a", "0", "y", "q"], "V1 a 0 DC 1", "R1 y 0 1k", "R2 q 0 1k", ".op")
    assert simulate(session, lines) is SimulationState.FINISHED
    assert any("only run in a transient" in text for text in listener.lines)


@pytest.mark.ngspice
def test_a_late_start_leaves_out_what_was_before() -> None:
    try:
        session = NgspiceSession(load_library())
    except NgspiceError as exc:
        pytest.skip(str(exc))
    source = 'OUTPUTS = ["y"]\ntotal = 0\n\ndef step(time, u):\n    global total\n    total += 1\n    return total\n'
    try:
        lines = deck("python", source, ["a", "y"], "V1 a 0 1", "R1 y 0 1k", ".tran 1u 1m 0.5m", sample="100u")
        assert simulate(session, lines) is SimulationState.FINISHED
        assert session.plots[-1].read("time")[0] >= 0.5e-3 and at(session, "y", 0.75e-3)[0] > 7
    finally:
        session.close()


def test_an_endless_loop_is_found_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_TRIAL_TIME", 3.0)
    source = 'OUTPUTS = ["y"]\n\ndef step(time, u):\n    while True:\n        pass\n'
    lines = deck("python", source, ["a", "y"], ".tran 1u 1m")
    with pytest.raises(CodeError, match="endless loop"):
        runtime.CodeRunner(lines, lambda _text: None)


# -- compilers ---------------------------------------------------------------------------- #


def test_a_missing_compiler_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.code.compilers.c_compiler", lambda _is_cpp=False: ())
    monkeypatch.setattr("core.code.compilers.verilog_a_compiler", lambda: ())
    assert "ziglang" in missing_compiler("c") and "OpenVAF" in missing_compiler("veriloga") and not missing_compiler("verilog")
    with pytest.raises(CodeError, match="no C compiler"):
        compile_c(TEMPLATES["c"]["PID controller"], "c")


@pytest.mark.parametrize(("machine", "version", "is_right"), [("i386-mingw32", "2.95", False), ("i686-w64-mingw32", "13.2.0", False),
                         ("x86_64-w64-mingw32", "4.8.1", False), ("x86_64-w64-mingw32", "13.2.0", True), ("x86_64-linux-gnu", "13", True),
                         ("x86_64-pc-windows-msvc", "18.1.8", True), ("", "", False)])  # fmt: skip
def test_compilers_that_cannot_be_used_are_passed_over(monkeypatch: pytest.MonkeyPatch, machine: str, version: str, is_right: bool) -> None:
    def answer(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, machine if command[1] == "-dumpmachine" else version, "")

    monkeypatch.setattr(compilers_module.subprocess, "run", answer)
    compilers_module._is_usable.cache_clear()
    assert compilers_module._is_usable("gcc") is is_right
    compilers_module._is_usable.cache_clear()


@pytest.mark.usefixtures("compilers")
@pytest.mark.parametrize(("language", "title"), [("c", "PID controller"), ("cpp", "Moving average")])
def test_compiled_blocks(session: NgspiceSession, language: str, title: str) -> None:
    source = TEMPLATES[language][title]
    if language == "c":
        lines = deck("c", source, ["r", "o", "d"], "V1 r 0 DC 2", "R1 d o 1k", "C1 o 0 100n", ".tran 1u 2m", ki="20k")
    else:
        lines = deck("cpp", source, ["a", "o"], "V1 a 0 DC 2", "R1 o 0 1k", ".tran 1u 1m", sample="10u", rout="0")
    assert simulate(session, lines) is SimulationState.FINISHED, session.errors
    assert at(session, "o", 0.99e-3 if language == "cpp" else 1.95e-3) == pytest.approx([2], rel=0.02)


@pytest.mark.usefixtures("compilers")
def test_compilers_name_the_line() -> None:
    with pytest.raises(CompileError) as caught:
        compile_c("void step(double t, double u, double *y)\n{\n    *y = u\n}\n", "c")
    assert caught.value.messages[0].line == 3 and "expected ';'" in caught.value.messages[0].text


@pytest.mark.usefixtures("compilers")
def test_a_crash_happens_elsewhere() -> None:
    source = "void step(double t, double u, double *y)\n{\n    *y = *(volatile double *)(size_t)(u == 1 ? 8 : 0);\n}\n"
    with pytest.raises(CodeError, match="crashes"):
        runtime.CodeRunner(deck("c", source, ["a", "y"], ".tran 1u 1m"), lambda _text: None)


@pytest.mark.usefixtures("compilers")
@pytest.mark.ngspice
def test_verilog_a_becomes_a_device() -> None:
    if not verilog_a_compiler():
        pytest.skip("no OpenVAF")
    source = TEMPLATES["veriloga"]["Voltage-dependent resistor"]
    with pytest.raises(CompileError) as caught:
        compile_verilog_a(source.replace("analog I(p, n) <+", "analog I(p, q) <+"), "va_wrong")
    assert caught.value.line == 9
    try:
        session = NgspiceSession(load_library())
    except NgspiceError as exc:
        pytest.skip(str(exc))
    try:
        lines = deck("veriloga", source, ["a", "0"], "V1 a 0 DC 10", ".op", r="2k")
        assert simulate(session, lines) is SimulationState.FINISHED, session.errors
        assert session.plots[-1].read("v1#branch")[-1] == pytest.approx(-10 / (2000 * 2), rel=1e-3)
    finally:
        session.close()


# -- approval -------------------------------------------------------------------------------- #

COMMAND_DECKS = {
    "control section": ["V1 a 0 1", "R1 a 0 1k", ".op", ".control", "shell echo hi", ".endc"],
    "capitals and spaces": ["V1 a 0 1", "R1 a 0 1k", ".op", "  .CONTROL", "shell echo hi", "  .ENDC"],
    "program as a model": ["V1 a 0 1", "R1 a 0 1k", ".op", '.model p d_process(process_file="cmd")'],
    "on a line that continues": ["V1 a 0 1", "R1 a 0 1k", ".op", ".model p", '+ d_process(process_file="cmd")'],
}


@pytest.mark.parametrize("name", COMMAND_DECKS)
def test_commands_need_approval(session: NgspiceSession, name: str) -> None:
    lines = ["t", *COMMAND_DECKS[name], ".end"]
    with pytest.raises(NotApprovedError, match="Commands for ngspice"):
        session.load(lines)
    assert [item.title for item in findings(lines)] == ["Commands for ngspice in the circuit"]


def test_included_files_are_looked_into(session: NgspiceSession, tmp_path: Path) -> None:
    (tmp_path / "inner.lib").write_text("*#shell echo hi\n", "utf-8")
    (tmp_path / "outer.lib").write_text('.include "inner.lib"\n', "utf-8")
    (tmp_path / "fine.lib").write_text(".model D1 D\n* a .control in a comment\n", "utf-8")
    base = ["t", "V1 a 0 1", "R1 a 0 1k", ".op"]
    with pytest.raises(NotApprovedError, match="inner.lib"):
        session.load([*base, f'.include "{tmp_path / "outer.lib"}"', ".end"])
    assert not findings([*base, f".include {tmp_path / 'fine.lib'}", ".end"])


def test_comments_are_never_commands() -> None:
    assert security.harmless(["*ng_script", "*#shell calc", "* note"]) == ["Untitled", "* #shell calc", "* note"]


def test_a_block_needs_approval_of_its_exact_text(session: NgspiceSession) -> None:
    nodes = ["a", "0", "y", "q"]
    rest = ["V1 a 0 DC 1", "R1 y 0 1k", "R2 q 0 1k", ".tran 1u 10u"]
    with pytest.raises(NotApprovedError, match=r"U1 \(Python\)"):
        session.load(deck("python", GAIN, nodes, *rest, is_approved=False))
    approve([digest("python", GAIN)])
    session.load(deck("python", GAIN, nodes, *rest, is_approved=False))
    with pytest.raises(NotApprovedError):
        session.load(deck("python", GAIN + "# changed\n", nodes, *rest, is_approved=False))


def test_nothing_runs_before_the_approval(tmp_path: Path) -> None:
    trace = tmp_path / "ran"
    source = f'open({str(trace)!r}, "w").close()\n{GAIN}'
    lines = deck("python", source, ["a", "c", "y", "q"], ".tran 1u 1m", is_approved=False)
    with pytest.raises(NotApprovedError):
        runtime.CodeRunner(lines, lambda _text: None)
    runtime.check("python", source)
    assert not trace.exists()


def sheet_with_block(source: str = GAIN) -> Project:
    """Return a drawing: a source, a block and two loads."""
    sheet = Schematic("Main")
    part = make_component("gain", "python", source)
    part.reference, part.position = "U1", Point(300, 0)
    sheet.components[part.id] = part
    nets = {"u": "in", "clk": "in", "y": "out", "q": "logic"}
    for pin in part.symbol.pins:
        sheet.add_label(nets[pin.name], part.pin_position(pin.number))
    supply = sheet.place(S["voltage"], Point(0, 200), value="DC 1", reference="V1")
    loads = [sheet.place(S["resistor"], Point(600, 200 * index), value="1k", reference=f"R{index + 1}") for index in range(2)]
    for item, names in ((supply, ("in", "0")), (loads[0], ("out", "0")), (loads[1], ("logic", "0"))):
        for number, name in enumerate(names, start=1):
            sheet.add_label(name, item.pin_position(number))
    sheet.add_text(".tran 1u 100u", Point(0, 400), TextKind.DIRECTIVE)
    return Project.single(sheet)


def test_a_drawing_keeps_its_code(tmp_path: Path) -> None:
    project = sheet_with_block()
    project.save(tmp_path / "a.osim")
    again = Project.load(tmp_path / "a.osim")
    assert again.to_dict() == project.to_dict()
    netlist = NetlistGenerator(again).generate()
    assert [item.source for item in specs(netlist.lines).values()] == [GAIN]


def test_mistakes_show_when_the_circuit_is_checked() -> None:
    project = sheet_with_block()
    block = next(part for part in project.root_sheet.components.values() if part.reference == "U1")
    block.attributes[SOURCE] = "def step("
    netlist = NetlistGenerator(project).generate()
    assert [item.topic for item in netlist.diagnostics if "U1" in item.message] == ["code"]


@pytest.mark.ngspice
def test_scripts_have_to_allow_code() -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    circuit = Circuit(sheet_with_block())
    try:
        with pytest.raises(ScriptError, match="allow_code"):
            circuit.run()
        assert circuit.allow_code() == ["U1 (Python)"]
        assert circuit.run()["V(out)"][-1] == pytest.approx(2, rel=0.02)
    finally:
        Circuit.release()


def block_in(project: Project) -> Component:
    return next(part for part in project.root_sheet.components.values() if part.reference == "U1")


@pytest.fixture
def scripts() -> Iterator[None]:
    """Skip without ngspice, and leave none behind."""
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield
    Circuit.release()


@pytest.mark.usefixtures("scripts")
def test_parameters_can_be_stepped() -> None:
    project = sheet_with_block()
    block_in(project).params["gain"] = "{2*k}"
    project.root_sheet.add_text(".param k=1\n.step param k list 1 2 3", Point(0, 500), TextKind.DIRECTIVE)
    circuit = Circuit(project)
    circuit.allow_code()
    results = circuit.run()
    assert [results.values("V(out)", run)[-1] for run in range(3)] == pytest.approx([2, 4, 6], rel=0.02)


@pytest.mark.usefixtures("scripts")
def test_blocks_on_other_sheets_are_apart() -> None:
    child = sheet_with_block('OUTPUTS = ["y", "q: bool"]\nn = 0\n\ndef step(time, u, clk: bool):\n    global n\n    n += u\n    return n, clk\n')
    inner = child.root_sheet
    for part in [part for part in inner.components.values() if part.reference == "V1"]:
        inner.remove(part.id)
    block_in(child).params["sample"] = "10u"
    inner.texts.clear()
    for label in inner.labels.values():
        label.port = {"in": PortDirection.INPUT, "out": PortDirection.OUTPUT}.get(label.name)
    inner.name = "child"
    top = Schematic("Main")
    for index, level in enumerate((1, 2)):
        block = top.place(make_box_symbol("child", ["in"], ["out"], kind=SymbolKind.BLOCK), Point(300, 200 * index), reference=f"X{index + 1}")
        block.sheet = "child"
        source = top.place(S["voltage"], Point(0, 200 * index), value=f"DC {level}", reference=f"V{index + 1}")
        for at, name in ((block.pin_position(1), f"in{index}"), (block.pin_position(2), f"out{index}"),
                         (source.pin_position(1), f"in{index}"), (source.pin_position(2), "0")):  # fmt: skip
            top.add_label(name, at)
    top.add_text(".tran 1u 95u", Point(0, 500), TextKind.DIRECTIVE)
    project = Project.single(top)
    project.add_sheet(inner)
    circuit = Circuit(project)
    assert circuit.allow_code() == ["U1 (Python)"]
    results = circuit.run()
    assert [results[f"V(out{index})"][-1] for index in range(2)] == pytest.approx([10, 20], rel=0.02)


@pytest.mark.ngspice
def test_parameters_change_while_it_runs() -> None:
    project = sheet_with_block()
    before = NetlistGenerator(project).generate()
    block_in(project).params["gain"] = "5"
    changes = live_changes(before, NetlistGenerator(project).generate())
    assert changes and len(changes) == 1
    try:
        session = NgspiceSession(load_library())
    except NgspiceError as exc:
        pytest.skip(str(exc))
    try:
        approve(item.mark for item in findings(before.lines))
        session.load(realtime_deck(before.lines, 1e-6))
        session.run()
        deadline = time.monotonic() + 10
        while (not session.plots or len(session.plots[-1]) < 200) and time.monotonic() < deadline:
            time.sleep(0.005)
        session.alter(changes)
        count = len(session.plots[-1])
        while len(session.plots[-1]) < count + 200 and time.monotonic() < deadline:
            time.sleep(0.005)
        session.stop()
        values = session.plots[-1].read("out")
        assert values[100] == pytest.approx(2, rel=0.02) and values[-1] == pytest.approx(5, rel=0.02)
    finally:
        session.close()


# -- QSPICE ------------------------------------------------------------------------------------ #

QSPICE_CODE = """\
union uData { bool b; double d; float f; int i; char *str; };

extern "C" __declspec(dllexport) void amp(struct sAMP **opaque, double t, union uData *data)
{
   double IN     = data[0].d; // input
   double gain   = data[1].d; // input parameter
   double &OUT   = data[2].d; // output
   OUT = gain * IN;
}

extern "C" __declspec(dllexport) void Trunc(struct sAMP *inst, double t, union uData *data, double *timestep)
{
   double &OUT   = data[1].d; // other places are of no concern
}
"""
QSPICE_SHEET = """\
\xff\xd8\xff\xdb\xabschematic
  \xabcomponent (0,0) 0 0
    \xabsymbol amp
      \xabtype: \xd8(.DLL)\xbb
      \xabdescription: a block\xbb
      \xabshorted pins: false\xbb
      \xabrect (-300,300) (300,-300) 0 0 0 0x0 0x0 -1 0 -1\xbb
      \xabtext (0,100) 1 13 0 0x0 -1 -1 "X1"\xbb
      \xabtext (0,0) 1 13 0 0x0 -1 -1 "amp"\xbb
      \xabtext (0,-100) 1 13 0 0x0 -1 -1 "double gain=0x10"\xbb
      \xabpin (-300,0) (0,0) 1 7 17 0x0 -1 "IN"\xbb
      \xabpin (300,0) (0,0) 1 11 18 0x0 -1 "OUT"\xbb
    \xbb
  \xbb
  \xabnet (-300,0) 1 7 0 "A"\xbb
  \xabnet (300,0) 1 7 0 "B"\xbb
\xbb
"""


def test_blocks_of_qspice_come_with_their_code(tmp_path: Path) -> None:
    path = tmp_path / "amp test.qsch"
    path.write_bytes(QSPICE_SHEET.encode("latin-1"))
    result = import_file(path)
    block = next(part for part in result.project.root_sheet.components.values() if part.reference == "X1")
    assert not block.enabled and any("neither amp.cpp nor amp.v" in item.message for item in result.diagnostics)
    (tmp_path / "amp.cpp").write_text(QSPICE_CODE, "utf-8")
    result = import_file(path)
    block = next(part for part in result.project.root_sheet.components.values() if part.reference == "X1")
    assert block.enabled and block.params["gain"] == "16"
    lines = NetlistGenerator(result.project).generate().lines
    assert [item.title for item in security.missing(lines)] == ["X1 (C++)"]
    files = export_project(result.project, "copy").files
    assert files["amp.cpp"].decode() == QSPICE_CODE and "double gain=0x10".encode() in files["copy.qsch"]
    block.params["gain"] = "3"
    assert b"double gain=3" in export_project(result.project, "copy").files["copy.qsch"]
