"""Tests of Qucs-S schematics. The samples follow the source code of the program, which is not needed."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from core.models import NetlistGenerator, Orientation, Pin, Point, Project, Rotation, Schematic, SymbolKind
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import ParseError
from io_parsers.formats import export_file, import_file
from io_parsers.qucs import spice_value
from io_parsers.spice import parse_spice, to_project
from tests.conftest import RunNgspice, wiring
from tests.test_kicad import CIRCUIT


def write(folder: Path, components: str, wires: str = "", symbol: str = "", name: str = "a.sch") -> Path:
    path = folder / name
    path.write_text(
        f"<Qucs Schematic 25.1.2>\n<Properties>\n  <View=0,0,800,800,1,0,0>\n</Properties>\n<Symbol>\n{symbol}</Symbol>\n<Components>\n{components}"
        f"</Components>\n<Wires>\n{wires}</Wires>\n<Diagrams>\n</Diagrams>\n<Paintings>\n</Paintings>\n", "utf-8",
    )  # fmt: skip
    return path


DIVIDER = """  <Vdc V1 1 100 200 18 -26 0 1 "10 V" 1>
  <GND * 1 100 230 0 0 0 0>
  <R R1 1 200 170 -26 15 0 0 "1 kOhm" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <R R2 1 300 200 15 -26 0 1 "3 kOhm" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <GND * 1 300 230 0 0 0 0>
  <R R3 0 400 200 15 -26 0 1 "1 Ohm" 1>
  <.TR TR1 1 500 100 0 50 0 0 "lin" 1 "0" 1 "1 ms" 1 "101" 0>
"""
WIRES = """  <100 170 170 170 "" 0 0 0 "">
  <230 170 300 170 "out" 260 140 20 "">
"""


def test_a_divider(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    result = import_file(write(tmp_path, DIVIDER, WIRES))
    netlist = NetlistGenerator(result.project).generate()
    assert ".tran" in netlist.text and "R3" not in netlist.text
    assert run_ngspice(netlist, "v(out)")["v(out)"] == pytest.approx(7.5)


def test_values() -> None:
    assert [spice_value(text) for text in ("1 kOhm", "10 us", "5 V", "1u")] == ["1k", "10u", "5", "1u"]
    assert spice_value("2 MOhm").casefold() == "2meg"


def test_subcircuits(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    write(
        tmp_path,
        '  <Port P1 1 100 100 -23 12 0 0 "1" 1 "analog" 0>\n  <R R1 1 130 100 -26 15 0 0 "1 kOhm" 1>\n  <Port P2 1 160 100 4 12 1 2 "2" 1 "analog" 0>\n',
        name="part.sch",
    )
    parts = DIVIDER.replace('<R R1 1 200 170 -26 15 0 0 "1 kOhm" 1', '<Sub SUB1 1 200 170 -26 15 0 0 "part.sch" 0').split("\n")
    parts[2] = '  <Sub SUB1 1 200 170 -26 15 0 0 "part.sch" 0>'
    result = import_file(write(tmp_path, "\n".join(parts), WIRES))
    assert len(result.project.sheets) == 2
    assert run_ngspice(NetlistGenerator(result.project).generate(), "v(out)")["v(out)"] == pytest.approx(7.5)


def test_unknown_parts_and_missing_files(tmp_path: Path) -> None:
    result = import_file(write(tmp_path, DIVIDER + '  <MLIN MS1 1 600 300 -26 15 0 0 "Subst1" 1>\n  <Sub SUB1 1 700 300 0 0 0 0 "gone.sch" 1>\n', WIRES))
    messages = " ".join(item.message for item in result.diagnostics)
    assert "MS1" in messages and "gone" in messages
    assert "MS1" not in NetlistGenerator(result.project).generate().text


def test_damaged_files(tmp_path: Path) -> None:
    path = tmp_path / "a.sch"
    for text in ("", "nonsense", "v 20201211 1\nC 100 100 1 0 0 resistor.sym\n"):
        path.write_text(text)
        with pytest.raises(ParseError):
            import_file(path)
    with pytest.raises(ParseError):
        import_file(write(tmp_path, "  <R R1 1 x y -26 15 0 0>\n"))
    for number in ("1e400", "nan", "9" * 40):  # numbers, but no places on a sheet
        with pytest.raises(ParseError):
            import_file(write(tmp_path, f"  <R R1 1 {number} 0 -26 15 0 0>\n"))


def test_there_and_back(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    circuit = to_project(parse_spice(CIRCUIT.replace(".end\n", ".tran 1u 2m\n.ac dec 10 1 1meg\n.end\n")), "amplifier").project
    files, _ = export_file(circuit, tmp_path / "out" / "amplifier.sch")
    again = import_file(files[0]).project
    points = ("v(b)", "v(c)", "v(e)", "v(out)", "v(y)")
    texts = [NetlistGenerator(project).generate() for project in (circuit, again)]
    assert ".tran" in texts[1].text and ".ac dec" in texts[1].text
    found = [run_ngspice(netlist, *points) for netlist in texts]
    assert found[0] == pytest.approx(found[1], rel=1e-5)


@pytest.mark.parametrize("mirrored", [False, True])
def test_simple_parts_in_all_directions(tmp_path: Path, mirrored: bool) -> None:
    sheet = Schematic("s")
    for index, name in enumerate(["resistor", "capacitor", "inductor", "voltage", "current"] * 5):
        part = sheet.place(BUILTIN_SYMBOLS[name], Point(index % 6 * 300, index // 6 * 300), orientation=Orientation(Rotation(index % 4), mirrored))
        for pin, at in part.pin_positions():
            sheet.add_label("0" if pin.number == 1 else f"n{index}", at)
    files, _ = export_file(Project.single(sheet), tmp_path / "s.sch")
    assert len(files) == 1
    again = import_file(files[0]).project.root_sheet
    assert wiring(again) == wiring(sheet)
    assert all(part.symbol.kind is not SymbolKind.BLOCK for part in again.components.values())

@pytest.mark.parametrize("length", [20, 50, 60, 70, 130])
@pytest.mark.parametrize("turn", range(8))
def test_parts_of_any_length(tmp_path: Path, length: int, turn: int) -> None:
    symbol = replace(BUILTIN_SYMBOLS["resistor"], name="other", graphics=(), pins=(Pin(1, "1", Point(10, 10)), Pin(2, "2", Point(10, 10 + length))))
    sheet = Schematic("s")
    for index in range(3):  # in a row
        part = sheet.place(symbol, Orientation(Rotation(turn % 4), turn > 3).apply(Point(0, index * length)), value=f"{index + 1}k",
                           orientation=Orientation(Rotation(turn % 4), turn > 3))  # fmt: skip
        sheet.add_label(f"n{index}", part.pin_position(1))
    files, _ = export_file(Project.single(sheet), tmp_path / "s.sch")
    assert wiring(import_file(files[0]).project.root_sheet) == wiring(sheet)
    assert len(files) == 1 or length == 20  # which may leave no room


def test_a_longer_part_does_not_end_on_a_crossing(tmp_path: Path) -> None:
    symbol = replace(BUILTIN_SYMBOLS["resistor"], name="other", graphics=(), pins=(Pin(1, "1", Point(0, 0)), Pin(2, "2", Point(0, 50))))
    sheet = Schematic("s")
    sheet.place(symbol, Point(0, 0), value="1k")
    sheet.place(BUILTIN_SYMBOLS["resistor"], Point(200, 0), value="2k")
    for x, y, end_x, end_y in ((0, 0, 0, -50), (-50, -10, 50, -10), (0, 50, 0, 100), (-50, 60, 50, 60)):
        sheet.add_wire(Point(x, y), Point(end_x, end_y))
    for name, x, y in (("above", -50, -10), ("below", 50, 60), ("first", 0, -50), ("second", 0, 100)):
        sheet.add_label(name, Point(x, y))
    files, _ = export_file(Project.single(sheet), tmp_path / "s.sch")
    again = import_file(files[0]).project.root_sheet
    assert wiring(again) == wiring(sheet)
    connectivity = again.connectivity()
    (part,) = (part for part in again.components.values() if part.reference == "R1")
    assert [connectivity.net_of_pin(part.id, number).name for number in (1, 2)] == ["first", "second"]
