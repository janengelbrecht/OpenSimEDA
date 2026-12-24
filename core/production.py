"""What it takes to build a circuit: the list of parts, and a netlist for a board.

The sheets of a project are taken apart into single parts, each with its legs and
the nets they are on. Parts that only exist in the simulator are left out.

These attributes of a component matter here:

========================  ======================================================
``Footprint``             the outline on the board, such as ``Package_DIP:DIP-8_W7.62mm``
``Pins``                  the leg for each pin of the symbol, in SPICE order: ``3 2 1``
``Chip``                  parts with the same name here are units of one package
``Manufacturer``          and ``Part Number``: for whoever buys the parts
``tolerance``             as used by the Monte Carlo analysis
``BOM``                   ``yes`` or ``no``: overrules what the program thinks
========================  ======================================================
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

from core.analysis.csv_export import PLAIN, CsvStyle
from core.models import (
    Component, Connectivity, Diagnostic, GROUND_NET, ModelError, Project, Schematic, Severity, SymbolKind, bus_members,
    parse_spice_value, sanitize_name,
)  # fmt: skip
from core.packages import can_be_turned, package_of
from core.sealed import BEHAVIOR as LOCKED

FOOTPRINT, PINS, CHIP, IN_BOM = "Footprint", "Pins", "Chip", "BOM"
MANUFACTURER, PART_NUMBER, TOLERANCE = "Manufacturer", "Part Number", "tolerance"
# What other programs call them.
_ALIASES: Mapping[str, tuple[str, ...]] = {
    MANUFACTURER: ("manufacturer", "mfr", "mfg", "manufacturer_name"),
    PART_NUMBER: ("part number", "mpn", "part_number", "partnumber", "manufacturer_part_number", "mfr. part", "pn"),
    TOLERANCE: ("tolerance", "tol"),
    FOOTPRINT: ("footprint", "package"),
    PINS: ("pins",), CHIP: ("chip",), IN_BOM: ("bom",),
}  # fmt: skip
_VIRTUAL = frozenset({
    "voltage", "current", "bvoltage", "bcurrent", "vcvs", "vccs", "cccs", "ccvs", "adc_bridge", "dac_bridge", "fra", "fra_impedance",
})  # fmt: skip
_VIRTUAL_LETTERS = frozenset("VIBEFGH")
_THERMAL_PINS = frozenset({"TJ", "TC", "T"})
_OFF_BOARD = frozenset({"heat_sink"})


def attribute(part: Component, name: str) -> str:
    """Return an attribute, also if another program has given it another name."""
    names = _ALIASES.get(name, (name.casefold(),))
    return next((text.strip() for key, text in part.attributes.items() if key.casefold() in names and text.strip()), "")


def key_of(part: Component, name: str) -> str:
    """Return under which name a part has an attribute, so that a change does not make a second one."""
    names = _ALIASES.get(name, (name.casefold(),))
    return next((key for key in part.attributes if key.casefold() in names), name)


def is_physical(part: Component) -> bool:
    """Tell whether a part has to be bought, rather than being an aid to the simulation."""
    if part.symbol.kind is not SymbolKind.DEVICE:
        return False
    if choice := attribute(part, IN_BOM).casefold():
        return choice not in ("no", "false", "0")
    if part.symbol.name in _VIRTUAL or part.symbol.behavior == "code":
        return False
    return part.symbol.prefix.upper() not in _VIRTUAL_LETTERS


def legs_of(part: Component) -> tuple[str, ...] | None:
    """Return the legs in the order of the pins, or None if they are not known for sure."""
    count = len(part.symbol.pins)
    legs = tuple(re.split(r"[\s,;]+", text)) if (text := attribute(part, PINS)) else ()
    if len(legs) == count:
        return legs
    if can_be_turned(part):
        return ("1", "2")
    return None


# --------------------------------------------------------------------------- #
# Taking the project apart
# --------------------------------------------------------------------------- #


@dataclass
class Piece:
    """One physical part, which may be several units on the drawing.

    Attributes:
        reference: Unique in the project; parts of a block are called ``X1_R1``.
        parts: The components on the drawing.
        nets: The net on each leg.
        is_certain: Whether the numbers of the legs are known, and not only assumed.
    """

    reference: str
    parts: list[Component]
    sheet: str
    nets: dict[str, str] = field(default_factory=dict)
    is_certain: bool = True

    @property
    def value(self) -> str:
        """What is written on it."""
        return " ".join(self.parts[0].value.split()) or self.parts[0].symbol.name

    def attribute(self, name: str) -> str:
        """Return an attribute of the first unit that has it."""
        return next((text for part in self.parts if (text := attribute(part, name))), "")


@dataclass
class Assembly:
    """All that a circuit is built of."""

    title: str
    pieces: list[Piece] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def nets(self) -> dict[str, list[tuple[str, str]]]:
        """Return the legs on each net, as reference and leg, in a fixed order."""
        found: dict[str, list[tuple[str, str]]] = {}
        for piece in self.pieces:
            for leg, net in piece.nets.items():
                found.setdefault(net, []).append((piece.reference, leg))
        return {name: sorted(found[name], key=lambda pin: (_natural(pin[0]), _natural(pin[1]))) for name in sorted(found, key=_natural)}


def _natural(text: str) -> list[tuple[int, int, str]]:
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.casefold()) for part in re.findall(r"\d+|\D+", text)]


class _Flattener:
    def __init__(self, project: Project) -> None:
        self._project = project
        self.result = Assembly(project.root)
        self._chips: dict[tuple[str, str], Piece] = {}
        self._reported: set[str] = set()

    def sheet(self, sheet: Schematic, prefix: str, path: tuple[str, ...], outside: Mapping[str, str]) -> None:
        """Take a sheet apart. ``outside`` has the names of its nets that belong to the sheet above."""
        connectivity = sheet.connectivity()

        def name(inner: str) -> str:
            if inner == GROUND_NET:
                return "GND"
            if inner.casefold() in outside:
                return outside[inner.casefold()]
            return inner if not prefix or inner[:3].casefold() == "$g_" else f"{prefix}{inner}"

        for part in sorted(sheet.components.values(), key=lambda part: _natural(part.reference)):
            if part.symbol.kind is SymbolKind.BLOCK and part.enabled:
                self._block(part, sheet, connectivity, prefix, path, name)
            elif (part.enabled or attribute(part, IN_BOM).casefold() == "yes") and is_physical(part):
                self._part(part, sheet, connectivity, prefix, name)

    def _report(self, message: str, part: Component, sheet: Schematic) -> None:
        if message not in self._reported:
            self._reported.add(message)
            self.result.diagnostics.append(Diagnostic(Severity.WARNING, message, part.id, sheet=sheet.name))

    def _block(
        self, part: Component, sheet: Schematic, connectivity: Connectivity, prefix: str, path: tuple[str, ...],
        name: Callable[[str], str],
    ) -> None:  # fmt: skip
        child = self._project.sheets.get(part.sheet)
        if child is None or child.name in path:
            raise ModelError(f"{part.reference}: sheet {part.sheet!r} is missing or contains itself")
        inside = child.connectivity()
        ports = {port.name.casefold(): port for port in child.ports()}
        outside: dict[str, str] = {}
        for pin in part.symbol.pins:
            port = ports.get(pin.name.casefold())
            if port is None:
                continue
            net = connectivity.net_of_pin(part.id, pin.number)
            if bus_members(port.name):
                outer, inner = connectivity.bus_nets(net), inside.bus_nets(inside.net_of_label(port.id))
                outside |= {own.casefold(): name(other) for own, other in zip(inner, outer, strict=False)}
            else:
                outside[inside.net_of_label(port.id).name.casefold()] = name(net.name)
        self.sheet(child, f"{prefix}{sanitize_name(part.reference)}_", (*path, child.name), outside)

    def _part(self, part: Component, sheet: Schematic, connectivity: Connectivity, prefix: str, name: Callable[[str], str]) -> None:
        if part.symbol.behavior == LOCKED:
            self._report(f"{part.reference} is a locked block; the parts inside it are not included", part, sheet)
            return
        legs = legs_of(part)
        chip = attribute(part, CHIP)
        piece = self._chips.get((prefix, chip.casefold())) if chip else None
        if piece is None:
            piece = Piece(prefix + (chip or part.reference), [], sheet.name)
            self.result.pieces.append(piece)
            if chip:
                self._chips[prefix, chip.casefold()] = piece
        elif piece.value.casefold() != (" ".join(part.value.split()) or part.symbol.name).casefold():
            raise ModelError(f"chip {chip}: {part.reference} is a {part.value or part.symbol.name}, and the other units are {piece.value}")
        piece.parts.append(part)
        piece.is_certain = piece.is_certain and legs is not None
        for index, pin in enumerate(part.symbol.ordered_pins):
            if pin.name.upper() in _THERMAL_PINS and part.symbol.category == "Thermal":
                continue
            leg = legs[index] if legs is not None else str(pin.number)
            net = name(connectivity.net_of_pin(part.id, pin.number).name)
            if piece.nets.setdefault(leg, net) != net:
                raise ModelError(f"{piece.reference}: leg {leg} is on both {piece.nets[leg]} and {net}")


def take_apart(project: Project) -> Assembly:
    """Return the parts of a project and how they are connected.

    Raises:
        ModelError: if units of one package do not go together, or a sheet is missing.
    """
    flattener = _Flattener(project)
    flattener.sheet(project.root_sheet, "", (project.root,), {})
    result = flattener.result
    names: set[str] = set()
    for piece in result.pieces:
        if piece.reference.casefold() in names:
            raise ModelError(f"the reference {piece.reference} is used more than once")
        names.add(piece.reference.casefold())
    result.pieces.sort(key=lambda piece: _natural(piece.reference))
    return result


def suggest(project: Project) -> dict[tuple[str, str], dict[str, str]]:
    """Propose footprints, legs and packages where the user has not chosen any.

    Units are put together in the order of their references, and only if they
    share the supply. Units on different sheets are not put together.

    Returns:
        New attributes by sheet and id of the component.
    """
    found: dict[tuple[str, str], dict[str, str]] = {}
    taken = {part.reference.casefold() for sheet in project.sheets.values() for part in sheet.components.values()}
    taken |= {attribute(part, CHIP).casefold() for sheet in project.sheets.values() for part in sheet.components.values()}
    for sheet in project.sheets.values():
        connectivity = sheet.connectivity()
        open_chips: dict[tuple[str, ...], tuple[str, int]] = {}
        for part in sorted(sheet.components.values(), key=lambda part: _natural(part.reference)):
            if not is_physical(part) or part.symbol.name in _OFF_BOARD or (package := package_of(part)) is None:
                continue
            new: dict[str, str] = {}
            present = attribute(part, FOOTPRINT)
            if not present:
                new[FOOTPRINT] = package.footprint
            if (not present or present == package.footprint) and not attribute(part, PINS) and not attribute(part, CHIP):
                unit = 0
                if len(package.units) > 1:
                    shared = set(package.units[0]).intersection(*package.units[1:])
                    supply = [connectivity.net_of_pin(part.id, pin.number).name
                              for pin, leg in zip(part.symbol.ordered_pins, package.units[0], strict=True) if leg in shared]  # fmt: skip
                    key = (part.value.split()[0].casefold(), *supply)
                    chip, unit = open_chips.get(key, ("", 0))
                    if not chip:
                        number = 1
                        while f"ic{number}" in taken:
                            number += 1
                        chip = f"IC{number}"
                        taken.add(chip.casefold())
                    open_chips[key] = (chip, unit + 1)
                    if unit + 1 == len(package.units):
                        del open_chips[key]
                    new[CHIP] = chip
                new[PINS] = " ".join(package.units[unit])
            if new:
                found[sheet.name, part.id] = new
    return found


# --------------------------------------------------------------------------- #
# The list of parts
# --------------------------------------------------------------------------- #

COLUMNS = ("Quantity", "References", "Value", "Description", "Footprint", "Manufacturer", "Part number", "Tolerance")


@dataclass
class Row:
    """Equal parts."""

    references: list[str]
    value: str
    description: str
    footprint: str
    manufacturer: str
    part_number: str
    tolerance: str

    def cells(self) -> tuple[int | str, ...]:
        """Return the contents of the columns."""
        return (len(self.references), ", ".join(self.references), self.value, self.description, self.footprint, self.manufacturer,
                self.part_number, self.tolerance)  # fmt: skip


def parts_list(assembly: Assembly) -> list[Row]:
    """Put equal parts together. 1k and 1000 are equal; parts with other tolerances are not."""
    rows: dict[tuple[object, ...], Row] = {}
    for piece in assembly.pieces:
        part = piece.parts[0]
        value: object = piece.value.casefold()
        if part.symbol.prefix.upper() in ("R", "C", "L"):
            try:
                value = f"{parse_spice_value(piece.value):.9g}"
            except ValueError:
                pass  # an expression, or a model
        details = [piece.attribute(name) for name in (FOOTPRINT, MANUFACTURER, PART_NUMBER, TOLERANCE)]
        description = part.symbol.description or part.symbol.name
        key = (part.symbol.prefix, description, value, *(text.casefold() for text in details))
        if key in rows:
            rows[key].references.append(piece.reference)
        else:
            footprint, manufacturer, number, tolerance = details
            rows[key] = Row([piece.reference], piece.value, description, footprint, manufacturer, number, tolerance)
    return list(rows.values())


def _harmless(text: str) -> str:
    """Keep a spreadsheet from taking a text from a foreign file for a formula."""
    is_formula = text[:1] in ("=", "@", "\t", "\r") or (text[:1] in ("+", "-") and re.fullmatch(r"[+-][\w.,%\u00b5\u03a9 ]*", text) is None)
    return f"'{text}" if is_formula else text


def parts_csv(rows: Sequence[Row], style: CsvStyle = PLAIN) -> bytes:
    """Return the list as a CSV file."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=style.separator)
    writer.writerow(COLUMNS)
    writer.writerows([_harmless(cell) if isinstance(cell, str) else cell for cell in row.cells()] for row in rows)
    return buffer.getvalue().encode("utf-8-sig" if style.has_mark else "utf-8")


_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_OPEN = "http://schemas.openxmlformats.org"
_WORKBOOK = {
    "[Content_Types].xml": f'<Types xmlns="{_OPEN}/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
    "_rels/.rels": f'<Relationships xmlns="{_OPEN}/package/2006/relationships"><Relationship Id="rId1" '
    f'Type="{_OPEN}/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
    "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{_OPEN}/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_OPEN}/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
    f'<Relationship Id="rId2" Type="{_OPEN}/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
    "xl/workbook.xml": f'<workbook xmlns="{_OPEN}/spreadsheetml/2006/main" xmlns:r="{_OPEN}/officeDocument/2006/relationships">'
    '<sheets><sheet name="Parts" sheetId="1" r:id="rId1"/></sheets></workbook>',
    "xl/styles.xml": f'<styleSheet xmlns="{_OPEN}/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs></styleSheet>',
}
_WIDTHS = (9, 28, 18, 30, 44, 20, 22, 11)
_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def parts_xlsx(rows: Sequence[Row]) -> bytes:
    """Return the list as a workbook for Excel and others."""

    def line(number: int, cells: Sequence[int | str], style: int) -> str:
        found = []
        for column, cell in enumerate(cells):
            at = f"{chr(65 + column)}{number}"
            if isinstance(cell, int):
                found.append(f'<c r="{at}" s="{style}"><v>{cell}</v></c>')
            else:
                text = escape(_FORBIDDEN.sub("", cell))
                found.append(f'<c r="{at}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
        return f'<row r="{number}">{"".join(found)}</row>'

    columns = "".join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>' for i, width in enumerate(_WIDTHS, start=1))
    body = line(1, COLUMNS, 1) + "".join(line(number, row.cells(), 0) for number, row in enumerate(rows, start=2))
    sheet = (
        f'<worksheet xmlns="{_OPEN}/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
        f"<cols>{columns}</cols><sheetData>{body}</sheetData></worksheet>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in {**_WORKBOOK, "xl/worksheets/sheet1.xml": sheet}.items():
            archive.writestr(name, _XML + text)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Netlists for boards
# --------------------------------------------------------------------------- #


def _on_board(assembly: Assembly) -> list[Piece]:
    return [piece for piece in assembly.pieces if piece.parts[0].symbol.name not in _OFF_BOARD]


def check_board(assembly: Assembly) -> list[Diagnostic]:
    """Return what must be put right before a board can be made."""
    found = list(assembly.diagnostics)
    for piece in _on_board(assembly):
        part = piece.parts[0]
        if not piece.attribute(FOOTPRINT):
            found.append(Diagnostic(Severity.WARNING, f"{piece.reference} has no footprint", part.id, sheet=piece.sheet))
        if not piece.is_certain:
            order = " ".join(pin.name for pin in part.symbol.ordered_pins)
            message = f"{piece.reference}: the numbers of the legs are not known. Look them up, and enter them in the order {order}"
            found.append(Diagnostic(Severity.WARNING, message, part.id, sheet=piece.sheet))
    return found


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def _word(text: str) -> str:
    """Return a text without the spaces and brackets that end a word in the older formats."""
    return re.sub(r"[\s()\[\]{}]+", "_", text).strip("_") or "_"


def kicad_netlist(assembly: Assembly) -> str:
    """Return a netlist for KiCad's board editor: File > Import > Netlist."""
    lines = ['(export (version "E")', f'  (design (source {_quote(assembly.title)}) (tool "OpenSimEDA"))', "  (components"]
    for piece in _on_board(assembly):
        lines.append(f"    (comp (ref {_quote(piece.reference)}) (value {_quote(piece.value)})")
        if footprint := piece.attribute(FOOTPRINT):
            lines.append(f"      (footprint {_quote(footprint)})")
        symbol = piece.parts[0].symbol
        fields = [(name, text) for name in (MANUFACTURER, PART_NUMBER, TOLERANCE) if (text := piece.attribute(name))]
        if fields:
            lines.append("      (fields " + " ".join(f"(field (name {_quote(name.capitalize())}) {_quote(text)})" for name, text in fields) + ")")
        lines.append(f'      (libsource (lib "OpenSimEDA") (part {_quote(symbol.name)}) (description {_quote(symbol.description)})))')
    lines += ["  )", "  (nets"]
    for code, (name, pins) in enumerate(assembly_nets(assembly).items(), start=1):
        lines.append(f'    (net (code "{code}") (name {_quote(name)})')
        lines += [f"      (node (ref {_quote(reference)}) (pin {_quote(leg)}))" for reference, leg in pins]
        lines[-1] += ")"
    return "\n".join([*lines, "  )", ")"]) + "\n"


def assembly_nets(assembly: Assembly) -> dict[str, list[tuple[str, str]]]:
    """Return the nets of the parts that are on the board."""
    here = {piece.reference for piece in _on_board(assembly)}
    nets = {name: [pin for pin in pins if pin[0] in here] for name, pins in assembly.nets().items()}
    return {name: pins for name, pins in nets.items() if pins}


def protel_netlist(assembly: Assembly) -> str:
    """Return a Protel netlist, which Altium Designer and many others read."""
    lines: list[str] = []
    for piece in _on_board(assembly):
        lines += ["[", piece.reference, piece.attribute(FOOTPRINT).rpartition(":")[2], piece.value, "", "", "", "]"]
    for name, pins in assembly_nets(assembly).items():
        lines += ["(", _word(name), *(f"{reference}-{leg}" for reference, leg in pins), ")"]
    return "\r\n".join(lines) + "\r\n"


def orcad_netlist(assembly: Assembly) -> str:
    """Return a netlist in the format of OrCAD PCB II."""
    lines = ["( { Netlist from OpenSimEDA }"]
    for number, piece in enumerate(_on_board(assembly), start=1):
        footprint = piece.attribute(FOOTPRINT).rpartition(":")[2] or "$noname"
        lines.append(f" ( {number:08X} {_word(footprint)}  {piece.reference} {_word(piece.value)}")
        lines += [f"  ( {leg:>4} {_word(net)} )" for leg, net in sorted(piece.nets.items(), key=lambda item: _natural(item[0]))]
        lines.append(" )")
    return "\r\n".join([*lines, ")", "*"]) + "\r\n"


def pads_netlist(assembly: Assembly) -> str:
    """Return a PADS-PCB netlist."""
    lines = ["*PADS-PCB*", "*PART*"]
    for piece in _on_board(assembly):
        lines.append(f"{piece.reference:<16} {_word(piece.attribute(FOOTPRINT).rpartition(':')[2] or piece.value)}")
    lines += ["", "*NET*"]
    for name, pins in assembly_nets(assembly).items():
        lines.append(f"*SIGNAL* {_word(name)}")
        words = [f"{reference}.{leg}" for reference, leg in pins]
        lines += [" ".join(words[at : at + 8]) for at in range(0, len(words), 8)]
    return "\r\n".join([*lines, "*END*"]) + "\r\n"


def eagle_script(assembly: Assembly) -> str:
    """Return a script that connects parts already placed on a board in Eagle."""

    def quoted(text: str) -> str:
        return "'" + re.sub(r"['\s;]+", "_", text) + "'"

    lines = ["# Run this on a board that has these parts; the numbers of the legs must be the names of the pads."]
    lines += [f"#   {piece.reference}: {piece.value}, {piece.attribute(FOOTPRINT) or 'no footprint'}".replace("\n", " ") for piece in _on_board(assembly)]
    for name, pins in assembly_nets(assembly).items():
        if len(pins) > 1:
            lines.append(f"SIGNAL {quoted(name)} " + " ".join(f"{quoted(reference)} {quoted(leg)}" for reference, leg in pins) + ";")
    return "\r\n".join(lines) + "\r\n"


@dataclass(frozen=True)
class BoardFormat:
    """A format for boards: its name, the suffix of its files, and what writes it."""

    name: str
    suffix: str
    write: Callable[[Assembly], str]


BOARD_FORMATS = (
    BoardFormat("KiCad netlist", ".net", kicad_netlist),
    BoardFormat("Protel netlist for Altium", ".net", protel_netlist),
    BoardFormat("OrCAD PCB II netlist", ".net", orcad_netlist),
    BoardFormat("PADS netlist", ".asc", pads_netlist),
    BoardFormat("Eagle script", ".scr", eagle_script),
)


def physical_parts(project: Project) -> Iterator[tuple[str, Component]]:
    """Yield the parts that have to be bought, or could be, with the name of their sheet."""
    for name, sheet in project.sheets.items():
        for part in sorted(sheet.components.values(), key=lambda part: _natural(part.reference)):
            if part.symbol.kind is SymbolKind.DEVICE:
                yield name, part
