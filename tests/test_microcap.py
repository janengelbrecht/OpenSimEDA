"""Tests of Micro-Cap circuits. The samples follow public descriptions of the format; the program is not needed."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from core.models import NetlistGenerator, Orientation, Pin, Point, Project, Rotation, Schematic
from core.symbols import BUILTIN_SYMBOLS
from io_parsers import microcap
from io_parsers.common import ParseError
from io_parsers.formats import FORMATS, export_file, import_file
from io_parsers.spice import parse_spice, to_project
from tests.conftest import RunNgspice, is_part, wiring

HEAD = "[Main]\nFileType=CIR\nVersion=9.00\nProgram=Micro-Cap\n\n"
KINDS = """[shapedef]
Name=Resistor
PolyOpen=4
PolyLine=0,0
PolyLine=16,0
PolyLine=24,8
PolyLine=48,0
Ellipse=0,0,8,8

[shapedef]
Name=Opamp5
Root="Resistor.root",8,8,1
Line=0,0,8,8

[compdef]
Name=Resistor
Definition=Resistor
Shape=Resistor
PinCnt=2
Pin="Plus",6,0,-10,-4
Pin="Minus",0,0,-14,-4

[compdef]
Name=LM324
Definition=Opamp
Shape=Opamp5
PinCnt=5
Pin="Plus input",0,0,0,0
Pin="Minus input",0,6,0,0
Pin="VEE",4,7,0,0
Pin="Output",9,3,0,0
Pin="VCC",4,-1,0,0

[compdef]
Name=Cell
Definition=Subckt
Shape=None
PinCnt=2
Pin="2",a,6,0,0,0
Pin="1",a,0,0,0,0

"""


def comp(name: str, x: int, y: int, turn: int = 0, **attributes: str) -> str:
    lines = [f"[Comp]\nName={name}\nGrid={x},{y}" + (f"\nRot={turn}" if turn else ""), ""]
    lines += [f"[Attr]\nONV=8,-25,{key},{value}\nStyle=8192\n" for key, value in attributes.items()]
    return "\n".join(lines) + "\n"


def wire(*ends: int) -> str:
    return f"[Wire]\nGrids={','.join(map(str, ends))}\n\n"


def label(text: str, x: int, y: int) -> str:
    return f'[Grid Text]\nText="{text}"\nGrid={x},{y}\nCBorder=NONE\n\n'


def models(text: str) -> str:
    return f"[Text Area]\nSection=0\nPage=2\nLen={len(text)}\n{text}\n\n"


def read(tmp_path: Path, *pieces: str) -> tuple[Project, list[str]]:
    path = tmp_path / "circuit.cir"
    path.write_text(HEAD + KINDS + "".join(pieces), "cp1252")
    result = import_file(path)
    return result.project, [item.message for item in result.diagnostics]


FOLLOWER = (
    comp("LM324", 36, 22, PART="X1", MODEL="LM324"), comp("Battery", 10, 60, 3, PART="V1", VALUE="15"), comp("Ground", 10, 60, 1),
    comp("Battery", 20, 66, 3, PART="V2", VALUE="15"), comp("Ground", 20, 60, 1), comp("Voltage Source", 10, 40, 3, PART="V3", VALUE="DC 2"),
    comp("Ground", 10, 40, 1), label("Vcc", 10, 54), label("Vcc", 40, 21), label("Vee", 20, 66), label("Vee", 40, 29),
    label("in", 10, 34), label("in", 36, 22), wire(45, 25, 50, 25), wire(50, 25, 50, 35), wire(50, 35, 36, 35), wire(36, 35, 36, 28),
    label("out", 50, 30), comp("Resistor", 50, 25, PART="R1", RESISTANCE="1k", PACKAGE="RC0805"), comp("Ground", 56, 25),
    models(".MODEL LM324 OPA (LEVEL=3 A=100K GBW=1MEG SRP=.5MEG SRN=.5MEG VCC=15 VEE=-15 VPS=13.5 VNS=-14.9 ROUTDC=50)\n.define LOAD 5k"),
    '[Limits]\nAnalysis=Transient\nTRange="1m"\nTStep="1u"\n\n',
)  # fmt: skip


def test_an_amplifier(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    project, messages = read(tmp_path, *FOLLOWER)
    assert not messages
    netlist = NetlistGenerator(project).generate()
    assert ".tran 1u 1m" in netlist.text and ".param LOAD={5k}" in netlist.text
    assert " OPA(" not in netlist.text.upper().replace(" (", "(")
    part = next(part for part in project.root_sheet.components.values() if part.reference == "R1")
    assert part.attributes["Footprint"] == "RC0805" and len(part.symbol.graphics) == 2
    found = run_ngspice(netlist, "v(out)", "v(vcc)", "v(vee)")
    assert found["v(out)"] == pytest.approx(2, rel=1e-2)
    assert (found["v(vcc)"], found["v(vee)"]) == (15, -15)


@pytest.mark.parametrize(
    ("turn", "way"),
    list(enumerate([(6, 0), (0, 6), (-6, 0), (0, -6), (6, 0), (0, -6), (-6, 0), (0, 6)])),
)  # fmt: skip
def test_rotations(tmp_path: Path, turn: int, way: tuple[int, int]) -> None:
    project, _ = read(tmp_path, comp("Resistor", 10, 23, turn, PART="R1", RESISTANCE="1k"))
    part = next(iter(project.root_sheet.components.values()))
    assert part.pin_position(1) == Point((10 + way[0]) * 10, (23 + way[1]) * 10) and part.pin_position(2) == Point(100, 230)


def test_sources_with_models(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    project, messages = read(
        tmp_path, comp("Sine Source", 0, 0, PART="V1", MODEL="60HZ"), comp("Ground", 0, 0), label("a", 6, 0),
        comp("Sine Source", 0, 20, PART="V2", MODEL="CLOCK"), comp("Ground", 0, 20), label("b", 6, 20),
        comp("Sine Source", 0, 40, PART="V3", MODEL="GONE"), comp("Ground", 0, 40), label("c", 6, 40),
        models(".MODEL 60HZ SIN (A=220 F=50 DC=1)\n.MODEL CLOCK PUL (VZERO=1 VONE=4 P1=1u P2=2u P3=5u P4=6u P5=10u)"),
    )  # fmt: skip
    assert messages == ["V3: the model GONE is not in the file"]
    netlist = NetlistGenerator(project).generate()
    found = run_ngspice(netlist, "maximum(a)", "v(b)[0]", "maximum(b)", analysis="tran 10u 20m")
    assert found["maximum(a)"] == pytest.approx(221, rel=1e-3)
    assert found["v(b)[0]"] == 1 and found["maximum(b)"] == pytest.approx(4)
    values = {part.reference: part.value for part in project.root_sheet.components.values()}
    assert values["V2"] == "PULSE(1 4 1u 1u 1u 3u 10u)"


def test_subcircuits_and_unknown_parts(tmp_path: Path) -> None:
    project, messages = read(
        tmp_path, comp("Cell", 0, 0, PART="X1", NAME="Cell1"), label("a", 0, 0), label("b", 6, 0), comp("Cell", 0, 20, PART="X2", NAME="Lost"),
        comp("Macro9", 0, 40, PART="X3"), comp("Diode", 0, 60, PART="D1", MODEL="DX"), label("Just a note", 90, 90),
        models(".SUBCKT Cell1 1 2\nR1 1 2 1k\n.ENDS\n.MODEL RMOD RES(R=1)"),
    )  # fmt: skip
    assert any("X2" in message and "X3" in message for message in messages) and any("DX" in message for message in messages)
    text = NetlistGenerator(project).generate().text
    line = next(line for line in text.splitlines() if line.upper().startswith("X1"))
    assert line.split()[1:] == ["a", "b", "Cell1"]
    assert "RMOD" not in text and "Lost" not in text and text.lower().count(".subckt cell1") == 1


def test_files_are_told_apart(tmp_path: Path) -> None:
    assert not microcap.is_microcap("title\nR1 1 0 1k\n")
    netlist = tmp_path / "plain.cir"
    netlist.write_text("for Micro-Cap\nR1 1 0 1k\n.end\n")
    assert [part.reference for part in import_file(netlist).project.root_sheet.components.values() if is_part(part)] == ["R1"]
    with pytest.raises(ParseError):
        microcap.read_project(netlist)


@pytest.mark.parametrize("damage", ["[Comp]\nName=Resistor\nGrid=x,y\n", '[compdef]\nName=A\nPin="1"\n', "[Wire]\nGrids=1,2\n", "[Comp]\nName=Resistor\nGrid=1e400,0\n", "[Comp]\nName=Resistor\n"])
def test_damaged_files(tmp_path: Path, damage: str) -> None:
    with pytest.raises(ParseError):
        read(tmp_path, damage)


def test_export(tmp_path: Path) -> None:
    source = (
        "t\nV1 in 0 DC 5 AC 1\nR1 in out 1k\nC1 out 0 1u\nL1 out x 1m\nD1 x 0 DX\n.model DX D(IS=1n)\n.tran 1u 2m\n.ac dec 10 1 1meg\n.end\n"
    )
    project = to_project(parse_spice(source), "t").project
    kind = next(item for item in FORMATS if item.name == "Micro-Cap circuit")
    files, result = export_file(project, tmp_path / "t.cir", kind)
    assert not result.diagnostics and microcap.is_microcap(files[0].read_text("cp1252"))
    again = import_file(files[0])
    assert not again.diagnostics
    # The pins of a source are one and two here as there.
    assert wiring(again.project.root_sheet) == wiring(project.root_sheet)
    text = NetlistGenerator(again.project).generate().text
    assert all(piece in text for piece in ("DC 5 AC 1", "IS=1n", ".tran 1u 2m", ".ac dec"))


def test_export_in_all_directions_and_what_is_left_out() -> None:
    sheet = Schematic("s")
    for index in range(8):
        part = sheet.place(BUILTIN_SYMBOLS["resistor"], Point(index * 200, 0), value="1k", orientation=Orientation(Rotation(index % 4), index > 3))
        for number, name in ((1, f"a{index}"), (2, f"b{index}")):
            sheet.add_label(name, part.pin_position(number))
    transistor = sheet.place(BUILTIN_SYMBOLS["npn"], Point(0, 400))
    project = Project.single(sheet)
    result = microcap.export_project(project, "s")
    assert len(result.diagnostics) == 1 and transistor.reference in result.diagnostics[0].message
    again = microcap.read_text_project(next(iter(result.files.values())).decode("cp1252"), "s", Path())
    sheet.remove(transistor.id)
    assert wiring(again.project.root_sheet) == wiring(sheet)


def test_short_parts_find_room() -> None:
    """The parts of LTspice are shorter; in a tight row, there is no room for longer ones on every side."""
    short = replace(BUILTIN_SYMBOLS["resistor"], name="short", graphics=(), pins=(Pin(1, "1", Point(0, 0)), Pin(2, "2", Point(0, 50))))
    sheet = Schematic("s")
    for index, y in enumerate((0, 50, 100)):
        sheet.place(short, Point(0, y), value=f"{index + 1}k")
    for name, y in (("a", 0), ("b", 50), ("c", 100), ("d", 150), ("other", 160)):
        sheet.add_label(name, Point(0, y))
    result = microcap.export_project(Project.single(sheet), "s")
    assert not result.diagnostics
    again = microcap.read_text_project(next(iter(result.files.values())).decode("cp1252"), "s", Path()).project
    assert wiring(again.root_sheet) == wiring(sheet)
    tight = Schematic("t")
    part = tight.place(short, Point(0, 0), value="1k")
    for name, y in (("a", 0), ("b", 50), ("above", -10), ("below", 60)):
        tight.add_label(name, Point(0, y))
    (warning,) = microcap.export_project(Project.single(tight), "t").diagnostics
    assert part.reference in warning.message


@pytest.mark.parametrize("name", ["resistor", "capacitor", "inductor", "diode", "voltage"])
def test_parts_from_their_library_get_our_drawing(name: str) -> None:
    """The file leaves the drawings to the library of Micro-Cap."""
    ours = BUILTIN_SYMBOLS[name]
    sheet = Schematic("s")
    sheet.place(ours, Point(0, 0), value="DX" if name == "diode" else "1")
    sheet.add_text(".model DX D(IS=1n)")
    result = microcap.export_project(Project.single(sheet), "s")
    again = microcap.read_text_project(next(iter(result.files.values())).decode("cp1252"), "s", Path()).project
    (part,) = (item for item in again.root_sheet.components.values() if is_part(item))
    assert [item.kind for item in part.symbol.graphics] == [item.kind for item in ours.graphics]
    drawn = {part.position + part.orientation.apply(point) for item in part.symbol.graphics for point in item.points}
    if name != "voltage":  # boxes around circles have other corners when turned
        assert drawn == {point for item in ours.graphics for point in item.points}


def test_an_analysis_is_not_read_twice() -> None:
    sheet = Schematic("s")
    sheet.place(BUILTIN_SYMBOLS["resistor"], Point(0, 0), value="1k")
    sheet.add_text(".ac dec 200 1 1k")
    result = microcap.export_project(Project.single(sheet), "s")
    again = microcap.read_text_project(next(iter(result.files.values())).decode("cp1252"), "s", Path()).project
    assert [line for text in again.root_sheet.directives() for line in text.splitlines()] == [".ac dec 200 1 1k"]
