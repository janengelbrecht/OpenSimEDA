"""Tests of the LTspice and QSPICE formats. Neither program needs to be installed."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from core.models import (
    ModelError,
    NetlistGenerator,
    Orientation,
    Point,
    PortDirection,
    Project,
    Rotation,
    Schematic,
    SymbolKind,
    TextKind,
)
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol
from io_parsers import ltspice, qspice
from io_parsers.common import ExportResult, ImportResult, ParseError
from io_parsers.formats import FORMATS, FileFormat, export_file, format_of, import_file
from tests.conftest import RunNgspice

LTSPICE = """Version 4.1
SHEET 1 880 680
WIRE 0 80 96 80
FLAG 0 160 0
FLAG 96 224 0
FLAG 96 160 out
IOPIN 96 160 Out
SYMBOL voltage 0 64 R0
WINDOW 123 24 124 Left 2
SYMATTR InstName V1
SYMATTR Value 10
SYMATTR Value2 AC 1
SYMATTR SpiceLine Rser=1k
SYMBOL res 80 64 R0
SYMATTR InstName R1
SYMATTR Value 1k
SYMBOL cap 80 160 R0
SYMATTR InstName C1
SYMATTR Value 1\u00b5
SYMATTR SpiceLine Rpar=2k
TEXT -32 264 Left 2 !.op\\n.param x=1
TEXT -32 320 Left 2 ;Just a note
LINE Normal 0 0 100 100 2
"""

QSPICE = """\u00abschematic
  \u00abcomponent (0,0) 0 0
    \u00absymbol V
      \u00abtype: V\u00bb
      \u00abdescription: Independent Voltage Source\u00bb
      \u00abshorted pins: false\u00bb
      \u00abline (0,-130) (0,-200) 0 0 0x1000000 -1 -1\u00bb
      \u00abellipse (-130,130) (130,-130) 0 0 0 0x1000000 0x1000000 -1 -1\u00bb
      \u00abtext (100,150) 1 7 0 0x1000000 -1 -1 "V1"\u00bb
      \u00abtext (100,-150) 1 7 0 0x1000000 -1 -1 "10"\u00bb
      \u00abpin (0,200) (0,0) 1 0 0 0x0 -1 "+"\u00bb
      \u00abpin (0,-200) (0,0) 1 0 0 0x0 -1 "-"\u00bb
    \u00bb
  \u00bb
  \u00abcomponent (1000,0) 0 0
    \u00absymbol R
      \u00abtype: R\u00bb
      \u00abdescription: Resistor\u00bb
      \u00abshorted pins: false\u00bb
      \u00abtext (100,150) 1 7 0 0x1000000 -1 -1 "R1"\u00bb
      \u00abtext (100,-150) 1 7 0 0x1000000 -1 -1 "4K7"\u00bb
      \u00abpin (0,200) (0,0) 1 0 0 0x0 -1 "1"\u00bb
      \u00abpin (0,-200) (0,0) 1 0 0 0x0 -1 "2"\u00bb
    \u00bb
  \u00bb
  \u00abnet (0,-200) 1 13 0 "GND"\u00bb
  \u00abnet (1000,-200) 1 13 0 "GND"\u00bb
  \u00abnet (1000,200) 1 7 0 "OUT"\u00bb
  \u00abwire (0,200) (1000,200) "OUT"\u00bb
  \u00abtext (0,-600) 1 7 0 0x1000000 -1 -1 "\u00ef\u00bb\u00bf.op"\u00bb
  \u00abtext (0,-900) 1 7 1 0x1000000 -1 -1 "\u00ef\u00bb\u00bfJust a note"\u00bb
\u00bb
"""

Reader = Callable[[Path, Sequence[Path] | None], ImportResult]
Exporter = Callable[[Project, str], ExportResult]
BOTH = pytest.mark.parametrize(
    ("read", "export", "suffix"),
    [(ltspice.read_project, ltspice.export_project, ".asc"), (qspice.read_project, qspice.export_project, ".qsch")],
    ids=["ltspice", "qspice"],
)


def write(folder: Path, name: str) -> Path:
    path = folder / name
    if name.endswith(".qsch"):
        path.write_bytes(b"\xff\xd8\xff\xdb" + QSPICE.encode("latin-1"))
    else:
        path.write_text(LTSPICE, "cp1252")
    return path


def elements(project: Project) -> list[str]:
    body = NetlistGenerator(project).generate().body
    return sorted(line for line in body if line[0] not in "*.+")


def test_ltspice_schematic(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    result = ltspice.read_project(write(tmp_path, "rc.asc"), [])
    sheet = result.project.root_sheet
    assert not result.diagnostics
    assert {part.reference for part in sheet.components.values() if part.symbol.kind is SymbolKind.DEVICE} == {"V1", "R1", "C1"}
    assert [label.port for label in sheet.labels.values() if label.name == "out"] == [PortDirection.OUTPUT]
    assert {text.kind for text in sheet.texts.values()} == {TextKind.DIRECTIVE, TextKind.COMMENT}
    # 10 V behind 1 k + 1 k, and 2 k in parallel with the capacitor
    assert run_ngspice(NetlistGenerator(result.project).generate(), "v(out)")["v(out)"] == pytest.approx(5)


def test_qspice_schematic(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    result = qspice.read_project(write(tmp_path, "divider.qsch"), [])
    assert not result.diagnostics
    current = run_ngspice(NetlistGenerator(result.project).generate(), "-i(v1)")["-i(v1)"]
    assert current == pytest.approx(10 / 4700)


@BOTH
def test_files_survive_a_round_trip(tmp_path: Path, read: Reader, export: Exporter, suffix: str) -> None:
    original = write(tmp_path, f"a{suffix}")
    first = read(original, []).project
    files = export(first, "a").files
    assert set(files) == {f"a{suffix}"}
    if suffix == ".asc":
        text = files["a.asc"].decode("cp1252")
        assert sorted(text.splitlines()) == sorted(LTSPICE.splitlines())
    else:
        assert files["a.qsch"].replace(b"\r\n", b"\n") == original.read_bytes().replace(b"\r\n", b"\n")
    (tmp_path / "b").mkdir()
    export(first, "a").write(tmp_path / "b")
    assert elements(read(tmp_path / "b" / f"a{suffix}", []).project) == elements(first)


@BOTH
def test_edits_are_written(tmp_path: Path, read: Reader, export: Exporter, suffix: str) -> None:
    project = read(write(tmp_path, f"a{suffix}"), []).project
    sheet = project.root_sheet
    part = next(part for part in sheet.components.values() if part.reference == "R1")
    part.value = "330"
    part.params["tc1"] = "0.01"
    sheet.rename_component(part.id, "R9")
    export(project, "a").write(tmp_path)
    again = read(tmp_path / f"a{suffix}", []).project
    line = next(line for line in elements(again) if line.startswith("R9"))
    assert "330" in line.split() and "tc1=0.01" in line.split()


@BOTH
def test_built_in_parts_in_all_orientations(tmp_path: Path, read: Reader, export: Exporter, suffix: str) -> None:
    sheet = Schematic("Main")
    symbols = [item for item in BUILTIN_SYMBOLS.values() if item.kind is SymbolKind.DEVICE]
    for row, symbol in enumerate(symbols):
        for column, orientation in enumerate(Orientation(turn, flip) for flip in (False, True) for turn in Rotation):
            part = sheet.place(symbol, Point(400 * column, 300 * row), orientation=orientation)
            for pin, position in part.pin_positions():
                sheet.add_label(f"n_{part.reference}_{pin.number}", position)
    export(Project.single(sheet), "own").write(tmp_path)
    again = read(tmp_path / f"own{suffix}", []).project.root_sheet
    assert len(again.components) == len(sheet.components)
    nets = again.connectivity()
    for part in again.components.values():
        names = [net.name.lower() if (net := nets.net_at(position)) else "" for _, position in part.pin_positions()]
        assert all(name.startswith(f"n_{part.reference.lower()}_") for name in names), part.reference


@pytest.mark.parametrize("kind", [item for item in FORMATS if item.export is not None], ids=lambda item: item.name)
def test_another_case_of_the_suffix_renames_the_drawing_only(tmp_path: Path, kind: FileFormat) -> None:
    sheet = Schematic("Main")
    sheet.place(BUILTIN_SYMBOLS["function_generator"], Point(0, 0))
    sheet.place(BUILTIN_SYMBOLS["resistor"], Point(200, 0))
    project = Project.single(sheet)
    usual, other = tmp_path / "usual", tmp_path / "other"
    usual.mkdir()
    other.mkdir()
    export_file(project, usual / f"a{kind.suffixes[0]}", kind)
    export_file(project, other / f"a{kind.suffixes[0].upper()}", kind)
    contents = [{path.name.lower(): path.read_bytes() for path in folder.iterdir()} for folder in (usual, other)]
    assert contents[0] == contents[1]


@BOTH
def test_hierarchy(tmp_path: Path, read: Reader, export: Exporter, suffix: str, run_ngspice: RunNgspice) -> None:
    child = Schematic("Half")
    for index, (name, port) in enumerate((("a", PortDirection.INPUT), ("b", PortDirection.OUTPUT))):
        child.add_label(name, Point(100 * index, 0), port)
    top = child.place(BUILTIN_SYMBOLS["resistor"], Point(50, 0), value="1k", orientation=Orientation(Rotation.R90))
    pins = [position for _, position in top.pin_positions()]
    for pin, port_at in zip(sorted(pins), (Point(0, 0), Point(100, 0))):
        if pin != port_at:
            child.add_wire(pin, port_at)
    root = Schematic("Main")
    box = root.place(make_box_symbol("Half", ["a", "b"], kind=SymbolKind.BLOCK), Point(300, 0), reference="X1")
    box.sheet = "Half"
    source = root.place(BUILTIN_SYMBOLS["voltage"], Point(0, 0), value="2")
    load = root.place(BUILTIN_SYMBOLS["resistor"], Point(600, 0), value="1k")
    names = {box.id: ["in", "out"], source.id: ["in", "0"], load.id: ["out", "0"]}
    for part in (box, source, load):
        for name, (_, position) in zip(names[part.id], part.pin_positions()):
            root.add_label(name, position)
    project = Project({"Main": root, "Half": child}, "Main")
    export(project, "Main").write(tmp_path)
    again = read(tmp_path / f"Main{suffix}", []).project
    assert len(again.sheets) == 2
    assert run_ngspice(NetlistGenerator(again).generate(), "v(out)")["v(out)"] == pytest.approx(1)


def test_symbol_files(tmp_path: Path) -> None:
    symbol = BUILTIN_SYMBOLS["npn"]
    ltspice.write_symbol(symbol, tmp_path / "mine.asy")
    qspice.write_symbol(symbol, tmp_path / "mine.qsym")
    for again in (ltspice.read_symbol(tmp_path / "mine.asy"), qspice.read_symbol(tmp_path / "mine.qsym")):
        assert [pin.name for pin in again.ordered_pins] == [pin.name for pin in symbol.ordered_pins]
        assert again.prefix == "Q" and again.graphics


def test_unknown_symbols_and_broken_files(tmp_path: Path) -> None:
    path = tmp_path / "odd.asc"
    path.write_text("Version 4\nSHEET 1 100 100\nSYMBOL Nowhere\\\\odd 0 0 R0\nSYMATTR InstName U1\n", "cp1252")
    result = ltspice.read_project(path, [])
    assert any("odd" in item.message for item in result.diagnostics)
    path.write_text("not a schematic", "cp1252")
    with pytest.raises(ParseError):
        ltspice.read_project(path, [])
    broken = tmp_path / "odd.qsch"
    broken.write_bytes(b"\xff\xd8\xff\xdb\xabschematic\r\n  \xabcomponent (0,0)")
    with pytest.raises(ParseError):
        qspice.read_project(broken, [])


@pytest.mark.parametrize("item", FORMATS, ids=lambda item: item.name)
def test_formats_by_name(tmp_path: Path, item: object) -> None:
    found = next(entry for entry in FORMATS if entry is item)
    project = ltspice.read_project(write(tmp_path, "rc.asc"), []).project
    for suffix in found.suffixes:
        target = tmp_path / "out" / f"My File{suffix.upper()}"
        if found.export is None:
            with pytest.raises(ParseError, match="not written"):
                export_file(project, target)
            continue
        files, _ = export_file(project, target, found)
        assert files[0].name == target.name and suffix in format_of(target).suffixes
        assert {"R1", "C1"} <= {part.reference for part in import_file(target).project.root_sheet.components.values()}


def test_unknown_format() -> None:
    with pytest.raises(ModelError, match="unknown type"):
        format_of(Path("a.docx"))