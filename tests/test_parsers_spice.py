"""Tests of the SPICE netlist parser."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from core.models import NetlistGenerator, SymbolKind
from io_parsers.common import ParseError, decode_text, split_parameters, split_tokens
from io_parsers.spice import (
    ModelCard,
    Subcircuit,
    export_project,
    find_definition,
    parse_spice,
    read_project,
    to_project,
)
from tests.conftest import RunNgspice

AMPLIFIER = """Amplifier
* a comment
V1 vcc 0 DC 10
V2 in 0 DC 0 AC 1
R1 vcc b 90k
R2 b 0 10k
C1 in b 1u
Q1 c b e QX
RC vcc c
+ 4k
RE e 0 1k
X1 c out half gain = 2
.model QX NPN(IS=1e-14
+ BF=200)
.subckt half a b PARAMS: gain=1
R1 a b {1k*gain}
R2 b 0 {1k*gain}
.ends half
.op
.end
"""


def test_text_survives_a_round_trip() -> None:
    first = parse_spice(AMPLIFIER)
    again = parse_spice(first.text())
    assert again == first
    assert again.text() == first.text()


def test_statements_are_understood() -> None:
    source = parse_spice(AMPLIFIER)
    model = source.models()["qx"]
    assert isinstance(model, ModelCard)
    assert (model.kind, model.params) == ("NPN", {"is": "1e-14", "bf": "200"})
    half = source.subcircuits()["half"]
    assert isinstance(half, Subcircuit)
    assert (half.ports, half.params) == (["a", "b"], {"gain": "1"})


def test_drawn_netlist_simulates_the_same(run_ngspice: RunNgspice) -> None:
    result = to_project(parse_spice(AMPLIFIER), "amplifier")
    drawn = run_ngspice(NetlistGenerator(result.project).generate(), "v(c)", "v(out)", "v(e)")
    assert not result.diagnostics
    assert drawn["v(out)"] == pytest.approx(drawn["v(c)"] / 2, rel=1e-6)
    assert drawn["v(e)"] == pytest.approx(0.36, abs=0.1)


def test_unclosed_subcircuit_is_an_error() -> None:
    with pytest.raises(ParseError, match="line 2"):
        parse_spice("t\n.subckt a b\nR1 b 0 1\n")


def test_library_definition_brings_its_dependencies() -> None:
    library = parse_spice(".model DX D(IS=1f mfg=Acme)\n.subckt a p\nD1 p 0 DX\n.ends\n.model DY D\n", has_title=False)
    found = find_definition(library, "A")
    assert found is not None
    assert "DX D(IS=1f)" in found and "DY" not in found


def test_tokens_and_encodings(tmp_path: Path) -> None:
    assert split_tokens("SIN(0 1 1k) a = {b + c} x") == ["SIN(0 1 1k)", "a={b + c}", "x"]
    assert split_parameters(["1k", "tc=1", "m=2"]) == (["1k"], {"tc": "1", "m": "2"})
    for encoding in ("utf-8", "cp1252", "utf-16-le", "utf-16"):
        assert decode_text("Version 1\u00b5\r\n".encode(encoding)) == "Version 1\u00b5\n"


def test_project_survives_a_round_trip(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    project = to_project(parse_spice(AMPLIFIER), "amplifier").project
    export_project(project, "amplifier").write(tmp_path)
    again = read_project(tmp_path / "amplifier.cir")
    assert not again.diagnostics
    names = ("v(c)", "v(out)", "v(e)")
    first, second = (run_ngspice(NetlistGenerator(item).generate(), *names) for item in (project, again.project))
    assert first == pytest.approx(second)


def test_transistors_with_more_pins() -> None:
    text = "t\nQ1 c b e s dt QX\nM1 d g s b MX\nR1 c 0 1\n.model QX NPN(level=4)\n.model MX NMOS\n.end\n"
    result = to_project(parse_spice(text), "t")
    parts = {part.reference: part for part in result.project.root_sheet.components.values()}
    assert len(parts["Q1"].symbol.pins) == 5
    assert "Q1 c b e s dt QX" in NetlistGenerator(result.project).generate().body


def test_control_block_may_end_with_the_file() -> None:
    result = to_project(parse_spice("t\nR1 a 0 1\n.control\nrun\n.end\n"), "t")
    assert result.diagnostics
    assert "R1 a 0 1" in NetlistGenerator(result.project).generate().body


def test_repeated_names_get_new_ones() -> None:
    result = to_project(parse_spice("t\nR1 a 0 1\nR1 a b 2\nR2 b 0 3\n.end\n"), "t")
    names = [part.reference for part in result.project.root_sheet.components.values() if part.symbol.kind is SymbolKind.DEVICE]
    assert len(names) == len(set(names)) == 3
    assert result.diagnostics


def test_large_netlists_are_drawn_quickly() -> None:
    lines = [f"R{i} n{i // 2} n{i % 700} {i + 1}" for i in range(3000)]
    start = time.perf_counter()
    result = to_project(parse_spice("\n".join(["big", *lines, ".end"])), "big")
    body = NetlistGenerator(result.project).generate().body
    assert time.perf_counter() - start < 10
    assert sorted(line for line in body if line[0] == "R") == sorted(lines)
