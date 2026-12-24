"""Parts lists and netlists for circuit boards."""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

from core.models import ModelError, Point, PortDirection, Project, Schematic, SymbolKind
from core.packages import PACKAGES
from core.production import (
    BOARD_FORMATS, CHIP, FOOTPRINT, IN_BOM, MANUFACTURER, PART_NUMBER, PINS, Assembly, assembly_nets, attribute, check_board, is_physical,
    kicad_netlist, legs_of, parts_csv, parts_list, parts_xlsx, suggest, take_apart,
)  # fmt: skip
from core.library import Library
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol
from io_parsers.formats import export_file, import_file
from io_parsers.kicad import _all, _first, _word, parse
from tests.test_instrument_ui import wired

KICAD = Path(os.environ.get("KICAD_CLI") or shutil.which("kicad-cli") or r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe")
Nets = set[frozenset[tuple[str, str]]]


def amplifier() -> Schematic:
    """A transistor stage, with a source and a ground that nobody can buy."""
    sheet = Schematic("Main")
    wired(sheet, "voltage", 0, 0, "vcc", "0", value="12")
    wired(sheet, "resistor", 100, 0, "vcc", "c", value="1k")
    wired(sheet, "resistor", 200, 0, "vcc", "b", value="1000")
    wired(sheet, "resistor", 300, 0, "b", "0", value="10k")
    bjt = sheet.place(Library()["BC547"].symbol_def(), Point(400, 0))
    for (_, at), net in zip(bjt.pin_positions(), ("c", "b", "0"), strict=True):
        if net == "0":
            sheet.place(BUILTIN_SYMBOLS["ground"], at)
        else:
            sheet.add_label(net, at)
    return sheet


def filled(project: Project) -> Assembly:
    for (sheet, key), new in suggest(project).items():
        project.sheets[sheet].components[key].attributes.update(new)
    return take_apart(project)


@pytest.mark.standard_library
def test_equal_parts_are_put_together_and_sources_left_out() -> None:
    sheet = amplifier()
    rows = parts_list(take_apart(Project.single(sheet)))
    assert [(row.references, row.value) for row in rows] == [(["Q1"], "BC547"), (["R1", "R2"], "1k"), (["R3"], "10k")]
    sheet.find_component("R2").attributes["tol"] = "1%"  # type: ignore[union-attr]
    assert len(parts_list(take_apart(Project.single(sheet)))) == 4


@pytest.mark.standard_library
def test_attributes_of_other_programs_are_understood_and_the_user_decides() -> None:
    sheet = amplifier()
    part = sheet.find_component("R1")
    source = sheet.find_component("V1")
    assert part is not None and source is not None
    part.attributes |= {"MPN": "RC0805", "mfr": "Yageo", IN_BOM: "no"}
    assert attribute(part, PART_NUMBER) == "RC0805" and attribute(part, MANUFACTURER) == "Yageo"
    assert not is_physical(part) and not is_physical(source)
    source.attributes[IN_BOM] = "yes"
    assert is_physical(source)


@pytest.mark.standard_library
def test_the_legs_of_a_transistor_are_those_of_the_package() -> None:
    """BC547 in TO-92 has collector 1, base 2 and emitter 3; 2N3904 has them the other way round."""
    assembly = filled(Project.single(amplifier()))
    (bjt,) = [piece for piece in assembly.pieces if piece.reference == "Q1"]
    assert bjt.nets == {"1": "c", "2": "b", "3": "GND"} and bjt.is_certain
    assert PACKAGES["2N3904"].units[0] == ("3", "2", "1")
    assert not check_board(assembly)


def test_unknown_legs_are_reported() -> None:
    sheet = Schematic("Main")
    wired(sheet, "npn", 0, 0, "c", "b", "0", value="MINE")
    messages = " ".join(item.message for item in check_board(take_apart(Project.single(sheet))))
    assert "no footprint" in messages and "in the order C B E" in messages
    part = sheet.find_component("Q1")
    assert part is not None and legs_of(part) is None
    part.attributes |= {PINS: "3, 1 2", FOOTPRINT: "Mine:TO"}
    assert not check_board(take_apart(Project.single(sheet)))
    assert take_apart(Project.single(sheet)).pieces[0].nets == {"3": "c", "1": "b", "2": "GND"}


@pytest.mark.standard_library
def test_gates_share_a_package() -> None:
    sheet = Schematic("Main")
    symbol = Library()["74HC00"].symbol_def()
    for number in range(5):
        part = sheet.place(symbol, Point(200 * number, 0))
        for pin, at in part.pin_positions():
            if pin.name == "GND":
                sheet.place(BUILTIN_SYMBOLS["ground"], at)
            else:
                sheet.add_label("vcc" if pin.name == "VCC" else f"{pin.name}{number}", at)
    project = Project.single(sheet)
    assembly = filled(project)
    assert [(piece.reference, len(piece.parts)) for piece in assembly.pieces] == [("IC1", 4), ("IC2", 1)]
    assert assembly.pieces[0].nets["14"] == "vcc" and assembly.pieces[0].nets["7"] == "GND" and len(assembly.pieces[0].nets) == 14
    assert parts_list(assembly)[0].references == ["IC1", "IC2"]
    list(sheet.components.values())[0].attributes[CHIP] = "IC2"
    with pytest.raises(ModelError):  # two gates on the same legs
        take_apart(project)


def test_parts_inside_blocks_are_counted_each_time() -> None:
    child = Schematic("Child")
    wired(child, "resistor", 0, 0, "in", "mid", value="1k")
    wired(child, "resistor", 100, 0, "mid", "0", value="1k")
    next(label for label in child.labels.values() if label.name == "in").port = PortDirection.INPUT
    top = Schematic("Main")
    for x, net in ((0, "a"), (300, "b")):
        block = top.place(make_box_symbol("Child", ["in"], [], kind=SymbolKind.BLOCK), Point(x, 0))
        block.sheet = "Child"
        top.add_label(net, block.pin_position(1))
    project = Project.single(top)
    project.add_sheet(child)
    assembly = take_apart(project)
    assert {piece.reference for piece in assembly.pieces} == {"U1_R1", "U1_R2", "U2_R1", "U2_R2"}
    assert assembly.nets()["GND"] == [("U1_R2", "2"), ("U2_R2", "2")]
    assert {"a", "b", "U1_mid", "U2_mid", "GND"} == set(assembly.nets())


@pytest.mark.standard_library
def test_a_foreign_text_is_no_formula() -> None:
    sheet = amplifier()
    sheet.find_component("R3").attributes[PART_NUMBER] = '=HYPERLINK("http://x")'  # type: ignore[union-attr]
    rows = parts_list(take_apart(Project.single(sheet)))
    table = list(csv.reader(io.StringIO(parts_csv(rows).decode("utf-8-sig"))))
    assert table[0][0] == "Quantity" and table[-1][6].startswith("'=")
    with zipfile.ZipFile(io.BytesIO(parts_xlsx(rows))) as archive:
        for name in archive.namelist():
            ElementTree.fromstring(archive.read(name))
        text = archive.read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in text and 't="inlineStr"' in text and "<v>2</v>" in text


@pytest.mark.standard_library
def test_all_formats_have_all_parts_and_nets() -> None:
    assembly = filled(Project.single(amplifier()))
    for item in BOARD_FORMATS:
        text = item.write(assembly)
        assert all(piece.reference in text for piece in assembly.pieces), item.name
        assert "V1" not in text and "GND" in text, item.name


def nets_of(text: str) -> Nets:
    root = _first(parse(text), "nets")
    return {frozenset((_word(_first(pin, "ref")), _word(_first(pin, "pin"))) for pin in _all(net, "node")) for net in _all(root, "net")}


@pytest.mark.skipif(not KICAD.is_file(), reason="KiCad is not installed")
@pytest.mark.parametrize("name", ["04_common_emitter", pytest.param("amplifier", marks=pytest.mark.standard_library)])
def test_the_netlist_is_the_one_that_kicad_makes(name: str, tmp_path: Path) -> None:
    """The drawing goes to KiCad, and KiCad makes the netlist by itself."""
    root = Path(__file__).resolve().parent.parent
    project = Project.single(amplifier()) if name == "amplifier" else import_file(root / "examples" / "ltspice" / f"{name}.asc").project
    assembly = filled(project)
    drawing, target = tmp_path / "a.kicad_sch", tmp_path / "a.net"
    export_file(project, drawing)
    subprocess.run([str(KICAD), "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(target), str(drawing)],
                   capture_output=True, timeout=60, check=True)  # fmt: skip
    mine = {piece.reference for piece in assembly.pieces}
    theirs = {frozenset(pin for pin in net if pin[0] in mine) for net in nets_of(target.read_text("utf-8"))} - {frozenset()}
    assert nets_of(kicad_netlist(assembly)) == theirs == {frozenset(pins) for pins in assembly_nets(assembly).values()}


@pytest.mark.standard_library
def test_legs_survive_kicad(tmp_path: Path) -> None:
    project = Project.single(amplifier())
    before = filled(project).nets()
    export_file(project, tmp_path / "a.kicad_sch")
    again = import_file(tmp_path / "a.kicad_sch").project
    assert take_apart(again).nets() == before
