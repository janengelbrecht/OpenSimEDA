"""Tests of KiCad schematics. The program itself checks the exported ones where it is installed."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.models import NetlistError, NetlistGenerator, Orientation, Point, Project, Rotation, Schematic, SymbolKind
from core.symbols import BUILTIN_SYMBOLS
from io_parsers import kicad
from io_parsers.common import ParseError
from io_parsers.formats import export_file, import_file
from io_parsers.kicad_sim import spice_number
from io_parsers.spice import parse_spice, to_project
from tests.conftest import RunNgspice, is_part, wiring


def lib(name: str, *pins: tuple[str, str, float, float], power: bool = False) -> str:
    drawn = "".join(
        f'(pin passive line (at {x} {y} 0) (length 0) (name "{title}" (effects (font (size 1.27 1.27)))) (number "{number}" (effects (font (size 1.27 1.27)))))'
        for number, title, x, y in pins
    )
    return (
        f'(symbol "lib:{name}" {"(power)" if power else ""} (in_bom yes) (on_board yes)'
        f' (symbol "{name}_0_1" (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0) (type default)) (fill (type none))))'
        f' (symbol "{name}_1_1" {drawn}))'
    )


UPRIGHT = (("1", "~", 0, 3.81), ("2", "~", 0, -3.81))
LIBRARY = "(lib_symbols " + "".join((
    lib("R", *UPRIGHT), lib("V", *UPRIGHT), lib("D", ("1", "K", 0, 3.81), ("2", "A", 0, -3.81)),
    lib("GND", ("1", "GND", 0, 0), power=True), lib("VCC", ("1", "VCC", 0, 0), power=True), lib("U", ("1", "IN", -5.08, 0), ("2", "OUT", 5.08, 0)),
)) + ")"  # fmt: skip


def symbol(name: str, reference: str, value: str, x: float, y: float, turn: int = 0, mirror: str = "", **fields: str) -> str:
    texts = {"Reference": reference, "Value": value, **{key.replace("_", "."): text for key, text in fields.items()}}
    properties = "".join(f'(property "{key}" "{text}" (at {x} {y} 0))' for key, text in texts.items())
    return f'(symbol (lib_id "lib:{name}") (at {x} {y} {turn}) {f"(mirror {mirror})" if mirror else ""} (unit 1) (uuid "{name}{reference}{x}") {properties})'


def wire(*ends: float) -> str:
    return f'(wire (pts (xy {ends[0]} {ends[1]}) (xy {ends[2]} {ends[3]})) (stroke (width 0) (type default)) (uuid "{ends}"))'


def write(folder: Path, name: str, *items: str) -> Path:
    path = folder / name
    path.write_text(f'(kicad_sch (version 20250114) (generator "eeschema") (uuid "{name}") (paper "A4") {LIBRARY} {" ".join(items)})', "utf-8")
    return path


def test_a_divider(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    path = write(
        tmp_path, "a.kicad_sch",
        symbol("V", "V1", "10", 50.8, 53.34, Sim_Device="V", Sim_Type="DC", Sim_Params="dc=10"), symbol("VCC", "#PWR1", "VCC", 50.8, 49.53),
        symbol("GND", "#PWR2", "GND", 50.8, 57.15), symbol("R", "R1", "4k7", 76.2, 53.34, Footprint="Resistor_SMD:R_0805"),
        symbol("VCC", "#PWR3", "VCC", 76.2, 49.53), wire(76.2, 57.15, 76.2, 63.5), symbol("R", "R2", "4K7", 76.2, 67.31, 180),
        symbol("GND", "#PWR4", "GND", 76.2, 71.12), '(label "mid" (at 76.2 60.96 0))', '(text ".tran 1u 1m" (at 20 20 0))',
        '(text "Only a note" (at 20 30 0))',
    )  # fmt: skip
    result = import_file(path)
    assert not result.diagnostics
    netlist = NetlistGenerator(result.project).generate()
    assert ".tran 1u 1m" in netlist.text and "Only a note" not in netlist.text
    assert run_ngspice(netlist, "v(mid)") == {"v(mid)": 5}
    part = next(part for part in result.project.root_sheet.components.values() if part.reference == "R1")
    assert part.attributes["Footprint"] == "Resistor_SMD:R_0805"


@pytest.mark.parametrize("mirror", ["", "x", "y"])
@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_rotations(tmp_path: Path, turn: int, mirror: str) -> None:
    """The first pin is up in the library; a sheet turns it to the left, and a mirror acts after that."""
    way = {0: (0, -1), 90: (-1, 0), 180: (0, 1), 270: (1, 0)}[turn]
    way = {"": way, "x": (way[0], -way[1]), "y": (-way[0], way[1])}[mirror]
    path = write(tmp_path, "a.kicad_sch", symbol("R", "R1", "1k", 50.8, 50.8, turn, mirror))
    part = next(iter(import_file(path).project.root_sheet.components.values()))
    span = part.pin_position(1) - part.pin_position(2)
    assert (span.x, span.y) == (way[0] * 60, way[1] * 60)


def test_models_and_pin_order(tmp_path: Path) -> None:
    (tmp_path / "models.lib").write_text(".model DFAST D(IS=1n)\n.subckt AMP in out\nR1 in out 1k\n.ends\n")
    path = write(
        tmp_path, "a.kicad_sch",
        symbol("D", "D1", "x", 50.8, 53.34, Sim_Library="models.lib", Sim_Name="DFAST", Sim_Device="D", Sim_Pins="1=K 2=A"),
        '(label "k" (at 50.8 49.53 0))', '(label "a" (at 50.8 57.15 0))',
        symbol("U", "U1", "x", 76.2, 76.2, Sim_Library="models.lib", Sim_Name="AMP", Sim_Device="SUBCKT", Sim_Pins="1=out 2=in"),
        '(label "k" (at 71.12 76.2 0))', '(label "a" (at 81.28 76.2 0))',
        symbol("U", "U2", "mystery", 101.6, 76.2), symbol("U", "U3", "off", 127, 76.2, Sim_Enable="0"),
    )  # fmt: skip
    result = import_file(path)
    text = NetlistGenerator(result.project).generate().text
    assert re.search(r"^D1 a k DFAST", text, re.MULTILINE) and re.search(r"^X_U1 a k AMP", text, re.MULTILINE)
    assert "IS=1n" in text and "U2" not in text and "U3" not in text
    assert any("U2" in item.message for item in result.diagnostics)


def test_sheets(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    write(tmp_path, "child.kicad_sch", symbol("R", "R1", "1k", 50.8, 53.34), '(hierarchical_label "in" (shape input) (at 50.8 49.53 0))',
          '(hierarchical_label "out" (shape output) (at 50.8 57.15 0))')  # fmt: skip
    sheets = [
        f'(sheet (at {x} 50.8) (size 20.32 10.16) (uuid "s{x}") (property "Sheetname" "part{x}") (property "Sheetfile" "child.kicad_sch")'
        f' (pin "in" input (at {x} 55.88 180)) (pin "out" output (at {x + 20.32} 55.88 0)))'
        for x in (76.2, 127.0)
    ]
    path = write(
        tmp_path, "top.kicad_sch", *sheets, symbol("V", "V1", "9", 50.8, 59.69, Sim_Device="V", Sim_Params="dc=9", Sim_Type="DC"),
        wire(50.8, 55.88, 76.2, 55.88), symbol("GND", "#PWR1", "GND", 50.8, 63.5), wire(96.52, 55.88, 127, 55.88), '(label "mid" (at 101.6 55.88 0))',
        symbol("R", "R9", "1k", 147.32, 59.69), symbol("GND", "#PWR2", "GND", 147.32, 63.5),
    )  # fmt: skip
    project = import_file(path).project
    assert len(project.sheets) == 2 and sum(part.symbol.kind is SymbolKind.BLOCK for part in project.root_sheet.components.values()) == 2
    assert run_ngspice(NetlistGenerator(project).generate(), "v(mid)")["v(mid)"] == pytest.approx(6)
    files, _ = export_file(project, tmp_path / "out" / "again.kicad_sch")
    assert len(files) == 2
    again = NetlistGenerator(import_file(files[0]).project).generate()
    assert run_ngspice(again, "v(mid)")["v(mid)"] == pytest.approx(6)


def test_a_sheet_in_itself_and_one_that_is_missing(tmp_path: Path) -> None:
    sheet = '(sheet (at 50.8 50.8) (size 20.32 10.16) (uuid "s") (property "Sheetname" "x") (property "Sheetfile" "{}"))'
    path = write(tmp_path, "a.kicad_sch", sheet.format("a.kicad_sch"))
    with pytest.raises(NetlistError, match="contains itself"):
        NetlistGenerator(import_file(path).project).generate()
    missing = import_file(write(tmp_path, "b.kicad_sch", sheet.format("gone.kicad_sch")))
    assert any("gone" in item.message for item in missing.diagnostics)


def test_damaged_files(tmp_path: Path) -> None:
    path = tmp_path / "a.kicad_sch"
    for text in ("", "nonsense", "(kicad_sch", "(kicad_pcb (version 1))", '(kicad_sch (symbol (lib_id "lib:R") (at x y 0)))',
                 '(kicad_sch (symbol (lib_id "lib:R") (at 1e400 0 0)))', '(kicad_sch (symbol (lib_id "lib:R") (at nan 0 0)))', "(" * 5000, '(kicad_sch "open'):
        path.write_text(text)
        with pytest.raises(ParseError):
            import_file(path)


def test_numbers() -> None:
    assert [spice_number(text) for text in ("4k7", "4K7", "10")] == ["4.7k", "4.7K", "10"]
    assert spice_number("1M").casefold() == "1meg"


CIRCUIT = """amplifier
V1 vcc 0 12
V2 in 0 SIN(0 10m 1k) AC 1
C1 in b 10u
R1 vcc b 47k
R2 b 0 10k
R3 vcc c 2.2k
Q1 c b e QX
R4 e 0 470
D1 c out DX
R5 out 0 10k
M1 out c 0 0 MX W=10u L=1u
E1 y 0 out 0 2
R6 y 0 1k
X1 y 0 LOAD
.model QX NPN(BF=200)
.model DX D(IS=1n)
.model MX NMOS(VTO=1 KP=1m)
.subckt LOAD a b
R1 a b 1k
.ends
.end
"""


@pytest.fixture
def circuit() -> Project:
    return to_project(parse_spice(CIRCUIT), "amplifier").project


def test_there_and_back(tmp_path: Path, circuit: Project, run_ngspice: RunNgspice) -> None:
    files, _ = export_file(circuit, tmp_path / "amplifier.kicad_sch")
    again = import_file(files[0])
    assert not again.diagnostics
    assert wiring(again.project.root_sheet) == wiring(circuit.root_sheet)
    points = ("v(b)", "v(c)", "v(e)", "v(out)", "v(y)")
    found = [run_ngspice(NetlistGenerator(project).generate(), *points) for project in (circuit, again.project)]
    assert found[0] == pytest.approx(found[1], rel=1e-5)


def find_kicad() -> str | None:
    """Return the command-line program of KiCad."""
    installed = sorted(Path(os.environ.get("PROGRAMFILES", "/usr/bin")).glob("KiCad/*/bin/kicad-cli.exe"))
    return str(installed[-1]) if installed else shutil.which("kicad-cli")


def test_kicad_makes_the_same_netlist(tmp_path: Path, circuit: Project, run_ngspice: RunNgspice) -> None:
    program = find_kicad()
    if program is None:
        pytest.skip("KiCad is not installed")
    files, _ = export_file(circuit, tmp_path / "amplifier.kicad_sch")
    (tmp_path / "amplifier.kicad_pro").write_text("{}")  # it finds libraries next to this
    target = tmp_path / "kicad.cir"
    done = subprocess.run([program, "sch", "export", "netlist", "--format", "spice", "-o", str(target), str(files[0])],
                          capture_output=True, text=True, timeout=90, check=False)  # fmt: skip
    assert target.exists(), done.stderr
    theirs = to_project(parse_spice(target.read_text("utf-8")), "kicad", tmp_path).project
    names = {part.reference for part in circuit.root_sheet.components.values() if is_part(part)}
    assert {part.reference for part in theirs.root_sheet.components.values() if is_part(part)} == names

    def output(project: Project) -> dict[str, float]:
        connectivity = project.root_sheet.connectivity()
        load = next(part for part in project.root_sheet.components.values() if part.reference == "R6")
        net = next(net for pin in (1, 2) if not (net := connectivity.net_of_pin(load.id, pin)).is_ground)
        return {"y": next(iter(run_ngspice(NetlistGenerator(project).generate(), f'v("{net.name}")').values()))}

    assert output(theirs) == pytest.approx(output(circuit), rel=1e-4)


def test_all_parts_survive(tmp_path: Path) -> None:
    sheet = Schematic("all")
    symbols = [item for item in BUILTIN_SYMBOLS.values() if item.kind is SymbolKind.DEVICE and item.pins]
    for index, item in enumerate(symbols):
        turn = Orientation(Rotation(index % 4), index % 8 > 3)
        part = sheet.place(item, Point(index % 10 * 400, index // 10 * 400), orientation=turn)
        for pin, at in part.pin_positions():
            sheet.add_label("0" if pin.number == 1 else f"n{index}_{pin.number}", at)
    project = Project.single(sheet)
    files, _ = export_file(project, tmp_path / "all.kicad_sch")
    assert wiring(import_file(files[0]).project.root_sheet) == wiring(sheet)


def test_syntax() -> None:
    tree = kicad.parse('(a "b \\"c\\"" (d 1 2) e)')
    assert "d" in repr(tree) and 'b "c"' in repr(tree).replace("\\", "")

def test_new_names_are_used_everywhere(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    """KiCad wants a number at the end of each name."""
    source = """names
Vin in 0 AC 1 DC 2
R in out 1k
R1 out sense {Rload}
Rload out 0 1k
Vsense sense 0 0
Fcopy 0 copy Vsense 2
Rcopy copy 0 1k
Bcopy more 0 V=1000*I(Vsense)
Rmore more 0 1k
.param Rload=2k
.noise V(out) Vin dec 5 1 1k
.dc Vin 0 1 1 Vsense 0 1 1
.end
"""
    project = to_project(parse_spice(source), "names").project
    files, _ = export_file(project, tmp_path / "names.kicad_sch")
    again = NetlistGenerator(import_file(files[0]).project).generate()
    assert ".noise V(out) Vin1 dec" in again.text and ".dc Vin1 0 1 1 Vsense1 0 1 1" in again.text and ".param Rload=2k" in again.text
    assert re.search(r"^R1 out sense \{Rload\}", again.text, re.MULTILINE | re.IGNORECASE), "it has a number already"
    points = ("v(out)", "v(copy)", "v(more)")
    assert run_ngspice(again, *points) == pytest.approx(run_ngspice(NetlistGenerator(project).generate(), *points))
