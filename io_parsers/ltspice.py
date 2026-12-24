"""LTspice schematics and symbols: ``.asc`` and ``.asy``.

:class:`AscFile` and :class:`AsyFile` are the files themselves; reading and
writing them loses nothing. :func:`read_project` and :func:`export_project`
translate to and from the data model.

A placed part keeps what LTspice said about it in the attribute ``_ltspice``, so
that it is written back unchanged unless it was edited.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

from core.models import (
    Component,
    Graphic,
    GraphicKind,
    NetLabel,
    Orientation,
    Pin,
    PinType,
    Point,
    PortDirection,
    Project,
    Rect,
    Rotation,
    Schematic,
    SymbolDef,
    SymbolKind,
    TextItem,
    TextKind,
)
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import (
    FET_TEMPLATE,
    ExportResult,
    ImportResult,
    ParseError,
    PartList,
    SheetNames,
    add_missing_ports,
    bundle_includes,
    exact_scale,
    expand_to_subcircuit,
    file_index,
    foreign_card,
    is_simulated,
    load_origin,
    ltspice_libraries,
    mirrored_last,
    read_text,
    safe_file_name,
    save_origin,
    scaled,
    split_parameters,
    split_tokens,
    turns_before_mirror,
    used_model_cards,
    wire_pieces,
)
from io_parsers.spice import find_definition, load_library

ORIGIN = "_ltspice"
"""The attribute that holds what the file said about an item."""

_SCALES = (Fraction(5, 8), Fraction(5, 4), Fraction(5, 2), Fraction(5))
_VALUE_FIELDS = ("SpiceModel", "Value", "Value2")
_LINE_FIELDS = ("SpiceLine", "SpiceLine2")
_LIBRARY_FILE = re.compile(r".*\.(lib|sub|mod|model|inc|cir|txt|spi|bjt|dio|mos|jft)", re.IGNORECASE)
_PORTS = {"in": PortDirection.INPUT, "out": PortDirection.OUTPUT, "bidir": PortDirection.BIDIRECTIONAL}
_PORT_NAMES = {PortDirection.INPUT: "In", PortDirection.OUTPUT: "Out", PortDirection.BIDIRECTIONAL: "BiDir"}


# --------------------------------------------------------------------------- #
# The files
# --------------------------------------------------------------------------- #


@dataclass
class Flag:
    """A net label. ``port`` is the type of an ``IOPIN``, or empty."""

    x: int
    y: int
    name: str
    port: str = ""


@dataclass
class SymbolUse:
    """A placed symbol. ``windows`` are the ``WINDOW`` lines without that word."""

    name: str
    x: int
    y: int
    orientation: str = "R0"
    windows: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class TextLine:
    """A text. The content starts with ``!`` for directives and ``;`` for comments."""

    x: int
    y: int
    align: str
    size: str
    content: str


@dataclass
class AscFile:
    """A schematic. ``drawings`` are lines, circles and so on, as text."""

    version: str = "4.1"
    sheet: str = "1 880 680"
    wires: list[tuple[int, int, int, int]] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    symbols: list[SymbolUse] = field(default_factory=list)
    texts: list[TextLine] = field(default_factory=list)
    drawings: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> AscFile:
        """Read the text of an ``.asc`` file.

        Raises:
            ParseError: if it is not one, or is damaged.
        """
        lines = text.split("\n")
        if not lines[0].lower().startswith("version "):
            raise ParseError("this is not an LTspice schematic")
        result = cls(version=lines[0][8:])
        for number, line in enumerate(lines[1:], start=2):
            if line.strip():
                try:
                    result._add(line)
                except (ValueError, IndexError) as exc:
                    raise ParseError(f"cannot read {line[:60]!r}", number) from exc
        return result

    def _add(self, line: str) -> None:
        card, _, rest = line.partition(" ")
        if card == "WIRE":
            x1, y1, x2, y2 = map(int, rest.split())
            self.wires.append((x1, y1, x2, y2))
        elif card == "FLAG":
            x, y, name = rest.split(" ", 2)
            self.flags.append(Flag(int(x), int(y), name))
        elif card == "IOPIN":
            x, y, port = rest.split(" ", 2)
            for flag in reversed(self.flags):
                if (flag.x, flag.y) == (int(x), int(y)):
                    flag.port = port
                    break
            else:
                raise ValueError("a port without a label")
        elif card == "SYMBOL":
            match = re.fullmatch(r"(.+) (-?\d+) (-?\d+) ([RM]\d+)\s*", rest)
            if match is None:
                raise ValueError(line)
            self.symbols.append(SymbolUse(match.group(1), int(match.group(2)), int(match.group(3)), match.group(4)))
        elif card == "WINDOW":
            self.symbols[-1].windows.append(rest)
        elif card == "SYMATTR":
            name, _, value = rest.partition(" ")
            self.symbols[-1].attributes[name] = value
        elif card == "TEXT":
            x, y, align, size, content = rest.split(" ", 4)
            self.texts.append(TextLine(int(x), int(y), align, size, content))
        elif card == "SHEET":
            self.sheet = rest
        else:
            self.drawings.append(line)

    def text(self) -> str:
        """Return the file as text, in the order that LTspice uses."""
        lines = [f"Version {self.version}", f"SHEET {self.sheet}"]
        lines += [f"WIRE {x1} {y1} {x2} {y2}" for x1, y1, x2, y2 in self.wires]
        for flag in self.flags:
            lines.append(f"FLAG {flag.x} {flag.y} {flag.name}")
            if flag.port:
                lines.append(f"IOPIN {flag.x} {flag.y} {flag.port}")
        for symbol in self.symbols:
            lines.append(f"SYMBOL {symbol.name} {symbol.x} {symbol.y} {symbol.orientation}")
            lines += [f"WINDOW {window}" for window in symbol.windows]
            lines += [f"SYMATTR {name} {value}" for name, value in symbol.attributes.items()]
        lines += [f"TEXT {t.x} {t.y} {t.align} {t.size} {t.content}" for t in self.texts]
        return "\n".join([*lines, *self.drawings]) + "\n"


@dataclass
class AsyPin:
    """A pin of a symbol; ``label`` is where its name is drawn, such as ``LEFT 8``."""

    x: int
    y: int
    label: str = "NONE 0"
    attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class AsyFile:
    """A symbol. ``drawings`` and ``windows`` are kept as text."""

    version: str = "4"
    kind: str = "CELL"
    drawings: list[str] = field(default_factory=list)
    windows: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)
    pins: list[AsyPin] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> AsyFile:
        """Read the text of an ``.asy`` file, or raise :class:`ParseError`."""
        lines = text.split("\n")
        if not lines[0].lower().startswith("version "):
            raise ParseError("this is not an LTspice symbol")
        result = cls(version=lines[0][8:])
        for number, line in enumerate(lines[1:], start=2):
            card, _, rest = line.partition(" ")
            try:
                if card == "SymbolType":
                    result.kind = rest.strip()
                elif card == "WINDOW":
                    result.windows.append(rest)
                elif card == "SYMATTR":
                    name, _, value = rest.partition(" ")
                    result.attributes[name] = value
                elif card == "PIN":
                    x, y, label = rest.split(" ", 2)
                    result.pins.append(AsyPin(int(x), int(y), label))
                elif card == "PINATTR":
                    name, _, value = rest.partition(" ")
                    result.pins[-1].attributes[name] = value
                elif line.strip():
                    result.drawings.append(line)
            except (ValueError, IndexError) as exc:
                raise ParseError(f"cannot read {line[:60]!r}", number) from exc
        return result

    def text(self) -> str:
        """Return the file as text, in the order that LTspice uses."""
        lines = [f"Version {self.version}", f"SymbolType {self.kind}", *self.drawings]
        lines += [f"WINDOW {window}" for window in self.windows]
        lines += [f"SYMATTR {name} {value}" for name, value in self.attributes.items()]
        for pin in self.pins:
            lines.append(f"PIN {pin.x} {pin.y} {pin.label}")
            lines += [f"PINATTR {name} {value}" for name, value in pin.attributes.items()]
        return "\n".join(lines) + "\n"

    def ordered_pins(self) -> list[tuple[int, AsyPin]]:
        """Return the pins with their places in the netlist."""
        numbers: list[int] = []
        for index, pin in enumerate(self.pins, start=1):
            order = pin.attributes.get("SpiceOrder", "").strip()
            numbers.append(int(order) if order.isdigit() else index)
        if len(set(numbers)) != len(numbers):
            ranked = sorted(range(len(numbers)), key=lambda i: numbers[i])
            for rank, index in enumerate(ranked, start=1):
                numbers[index] = rank
        return sorted(zip(numbers, self.pins), key=lambda item: item[0])


def encode(text: str) -> bytes:
    """Encode text as LTspice wants it: Windows-1252 with CR LF."""
    text = text.replace("\u03bc", "\u00b5").replace("\u2126", "Ohm").replace("\u03a9", "Ohm")
    return text.replace("\n", "\r\n").encode("cp1252", "replace")


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #

# name: prefix, our symbol that looks like it, pins in netlist order. Used where
# LTspice is not installed.
_STANDARD: dict[str, tuple[str, str, tuple[tuple[str, int, int], ...]]] = {
    "res": ("R", "resistor", (("A", 16, 16), ("B", 16, 96))),
    "res2": ("R", "resistor", (("A", 16, 0), ("B", 16, 64))),
    "ind": ("L", "inductor", (("A", 16, 16), ("B", 16, 96))),
    "ind2": ("L", "inductor", (("A", 16, 16), ("B", 16, 96))),
    "cap": ("C", "capacitor", (("A", 16, 0), ("B", 16, 64))),
    "polcap": ("C", "capacitor", (("A", 16, 0), ("B", 16, 64))),
    "voltage": ("V", "voltage", (("+", 0, 16), ("-", 0, 96))),
    "current": ("I", "current", (("+", 0, 0), ("-", 0, 80))),
    "diode": ("D", "diode", (("+", 16, 0), ("-", 16, 64))),
    "schottky": ("D", "diode", (("+", 16, 0), ("-", 16, 64))),
    "zener": ("D", "zener", (("+", 16, 0), ("-", 16, 64))),
    "varactor": ("D", "diode", (("+", 16, 0), ("-", 16, 64))),
    "led": ("D", "led", (("+", 16, 0), ("-", 16, 64))),
    "npn": ("QN", "npn", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96))),
    "npn2": ("QN", "npn", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96))),
    "npn3": ("QN", "npn", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96))),
    "npn4": ("QN", "npn", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96), ("S", 64, 48))),
    "pnp": ("QP", "pnp", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96))),
    "pnp2": ("QP", "pnp", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96))),
    "pnp4": ("QP", "pnp", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96), ("S", 64, 48))),
    "lpnp": ("QP", "pnp", (("C", 64, 0), ("B", 0, 48), ("E", 64, 96), ("S", 64, 48))),
    "nmos": ("MN", "nmos", (("D", 48, 0), ("G", 0, 80), ("S", 48, 96))),
    "pmos": ("MP", "pmos", (("D", 48, 0), ("G", 0, 80), ("S", 48, 96))),
    "nmos4": ("MN", "nmos4", (("D", 48, 0), ("G", 0, 80), ("S", 48, 96), ("B", 48, 48))),
    "pmos4": ("MP", "pmos4", (("D", 48, 0), ("G", 0, 80), ("S", 48, 96), ("B", 48, 48))),
    "njf": ("JN", "njf", (("D", 48, 0), ("G", 0, 64), ("S", 48, 96))),
    "pjf": ("JP", "pjf", (("D", 48, 0), ("G", 0, 64), ("S", 48, 96))),
    "mesfet": ("Z", "njf", (("D", 48, 0), ("G", 0, 80), ("S", 48, 96))),
    "sw": ("S", "switch", (("A", 0, 16), ("B", 0, 96), ("NC+", -48, 80), ("NC-", -48, 32))),
    "csw": ("W", "switch", (("+", 0, 0), ("-", 0, 80))),
    "e": ("E", "vcvs", (("+", 0, 16), ("-", 0, 96), ("P", -48, 32), ("N", -48, 80))),
    "e2": ("E", "vcvs", (("+", 0, 16), ("-", 0, 96), ("P", -48, 80), ("N", -48, 32))),
    "f": ("F", "cccs", (("+", 0, 0), ("-", 0, 80))),
    "g": ("G", "vccs", (("+", 0, 96), ("-", 0, 16), ("NC+", -48, 32), ("NC-", -48, 80))),
    "g2": ("G", "vccs", (("+", 0, 96), ("-", 0, 16), ("NC+", -48, 80), ("NC-", -48, 32))),
    "h": ("H", "ccvs", (("+", 0, 16), ("-", 0, 96))),
    "bv": ("B", "bvoltage", (("+", 0, 16), ("-", 0, 96))),
    "bi": ("B", "bcurrent", (("+", 0, 0), ("-", 0, 80))),
    "bi2": ("B", "bcurrent", (("+", 0, 80), ("-", 0, 0))),
    "tline": ("T", "", (("I1", -48, -16), ("R1", -48, 16), ("I2", 48, -16), ("R2", 48, 16))),
    "ltline": ("O", "", (("I1", -48, -16), ("R1", -48, 16), ("I2", 48, -16), ("R2", 48, 16))),
    "load": ("I", "current", (("A", 16, 0), ("B", 16, 64))),
    "load2": ("I", "current", (("+", 0, 0), ("-", 0, 80))),
}
_DEFAULT_MODELS = {"QN": "NPN", "QP": "PNP", "MN": "NMOS", "MP": "PMOS", "JN": "NJF", "JP": "PJF", "D": "D"}


def _drawn_like(name: str, pins: Sequence[tuple[str, int, int]]) -> list[str]:
    """Draw a symbol with these pins, by stretching one of ours."""
    box = Rect.around(Point(x, y) for _, x, y in pins)
    if not name:
        return [f"RECTANGLE Normal {box.left + 16} {box.top - 8} {box.right - 16} {box.bottom + 8}"]
    ours = BUILTIN_SYMBOLS[name]
    first, second = (ours.pin(number).position for number in (1, len(pins) if len(pins) == 3 else 2))
    (_, x1, y1), (_, _, y2) = pins[0], pins[2 if len(pins) == 3 else 1]
    rise = Fraction(y2 - y1, second.y - first.y)

    def place(point: Point) -> str:
        return f"{round(x1 + (point.x - first.x) * Fraction(8, 5))} {round(y1 + (point.y - first.y) * rise)}"

    lines = []
    for graphic in ours.graphics:
        points = [place(point) for point in graphic.points]
        if graphic.kind is GraphicKind.POLYLINE:
            lines += [f"LINE Normal {a} {b}" for a, b in zip(points, points[1:])]
        elif graphic.kind is not GraphicKind.TEXT:
            card = {GraphicKind.ELLIPSE: "CIRCLE", GraphicKind.RECTANGLE: "RECTANGLE", GraphicKind.ARC: "ARC"}[graphic.kind]
            lines.append(f"{card} Normal {' '.join(points)}")
    for (_, x, y), pin in zip(pins, ours.ordered_pins):
        if (start := place(pin.position)) != f"{x} {y}":
            lines.append(f"LINE Normal {start} {x} {y}")
    return lines


def standard_symbol(name: str) -> AsyFile | None:
    """Return one of the basic symbols, without needing an LTspice installation."""
    entry = _STANDARD.get(name.lower())
    if entry is None:
        return None
    prefix, like, pins = entry
    result = AsyFile(attributes={"Prefix": prefix}, drawings=_drawn_like(like, pins))
    if prefix in _DEFAULT_MODELS:
        result.attributes["Value"] = _DEFAULT_MODELS[prefix]
    for number, (pin, x, y) in enumerate(pins, start=1):
        result.pins.append(AsyPin(x, y, attributes={"PinName": pin, "SpiceOrder": str(number)}))
    return result


_LENGTHS = {"LINE": 4, "RECTANGLE": 4, "CIRCLE": 4, "ARC": 8}


def _graphics(drawings: Iterable[str], scale: Fraction) -> list[Graphic]:
    """Translate the lines, circles and texts of a file."""
    result = []
    for line in drawings:
        words = line.split()
        try:
            if words[0] == "TEXT":
                x, y, align, _, text = line.split(" ", 5)[1:]
                shown = text.lstrip("!;")
                shift = {"Left": 1, "Right": -1}.get(align, 0) * len(shown) * 3
                if shown:
                    at = scaled(int(x), int(y), scale)
                    result.append(Graphic(GraphicKind.TEXT, (Point(at.x + shift, at.y),), shown))
                continue
            count = _LENGTHS[words[0]]
            numbers = [int(word) for word in words[2 : 2 + count]]
            points = tuple(scaled(x, y, scale) for x, y in zip(numbers[::2], numbers[1::2], strict=True))
            if words[0] == "LINE":
                kind = GraphicKind.POLYLINE
            elif words[0] == "RECTANGLE":
                kind = GraphicKind.RECTANGLE
            else:
                kind = GraphicKind.ELLIPSE if words[0] == "CIRCLE" else GraphicKind.ARC
                box = Rect.around(points[:2])
                points = (*box.corners(), *points[2:])
            result.append(Graphic(kind, points))
        except (KeyError, ValueError, IndexError):
            continue  # something that is only decoration, and not known here
    return result


def symbol_from(asy: AsyFile, name: str, scale: Fraction = _SCALES[0]) -> SymbolDef:
    """Translate a symbol."""
    letter = asy.attributes.get("Prefix", "")[:1].upper()
    pins = []
    graphics = _graphics(asy.drawings, scale)
    for number, pin in asy.ordered_pins():
        at = scaled(pin.x, pin.y, scale)
        title = pin.attributes.get("PinName", str(number))
        pins.append(Pin(number, title, at, PinType.PASSIVE))
        align, _, offset = pin.label.partition(" ")
        if align in ("LEFT", "RIGHT", "TOP", "BOTTOM"):
            gap = round(int(offset or 8) * scale) + len(title) * 3
            moves = {"LEFT": (gap, 0), "RIGHT": (-gap, 0), "TOP": (0, 12), "BOTTOM": (0, -12)}
            graphics.append(Graphic(GraphicKind.TEXT, (at + Point(*moves[align]),), title))
    return SymbolDef(
        name,
        letter if letter.isalpha() else "",
        tuple(pins),
        tuple(graphics),
        kind=SymbolKind.DEVICE if letter else SymbolKind.BLOCK,
        description=asy.attributes.get("Description", ""),
        category="LTspice",
        default_value=asy.attributes.get("Value", ""),
        reference_prefix="U" if letter in "AX" else "",
    )


def read_symbol(path: Path) -> SymbolDef:
    """Read an ``.asy`` file."""
    return symbol_from(AsyFile.parse(read_text(path)), path.stem)


def symbol_file(symbol: SymbolDef, up: Fraction = Fraction(8, 5)) -> AsyFile:
    """Return a symbol as an ``.asy`` file; ``up`` is the scale."""

    def place(point: Point) -> str:
        at = scaled(point.x, point.y, up)
        return f"{at.x} {at.y}"

    result = AsyFile(kind="BLOCK" if symbol.kind is SymbolKind.BLOCK else "CELL")
    cards = {GraphicKind.ELLIPSE: "CIRCLE", GraphicKind.RECTANGLE: "RECTANGLE", GraphicKind.ARC: "ARC"}
    for graphic in symbol.graphics:
        points = [place(point) for point in graphic.points]
        if graphic.kind is GraphicKind.POLYLINE:
            result.drawings += [f"LINE Normal {a} {b}" for a, b in zip(points, points[1:])]
        elif graphic.kind is GraphicKind.TEXT:
            if text := " ".join(graphic.text.split()):
                result.drawings.append(f"TEXT {points[0]} Center 2 {text}")
        else:
            result.drawings.append(f"{cards[graphic.kind]} Normal {' '.join(points)}")
    box = symbol.bounds()
    corner = scaled(box.right, box.top, up)
    result.windows = [f"0 {corner.x + 8} {corner.y} Left 2", f"3 {corner.x + 8} {corner.y + 32} Left 2"]
    if symbol.prefix and symbol.kind is not SymbolKind.BLOCK:
        result.attributes["Prefix"] = symbol.prefix
    if symbol.description:
        result.attributes["Description"] = symbol.description
    for order, pin in enumerate(symbol.ordered_pins, start=1):
        at = scaled(pin.position.x, pin.position.y, up)
        result.pins.append(AsyPin(at.x, at.y, attributes={"PinName": pin.name, "SpiceOrder": str(order)}))
    return result


def write_symbol(symbol: SymbolDef, path: Path) -> None:
    """Write an ``.asy`` file."""
    ExportResult({path.name: encode(symbol_file(symbol).text())}).write(path.parent)


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Found:
    """A symbol file and where it is from."""

    file: AsyFile
    path: Path | None
    is_installed: bool


def _spelled(name: str) -> str:
    """Return a symbol name from a file as a relative path with ``/``."""
    return re.sub(r"[\\/]+", "/", name)


class _Reader:
    """Reads a schematic, and the schematics of its blocks."""

    def __init__(self, libraries: Sequence[Path]) -> None:
        self.result = ImportResult(Project())
        self._libraries = libraries
        self._symbols: dict[tuple[str, Path], _Found | None] = {}
        self._sheets: dict[Path, str] = {}

    # -- files ---------------------------------------------------------------- #

    def _find_symbol(self, name: str, folder: Path) -> _Found | None:
        key = (_spelled(name).lower(), folder)
        if key not in self._symbols:
            self._symbols[key] = self._load_symbol(_spelled(name), folder)
        return self._symbols[key]

    def _load_symbol(self, name: str, folder: Path) -> _Found | None:
        stem = name.rsplit("/", 1)[-1]
        places = [(folder / f"{spelling}.asy", False) for spelling in dict.fromkeys((name, stem))]
        for library in self._libraries:
            index = file_index(library / "sym", ".asy")
            if (path := index.get(name.lower()) or index.get(stem.lower())) is not None:
                places.append((path, True))
        for path, is_installed in places:
            try:
                return _Found(AsyFile.parse(read_text(path)), path, is_installed)
            except (OSError, ParseError):
                continue
        standard = standard_symbol(name)
        return _Found(standard, None, True) if standard else None

    def _definition(self, name: str, files: Iterable[str], folder: Path) -> tuple[str, bool] | None:
        """Return a model or subcircuit, and whether it came with LTspice."""
        places = [(folder, False)]
        places += [(library / part, True) for library in self._libraries for part in ("sub", "cmp", ".")]
        for file in dict.fromkeys(files):
            for place, is_installed in places:
                library = load_library(place / file.replace("\\", "/"))
                if library is not None and (text := find_definition(library, name)) is not None:
                    return text, is_installed
        return None

    # -- sheets --------------------------------------------------------------- #

    def sheet(self, path: Path) -> str:
        """Read a schematic, unless it has been, and return the name of its sheet."""
        path = path.resolve()
        if path in self._sheets:
            return self._sheets[path]
        name, number = path.stem, 2
        while name in self.result.project.sheets:
            name, number = f"{path.stem}_{number}", number + 1
        self._sheets[path] = name
        file = AscFile.parse(read_text(path))
        sheet = self.result.project.add_sheet(Schematic(name))
        self._fill(sheet, file, path.parent)
        return name

    def _fill(self, sheet: Schematic, file: AscFile, folder: Path) -> None:
        found = [self._find_symbol(use.name, folder) for use in file.symbols]
        electrical = [number for wire in file.wires for number in wire]
        electrical += [number for flag in file.flags for number in (flag.x, flag.y)]
        for use, symbol in zip(file.symbols, found):
            electrical += (use.x, use.y)
            electrical += [number for pin in (symbol.file.pins if symbol else ()) for number in (pin.x, pin.y)]
        scale = exact_scale(electrical, _SCALES)

        for x1, y1, x2, y2 in file.wires:
            start, end = scaled(x1, y1, scale), scaled(x2, y2, scale)
            if start != end:
                sheet.add_wire(start, end)
        parts = PartList(self.result, sheet)
        for flag in file.flags:
            at = scaled(flag.x, flag.y, scale)
            if flag.name.strip() == "0":
                parts.add_ground(at)
            elif flag.name.strip():
                port = _PORTS.get(flag.port.strip().lower(), PortDirection.BIDIRECTIONAL) if flag.port else None
                sheet.add_label(flag.name, at, port)
        for text in file.texts:
            self._add_text(sheet, text, scale)
        libraries = _included_files(sheet)
        for use, symbol in zip(file.symbols, found):
            parts.add(self._part(use, symbol, scale, folder, libraries))
        if graphics := _graphics(file.drawings, scale):
            drawing = SymbolDef("drawing", graphics=tuple(graphics), kind=SymbolKind.GRAPHIC, reference_prefix="DRAWING")
            component = parts.add(Component(drawing, ""))
            save_origin(component.attributes, ORIGIN, {"scale": str(scale), "drawings": file.drawings})

    @staticmethod
    def _add_text(sheet: Schematic, line: TextLine, scale: Fraction) -> None:
        kind = TextKind.DIRECTIVE if line.content.startswith("!") else TextKind.COMMENT
        content = line.content[1:] if line.content[:1] in "!;" else line.content
        item = sheet.add_text(content.replace("\\n", "\n"), scaled(line.x, line.y, scale), kind)
        save_origin(item.attributes, ORIGIN, {"scale": str(scale), "align": line.align, "size": line.size})

    # -- parts ---------------------------------------------------------------- #

    def _part(
        self, use: SymbolUse, found: _Found | None, scale: Fraction, folder: Path, libraries: Sequence[str]
    ) -> Component:
        turns, mirrored = int(use.orientation[1:]) // 90, use.orientation[0] == "M"
        name = _spelled(use.name)
        part = Component(
            SymbolDef(name, graphics=(Graphic(GraphicKind.RECTANGLE, (Point(0, 0), Point(40, 40))),), kind=SymbolKind.GRAPHIC),
            use.attributes.get("InstName", ""),
            scaled(use.x, use.y, scale),
            mirrored_last(turns, mirrored),
        )
        origin: dict[str, Any] = {
            "symbol": use.name, "scale": str(scale), "windows": use.windows, "attributes": use.attributes,
        }  # fmt: skip
        if found is None:
            self.result.warn(f"{part.reference}: the symbol {name} was not found, so the part is not simulated", part)
        else:
            attributes = {**found.file.attributes, **use.attributes}
            prefix = {"Prefix": attributes.get("Prefix", "")}  # a placed part may have its own
            part.symbol = symbol_from(replace(found.file, attributes=found.file.attributes | prefix), name, scale)
            if not found.is_installed:
                origin["file"] = found.file.text()
            if part.symbol.kind is SymbolKind.BLOCK:
                self._make_block(part, attributes, found, folder)
            else:
                origin["is_local"] = self._make_device(part, attributes, folder, libraries)
        origin["value"], origin["params"] = part.value, dict(part.params)
        save_origin(part.attributes, ORIGIN, origin)
        return part

    def _make_block(self, part: Component, attributes: Mapping[str, str], found: _Found, folder: Path) -> None:
        """Connect a symbol without a prefix to the schematic with its name."""
        stem = part.symbol.name.rsplit("/", 1)[-1]
        places = [folder, *([found.path.parent] if found.path else [])]
        path = next((place / f"{stem}.asc" for place in places if (place / f"{stem}.asc").is_file()), None)
        if path is None:
            self.result.warn(f"{part.reference}: {stem}.asc was not found, so the block is not simulated", part)
            part.enabled = False
            return
        texts = [attributes.get(name, "") for name in (*_VALUE_FIELDS, *_LINE_FIELDS)]
        words = [word for word in split_tokens(" ".join(texts)) if word.lower() != "params:" and "=" in word]
        part.params = split_parameters(words)[1]
        part.sheet = self.sheet(path)
        part.value = ""
        for label in add_missing_ports(part, self.result.project.sheets[part.sheet], self.result):
            save_origin(label.attributes, ORIGIN, {"port": ""})  # LTspice goes by the name alone

    def _make_device(
        self, part: Component, attributes: Mapping[str, str], folder: Path, libraries: Sequence[str]
    ) -> bool:
        """Set value, parameters and models; returns whether a model is a local file."""
        symbol, prefix = part.symbol, attributes["Prefix"].strip().upper()
        letter = prefix[:1]
        files = [attributes["ModelFile"]] if attributes.get("ModelFile", "").strip() else []
        if _names_library(attributes):
            files.append(attributes["SpiceModel"])
        words = split_tokens(" ".join(_used_fields(attributes)).partition(";")[0])
        rest, params = split_parameters([word for word in words if word.lower() != "params:"])
        if letter == "B" or not rest:  # V=..., R=... or Laplace=...
            rest, params = words, {}
        part.value, part.params = " ".join(rest), params

        template, models = "", dict[str, str]()
        is_local = False
        if letter in "@&":
            if letter == "&":  # it only listens
                template = "*%fraprobe $ref $n1 $n2 $n3 $n4 $value $params"
            elif "zm" in part.value.lower().split():  # it measures an impedance with a current
                template = "I_$ref $n2 $n1 0\n*%fra $ref I_$ref $n1 $n2 $value $params"
            else:
                template = "V_$ref $n1 $n2 0\n*%fra $ref V_$ref $n1 $n2 $value $params"
        elif letter == "J" and len(symbol.pins) == 2:  # the jumper joins two nets
            template = "V_$ref $n1 $n2 0"
        elif letter == "M" and len(symbol.pins) == 3:
            template = FET_TEMPLATE
        elif letter == "A":
            numbers = {pin.number for pin in symbol.pins}
            nodes = " ".join(f"$n{number}" if number in numbers else "0" for number in range(1, 9))
            template = f"$ref {nodes} $value $params"
        else:
            numbers = {pin.number for pin in symbol.pins}
            if letter == "X" and len(numbers) < (last := max(numbers, default=0)):  # the rest get empty nodes
                places = (f"$n{number}" if number in numbers else f"MP_${{ref}}_{number}" for number in range(1, last + 1))
                template = f"$ref {' '.join(places)} $value $params"
        if letter in "DQMJZX" and not template.startswith("V_") and rest:
            model = rest[0]
            if model.upper() == _DEFAULT_MODELS.get("D" if letter == "D" else prefix[:2]):
                models[model] = f".model {model} {model}"
            else:
                standard = {"D": "dio", "Q": "bjt", "M": "mos", "J": "jft"}.get(letter)
                found = self._definition(model, [*files, *libraries, *([f"standard.{standard}"] if standard else [])], folder)
                if found is not None:
                    models[model] = found[0]
                    is_local = not found[1] and self._definition(model, libraries, folder) is None
                elif files:
                    self.result.warn(f"{part.reference}: {model} cannot be read from {files[0]}; it may be encrypted", part)
        if array := re.fullmatch(r"(.+)\[(\d+):(\d+)\]", part.reference.strip()):  # several in parallel
            template = _repeated(template, letter, array.group(1), int(array.group(2)), int(array.group(3)))
        part.symbol = replace(symbol, spice_template=template, models=models)
        return is_local


def _repeated(template: str, letter: str, name: str, first: int, last: int) -> str:
    """Return the template of a part called ``name[first:last]``."""
    if not name.upper().startswith(letter):
        name = f"{letter}_{name}"
    name = re.sub(r"\W", "_", name)
    each = (template or "$ref $nodes $value $params").replace("${ref}", "$ref")
    low, high = sorted((first, last))
    return "\n".join(each.replace("$ref", f"{name}_{number}") for number in range(low, min(high, low + 999) + 1))


def _is_library(text: str) -> bool:
    return _LIBRARY_FILE.fullmatch(text.strip()) is not None


def _names_library(attributes: Mapping[str, str]) -> bool:
    """Return whether ``SpiceModel`` is a file rather than part of the value."""
    model, others = attributes.get("SpiceModel", "").strip(), ("Value2", "Prefix")
    if not model or attributes.get("ModelFile", "").strip():
        return False
    return _is_library(model) or (all(attributes.get(name) for name in others) and attributes["Prefix"][:1] in "Xx")


def _used_fields(attributes: Mapping[str, str]) -> list[str]:
    """Return what LTspice puts after the nodes of an element."""
    names = [*_VALUE_FIELDS, *_LINE_FIELDS]
    if _names_library(attributes):
        names = names[2:]
    elif attributes.get("Value", "").strip().casefold() == attributes.get("Value2", "").strip().casefold():
        names.remove("Value2")
    texts = (attributes.get(name, "").strip() for name in names)
    return [text for text in texts if text and text != '""']


def _included_files(sheet: Schematic) -> list[str]:
    pattern = re.compile(r"^\s*\.(?:lib|inc|include)\s+[\"']?([^\"'\n]+)", re.IGNORECASE | re.MULTILINE)
    return [name.strip() for text in sheet.directives() for name in pattern.findall(text)]


def read_project(path: Path, libraries: Sequence[Path] | None = None) -> ImportResult:
    """Read a schematic with its blocks and models.

    Args:
        path: The ``.asc`` file.
        libraries: The ``lib`` folders of LTspice; by default those found here.

    Raises:
        ParseError: if the file is not a valid schematic.
    """
    places = ltspice_libraries() if libraries is None else libraries
    reader = _Reader(places)
    reader.sheet(path)
    folders = [path.resolve().parent, *(place / part for place in places for part in ("sub", "cmp"))]
    reader.result.project.library_paths = [str(folder) for folder in folders]
    return reader.result


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

# Ours: theirs, their orientation, and where their origin goes. Pin 1 falls on ours.
_EQUIVALENTS: dict[str, tuple[str, str, int, int]] = {
    "resistor": ("res", "R0", -16, -64),
    "inductor": ("ind", "R0", -16, -64),
    "capacitor": ("cap", "R0", -16, -48),
    "diode": ("diode", "R0", -16, -48),
    "zener": ("zener", "R0", -16, -48),
    "led": ("LED", "R0", -16, -48),
    "voltage": ("voltage", "R0", 0, -64),
    "current": ("current", "R0", 0, -48),
    "bvoltage": ("bv", "R0", 0, -64),
    "bcurrent": ("bi", "R0", 0, -48),
    "vcvs": ("e", "R0", 0, -64),
    "vccs": ("g2", "M180", 0, 48),
    "cccs": ("f", "R0", 0, -48),
    "ccvs": ("h", "R0", 0, -64),
    "npn": ("npn", "R0", -32, -48),
    "pnp": ("pnp", "R0", -32, -48),
    "nmos": ("nmos", "R0", -16, -48),
    "pmos": ("pmos", "R0", -16, -48),
    "nmos4": ("nmos4", "R0", -16, -48),
    "pmos4": ("pmos4", "R0", -16, -48),
    "njf": ("njf", "R0", -16, -48),
    "pjf": ("pjf", "R0", -16, -48),
}
_ALL_ORIENTATIONS = tuple(Orientation(turn, mirrored) for mirrored in (False, True) for turn in Rotation)


def _orientation_text(orientation: Orientation) -> str:
    return f"{'M' if orientation.mirrored else 'R'}{turns_before_mirror(orientation) * 90}"


def _orientation(text: str) -> Orientation:
    return mirrored_last(int(text[1:]) // 90, text[0] == "M")


def _combined(first: Orientation, second: Orientation) -> Orientation:
    """Return the orientation that equals ``first`` followed by ``second``."""
    probes = (Point(1, 0), Point(0, 1))
    wanted = [second.apply(first.apply(probe)) for probe in probes]
    return next(o for o in _ALL_ORIENTATIONS if [o.apply(probe) for probe in probes] == wanted)


class _Writer:
    """Writes a project: a schematic per sheet, and the symbols LTspice lacks."""

    def __init__(self, project: Project, name: str) -> None:
        self.result = ExportResult()
        self._project = project
        self._file_names = SheetNames(project, name)
        self._symbols: dict[str, str] = {}

    def write(self) -> ExportResult:
        """Write the top level and all sheets below it."""
        for name, stem in self._file_names.used():
            self.result.files[f"{stem}.asc"] = encode(self._sheet(self._project.sheets[name]).text())
        bundle_includes(self._project, self.result)
        return self.result

    # -- sheets --------------------------------------------------------------- #

    def _sheet(self, sheet: Schematic) -> AscFile:
        self._file = file = AscFile()
        up = 1 / _scale_of(sheet)
        self._up = up
        for start, end, _ in wire_pieces(sheet):
            a, b = scaled(start.x, start.y, up), scaled(end.x, end.y, up)
            file.wires.append((a.x, a.y, b.x, b.y))
        for label in sheet.labels.values():
            self._add_label(label)
        extra: list[str] = []
        ours: list[Component] = []
        for part in sheet.components.values():
            self._add_part(part, extra, ours)
        for item in sheet.texts.values():
            self._add_text(item)
        extra += used_model_cards(self._project, ours)
        box = sheet.bounds() or Rect(0, 0, 0, 0)
        y = box.bottom + 60
        for text in extra:
            at = scaled(box.left, y, up)
            file.texts.append(TextLine(at.x, at.y, "Left", "2", "!" + _escaped(text)))
            y += 20 * (len(text.splitlines()) + 1)
        size = scaled(max(box.right, 550), max(y, 425), up)
        file.sheet = f"1 {size.x} {size.y}"
        return file

    def _add_label(self, label: NetLabel) -> None:
        at = scaled(label.position.x, label.position.y, self._up)
        port = _PORT_NAMES[label.port] if label.port else ""
        port = str(load_origin(label.attributes, ORIGIN).get("port", port))
        self._file.flags.append(Flag(at.x, at.y, "0" if label.is_ground else label.name, port))

    def _add_text(self, item: TextItem) -> None:
        origin = load_origin(item.attributes, ORIGIN)
        at = scaled(item.position.x, item.position.y, self._up)
        align, size = str(origin.get("align", "Left")), str(origin.get("size", "2"))
        content = _escaped(item.text)
        if item.kind is TextKind.DIRECTIVE:
            if foreign := foreign_card(item.text):
                self.result.warn(f"LTspice does not know {foreign}; it is written as a comment")
            content = f"{';' if foreign else '!'}{content}"
        else:
            content = f";{content}"
        self._file.texts.append(TextLine(at.x, at.y, align, size, content))

    # -- parts ---------------------------------------------------------------- #

    def _add_part(self, part: Component, extra: list[str], ours: list[Component]) -> None:
        origin = load_origin(part.attributes, ORIGIN)
        if "drawings" in origin:
            self._file.drawings += _moved(origin["drawings"], scaled(part.position.x, part.position.y, self._up))
        elif part.symbol.kind is SymbolKind.GROUND:
            at = scaled(part.position.x, part.position.y, self._up)
            self._file.flags.append(Flag(at.x, at.y, "0"))
        elif "symbol" in origin:
            self._add_original(part, origin, extra)
        elif not is_simulated(part.symbol):
            self.result.warn(f"{part.reference}: LTspice has nothing like it, so it is left out")
        elif not part.enabled:
            self.result.warn(f"{part.reference} is disabled, so it is left out")
        else:
            ours.append(part)
            self._add_ours(part, extra)

    def _place(self, part: Component, name: str, attributes: dict[str, str]) -> SymbolUse:
        at = scaled(part.position.x, part.position.y, self._up)
        use = SymbolUse(name, at.x, at.y, _orientation_text(part.orientation), [], attributes)
        self._file.symbols.append(use)
        return use

    def _add_original(self, part: Component, origin: Mapping[str, Any], extra: list[str]) -> None:
        """Write a part that came from LTspice, with any changes made since."""
        attributes = dict(origin["attributes"])
        if part.reference or "InstName" in attributes:
            attributes["InstName"] = part.reference
        file = AsyFile.parse(origin["file"]) if "file" in origin else None
        if part.value != origin.get("value") or part.params != origin.get("params"):
            found = file or self._installed(str(origin["symbol"]))
            _edit(attributes, found.attributes if found else {}, part)
        name = str(origin["symbol"])
        if part.symbol.kind is SymbolKind.BLOCK and part.sheet in self._file_names:
            name = self._file_names[part.sheet]
        if file is not None:
            name = self._symbol_name(name, file.text())
        if origin.get("is_local"):
            extra += [card for card in part.symbol.models.values() if card not in extra]
        self._place(part, name, attributes).windows = list(origin["windows"])

    @staticmethod
    def _installed(name: str) -> AsyFile | None:
        found = _Reader(ltspice_libraries())._find_symbol(name, Path("."))
        return found.file if found else None

    def _add_ours(self, part: Component, extra: list[str]) -> None:
        symbol = part.symbol
        params = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
        attributes = {"InstName": part.reference, "Value": " ".join(part.value.split())}
        if params:
            attributes["SpiceLine"] = params
        known = _EQUIVALENTS.get(symbol.name)
        if known is not None and BUILTIN_SYMBOLS[symbol.name] == symbol and self._up == Fraction(8, 5):
            self._add_equivalent(part, known, attributes)
            return
        if symbol.kind is SymbolKind.BLOCK:
            wanted = self._file_names.get(part.sheet, safe_file_name(symbol.name))
            del attributes["Value"]
        elif symbol.spice_template and symbol.spice_template != FET_TEMPLATE:
            wanted, text = expand_to_subcircuit(part, self.result)
            extra.append(text)
            symbol = replace(symbol, prefix="X", description=symbol.description or symbol.name)
            attributes = {"InstName": part.reference, "Value": wanted}
            wanted = safe_file_name(symbol.name)
        else:
            wanted = safe_file_name(symbol.name)
            if symbol.spice_template:
                symbol = replace(symbol, name=wanted)
        self._place(part, self._symbol_name(wanted, symbol_file(symbol, self._up).text()), attributes)

    def _add_equivalent(self, part: Component, known: tuple[str, str, int, int], attributes: dict[str, str]) -> None:
        """Use a symbol of LTspice; short wires make up for the different size."""
        name, turned, x, y = known
        base = scaled(part.position.x, part.position.y, self._up)
        local = _orientation(turned)
        at = base + part.orientation.apply(Point(x, y))
        orientation = _combined(local, part.orientation)
        self._file.symbols.append(SymbolUse(name, at.x, at.y, _orientation_text(orientation), [], attributes))
        for pin, (_, px, py) in zip(part.symbol.ordered_pins, _STANDARD[name.lower()][2]):
            theirs = local.apply(Point(px, py)) + Point(x, y)
            ours = scaled(pin.position.x, pin.position.y, self._up)
            path = [part.orientation.apply(p) + base for p in (theirs, Point(ours.x, theirs.y), ours)]
            self._file.wires += [(a.x, a.y, b.x, b.y) for a, b in zip(path, path[1:]) if a != b]

    def _symbol_name(self, wanted: str, text: str) -> str:
        """Write a symbol file next to the schematic and return its name."""
        stem = _spelled(wanted).rsplit("/", 1)[-1]
        if stem.lower() in _STANDARD:
            stem = f"{stem}_ose"
        name, number = stem, 2
        while self._symbols.setdefault(name.casefold(), text) != text:
            name, number = f"{stem}_{number}", number + 1
        self.result.files[f"{name}.asy"] = encode(text)
        return name


def _scale_of(sheet: Schematic) -> Fraction:
    """Return the scale at which a sheet was read."""
    everything = [part.attributes for part in sheet.components.values()]
    everything += [text.attributes for text in sheet.texts.values()]
    for attributes in everything:
        if (scale := load_origin(attributes, ORIGIN).get("scale")) is not None:
            return Fraction(scale)
    return _SCALES[0]


def _escaped(text: str) -> str:
    return "\\n".join(text.splitlines())


def _moved(drawings: Iterable[str], by: Point) -> list[str]:
    """Move the drawing lines of a file."""
    if by == Point(0, 0):
        return list(drawings)
    result = []
    for line in drawings:
        words = line.split(" ")
        for index in range(2, 2 + _LENGTHS.get(words[0], 0)):
            words[index] = str(int(words[index]) + (by.y if index % 2 else by.x))
        result.append(" ".join(words))
    return result


def _edit(attributes: dict[str, str], defaults: Mapping[str, str], part: Component) -> None:
    """Put a changed value and parameters into the attributes of a part."""
    everything = {**defaults, **attributes}
    fields = [name for name in _VALUE_FIELDS if everything.get(name, "").strip() not in ("", '""')]
    if _names_library(everything):
        fields = ["Value2"]
    main = fields[0] if fields else "Value"
    for name in fields:
        attributes[name] = '""'
    attributes[main] = " ".join(part.value.split()) or '""'
    for name in _LINE_FIELDS:
        if everything.get(name):
            attributes[name] = '""'
    if part.params:
        attributes["SpiceLine"] = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())


def export_project(project: Project, name: str) -> ExportResult:
    """Return the files of a project; ``name`` is that of the main ``.asc``."""
    return _Writer(project, name).write()
