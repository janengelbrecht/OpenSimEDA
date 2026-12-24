"""KiCad schematics: ``.kicad_sch``, as written by version 6 and later.

The files are S-expressions, with the symbols inside. The ``Sim.`` fields tell
how a part is simulated; :mod:`io_parsers.kicad_sim` translates them. Symbol
name, pin numbers, footprint and so on stay with the part, so that they are
there again when the schematic goes back to KiCad.
"""

from __future__ import annotations

import math
import re
import uuid
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path

from core.models import (
    Component,
    Graphic,
    GraphicKind,
    Orientation,
    Pin,
    PinType,
    Point,
    PortDirection,
    Project,
    Rect,
    Schematic,
    SymbolDef,
    SymbolKind,
    TextKind,
)
from core.production import CHIP, IN_BOM, PINS, attribute, is_physical, legs_of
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
    is_simulated,
    load_origin,
    mirrored_last,
    read_text,
    save_origin,
    turns_before_mirror,
    used_model_cards,
    whole,
    wire_pieces,
)
from io_parsers.kicad_sim import Models, field_text, native_value

ORIGIN = "_kicad"
_VERSION = "20250114"
_UNIT = 10_000  # positions are read in tenths of a micrometre
_SCALES = [Fraction(10, 12700), Fraction(10, 6350), Fraction(10, 2540), Fraction(10, 1270)]
_MM = 0.127  # per unit of ours: the grid of 10 is 50 mil
_HIDDEN_FIELDS = ("Reference", "Value", "Footprint", "Datasheet", "Description")

Node = list["Node | str"]
"""A list of the file. Texts in quotes begin with a quote, so as to tell them from words."""


# --------------------------------------------------------------------------- #
# S-expressions
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r'\s*(?:([()])|"((?:[^"\\]|\\.)*)"|([^\s()"]+))')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


def parse(text: str) -> Node:
    """Read an S-expression.

    Raises:
        ParseError: if brackets do not match.
    """
    stack: list[Node] = [[]]
    position, end = 0, len(text.rstrip())
    while position < end:
        match = _TOKEN_RE.match(text, position)
        if match is None:
            raise ParseError("unexpected text", text.count("\n", 0, position) + 1)
        position = match.end()
        bracket, quoted, word = match.groups()
        if bracket == "(":
            stack.append([])
        elif bracket == ")":
            if len(stack) < 2:
                raise ParseError("one ) too many", text.count("\n", 0, position) + 1)
            done = stack.pop()
            stack[-1].append(done)
        elif quoted is not None:
            stack[-1].append('"' + re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), quoted, flags=re.DOTALL))
        else:
            stack[-1].append(word)
    if len(stack) != 1 or len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise ParseError("the file ends too early")
    return stack[0][0]


def _all(node: Node, *names: str) -> Iterator[Node]:
    return (item for item in node if isinstance(item, list) and item and item[0] in names)


def _first(node: Node, name: str) -> Node:
    return next(_all(node, name), [])


def _word(node: Node, index: int = 1, default: str = "") -> str:
    """Return a word of a list, without the mark of quoted texts."""
    if index >= len(node) or isinstance(item := node[index], list):
        return default
    return item.removeprefix('"')


def _numbers(node: Node, count: int = 2) -> list[int]:
    """Return numbers in tenths of a micrometre; missing ones are 0."""
    return [whole(_word(node, index, "0"), _UNIT) for index in range(1, count + 1)]


def _flag(node: Node, name: str) -> bool:
    """Tell whether ``(name yes)``, ``(name)`` or the word ``name`` is there."""
    return name in node or any(_word(item, 1, "yes") == "yes" for item in _all(node, name))


def _fields(node: Node) -> dict[str, str]:
    return {_word(item): _word(item, 2) for item in _all(node, "property")}


def _name(text: str) -> str:
    """Return the name of a net without markup and escapes."""
    text = re.sub(r"~\{([^{}]*)\}", r"\1", text)
    escapes = {"slash": "/", "backslash": "\\", "lt": "<", "gt": ">", "colon": ":", "dblquote": '"', "space": " ", "brace": "{"}
    return re.sub(r"\{(\w+)\}", lambda m: escapes.get(m[1], m[1]), text).strip()


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #

_PIN_TYPES = {"input": PinType.INPUT, "output": PinType.OUTPUT, "power_in": PinType.POWER, "power_out": PinType.POWER,
              "bidirectional": PinType.BIDIRECTIONAL, "tri_state": PinType.BIDIRECTIONAL}  # fmt: skip


@dataclass(frozen=True)
class LibPin:
    """A pin of a KiCad symbol; the number may be a text such as ``A12``."""

    number: str
    name: str
    x: int
    y: int
    kind: str
    is_hidden: bool


@dataclass
class _LibSymbol:
    """A symbol as in the file: y points up, and it may have several units."""

    name: str
    node: Node
    is_power: bool

    @classmethod
    def read(cls, node: Node) -> _LibSymbol:
        return cls(_word(node), node, bool(_first(node, "power")))

    def _bodies(self, unit: int, style: int) -> Iterator[Node]:
        for body in _all(self.node, "symbol"):
            numbers = _word(body).rsplit("_", 2)[-2:]
            if len(numbers) == 2 and numbers[0] in ("0", str(unit)) and numbers[1] in ("0", str(style)):
                yield body

    def pins(self, unit: int, style: int) -> list[LibPin]:
        """Return the pins of a unit."""
        found = []
        for body in self._bodies(unit, style):
            for pin in _all(body, "pin"):
                x, y = _numbers(_first(pin, "at"))
                number, name = _word(_first(pin, "number")), _name(_word(_first(pin, "name")))
                found.append(LibPin(number, name, x, y, _word(pin), _flag(pin, "hide")))
        return found

    def graphics(self, unit: int, style: int, scale: Fraction) -> list[Graphic]:
        """Return the drawing of a unit, with y pointing down."""
        found: list[Graphic] = []
        for body in self._bodies(unit, style):
            for item in body:
                if isinstance(item, list) and (graphic := _graphic(item, scale)) is not None:
                    found.append(graphic)
        return found


def _place(numbers: Sequence[int | float], scale: Fraction) -> Point:
    return Point(round(numbers[0] * float(scale)), round(-numbers[1] * float(scale)))


def _graphic(item: Node, scale: Fraction) -> Graphic | None:
    kind = item[0]
    is_filled = _word(_first(_first(item, "fill"), "type")) == "outline"
    if kind in ("polyline", "bezier"):
        corners = [_numbers(point) for point in _all(_first(item, "pts"), "xy")]
        points: list[tuple[float, float]] = _bezier(corners) if kind == "bezier" and len(corners) == 4 else [(x, y) for x, y in corners]
        placed = tuple(_place(point, scale) for point in points)
        return Graphic(GraphicKind.POLYLINE, placed, filled=is_filled) if len(placed) > 1 else None
    if kind == "rectangle":
        ends = (_place(_numbers(_first(item, "start")), scale), _place(_numbers(_first(item, "end")), scale))
        return Graphic(GraphicKind.RECTANGLE, ends, filled=is_filled)
    if kind == "circle":
        x, y = _numbers(_first(item, "center"))
        radius = _numbers(_first(item, "radius"), 1)[0]
        ends = (_place((x - radius, y + radius), scale), _place((x + radius, y - radius), scale))
        return Graphic(GraphicKind.ELLIPSE, ends, filled=is_filled)
    if kind == "arc":
        start, middle, end = (_numbers(_first(item, name)) for name in ("start", "mid", "end"))
        return _arc(start, middle, end, scale)
    if kind == "text" and (text := _name(_word(item))):
        return Graphic(GraphicKind.TEXT, (_place(_numbers(_first(item, "at")), scale),), text)
    if kind == "pin" and not _flag(item, "hide"):
        x, y, angle = _numbers(_first(item, "at"), 3)
        length = _numbers(_first(item, "length"), 1)[0]
        turn = math.radians(angle / _UNIT)
        tip = _place((x + length * math.cos(turn), y + length * math.sin(turn)), scale)
        if length:
            return Graphic(GraphicKind.POLYLINE, (_place((x, y), scale), tip))
    return None


def _bezier(corners: Sequence[Sequence[int]]) -> list[tuple[float, float]]:
    def at(t: float, axis: int) -> float:
        a, b, c, d = (corner[axis] for corner in corners)
        return (1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t**2 * c + t**3 * d

    return [(at(step / 8, 0), at(step / 8, 1)) for step in range(9)]


def _arc(start: Sequence[int], middle: Sequence[int], end: Sequence[int], scale: Fraction) -> Graphic:
    """Translate an arc through three points."""
    (ax, ay), (bx, by), (cx, cy) = start, middle, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if d == 0:
        return Graphic(GraphicKind.POLYLINE, (_place(start, scale), _place(end, scale)))
    a, b, c = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    x = (a * (by - cy) + b * (cy - ay) + c * (ay - by)) / d
    y = (a * (cx - bx) + b * (ax - cx) + c * (bx - ax)) / d
    reach = math.hypot(ax - x, ay - y)
    box = (_place((x - reach, y + reach), scale), _place((x + reach, y - reach), scale))
    first, last = (start, end) if d > 0 else (end, start)  # ours go counter-clockwise
    return Graphic(GraphicKind.ARC, (*box, _place(first, scale), _place(last, scale)))


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


@dataclass
class _Unit:
    """A placed unit of a symbol."""

    node: Node
    symbol: _LibSymbol
    fields: dict[str, str]
    position: Point
    orientation: Orientation
    unit: int
    style: int


_BUS_RE = re.compile(r"\[\d+\.\.\d+\]|\{[^{}]*\s[^{}]*\}")
_CARD_RE = re.compile(r"^\s*(?:\.[a-z]|k\w*\s+l\w*\s+l\w*\s)", re.IGNORECASE | re.MULTILINE)  # one such line is enough


_VOLTAGE_RE = re.compile(r"\bv\(([^()]*)\)", re.IGNORECASE)


def _without_slashes(text: str) -> str:
    """Translate ``V(/out)``: local nets begin with a slash in KiCad."""
    return _VOLTAGE_RE.sub(lambda match: re.sub(r"(^|,)\s*/(?=[^/,]+(?:,|$))", r"\1", match[0][2:-1]).join(("V(", ")")), text)


class _Reader:
    """Reads a schematic with the sheets below it."""

    def __init__(self) -> None:
        self.result = ImportResult(Project())
        self.grounded: defaultdict[str, set[str]] = defaultdict(set)  # ports of each sheet that are ground
        self._names: dict[Path, str] = {}
        self._files: dict[Path, Node] = {}
        self._left_out: list[str] = []
        self._is_flat = True

    def read(self, path: Path) -> ImportResult:
        """Read the top level and all below it."""
        root = self._load(path)
        self._is_flat = not any(_all(root, "sheet"))
        self.sheet(path, "")
        self.result.project.library_paths = [str(path.resolve().parent)]
        if self._left_out:
            names = ", ".join(self._left_out[:12]) + (" ..." if len(self._left_out) > 12 else "")
            self.result.warn(f"{len(self._left_out)} parts have no simulation model and are not simulated: {names}")
        return self.result

    def _load(self, path: Path) -> Node:
        key = path.resolve()
        if key not in self._files:
            root = parse(read_text(path))
            if root[0] != "kicad_sch":
                raise ParseError(f"{path.name} is not a KiCad schematic")
            self._files[key] = root
        return self._files[key]

    def sheet(self, path: Path, above: str) -> str:
        """Read a file, unless it has been, and return the name of its sheet."""
        key = path.resolve()
        if key in self._names:
            return self._names[key]
        root = self._load(path)
        name, number = path.stem, 2
        while name in self.result.project.sheets:
            name, number = f"{path.stem}_{number}", number + 1
        self._names[key] = name
        sheet = self.result.project.add_sheet(Schematic(name))
        here = f"{above}/{_word(_first(root, 'uuid'))}" if not above else above
        try:
            _SheetReader(self, sheet, root, path, here, self._is_flat, self._left_out).fill()
        except (ValueError, IndexError) as exc:
            raise ParseError(f"{path.name} is damaged: {exc}") from exc
        return name


class _SheetReader:
    """Fills one sheet."""

    def __init__(
        self, reader: _Reader, sheet: Schematic, root: Node, path: Path, here: str, is_flat: bool, left_out: list[str]
    ) -> None:
        self._reader = reader
        self._result = reader.result
        self._sheet = sheet
        self._root = root
        self._path = path
        self._here = here
        self._is_flat = is_flat
        self._left_out = left_out
        self._library = {symbol.name: symbol for symbol in map(_LibSymbol.read, _all(_first(root, "lib_symbols"), "symbol"))}
        self._parts = PartList(self._result, sheet)
        self._models = Models(path.resolve().parent)
        self._labels: set[tuple[str, Point]] = set()
        self._scale = exact_scale(self._coordinates(), _SCALES)
        self._globals = {_name(_word(item)).casefold() for item in _all(root, "global_label")}

    def _coordinates(self) -> Iterator[int]:
        for wire in _all(self._root, "wire"):
            for point in _all(_first(wire, "pts"), "xy"):
                yield from _numbers(point)
        for item in _all(self._root, "symbol", "label", "global_label", "hierarchical_label"):
            yield from _numbers(_first(item, "at"))
        for sheet in _all(self._root, "sheet"):
            for pin in _all(sheet, "pin"):
                yield from _numbers(_first(pin, "at"))
        for symbol in self._library.values():
            for body in _all(symbol.node, "symbol"):
                for pin in _all(body, "pin"):
                    yield from _numbers(_first(pin, "at"))

    def _at(self, node: Node) -> Point:
        x, y = _numbers(node)
        return Point(round(x * self._scale), round(y * self._scale))

    def fill(self) -> None:
        """Translate everything on the sheet."""
        self._add_wires()
        for item in _all(self._root, "label", "global_label", "hierarchical_label"):
            self._add_named(item)
        units: defaultdict[str, list[_Unit]] = defaultdict(list)
        for node in _all(self._root, "symbol"):
            if (unit := self._unit(node)) is None:
                continue
            if unit.symbol.is_power:
                self._add_power(unit)
            else:
                reference = unit.fields["Reference"]
                # Without a number, each is a part of its own.
                key = reference if not reference.endswith("?") else f"{reference} {len(units)}"
                units[key].append(unit)
        for group in units.values():
            self._add_part(group)
        for node in _all(self._root, "sheet"):
            self._add_block(node)
        for node in _all(self._root, "text"):
            self._add_text(node)
        connectivity = self._sheet.connectivity()
        for port in self._sheet.ports():
            if connectivity.net_of_label(port.id).is_ground:
                self._reader.grounded[self._sheet.name].add(port.name.casefold())
                self._sheet.remove(port.id)

    # -- connections -------------------------------------------------------- #

    def _add_wires(self) -> None:
        """Add the wires, cut at junctions: ours do not connect where they only cross."""
        dots: defaultdict[int, set[Point]] = defaultdict(set)
        columns: defaultdict[int, set[Point]] = defaultdict(set)
        for item in _all(self._root, "junction"):
            at = self._at(_first(item, "at"))
            dots[at.y].add(at)
            columns[at.x].add(at)
        for wire in _all(self._root, "wire"):
            points = [self._at(point) for point in _all(_first(wire, "pts"), "xy")]
            for start, end in zip(points, points[1:]):
                near = dots[start.y] if start.y == end.y else columns[start.x] if start.x == end.x else set[Point]()
                box = Rect.around((start, end))
                stops = sorted({start, end, *(dot for dot in near if box.contains(dot))})
                for a, b in zip(stops, stops[1:]):
                    self._sheet.add_wire(a, b)

    def _add_label(self, name: str, at: Point, port: PortDirection | None = None) -> None:
        if (name.casefold(), at) not in self._labels:
            self._labels.add((name.casefold(), at))
            self._sheet.add_label(name, at, port)

    def _global(self, name: str) -> str:
        """Return the name for a net that is the same on all sheets."""
        return name if self._is_flat else f"$G_{name}"

    def _add_named(self, item: Node) -> None:
        name, at = _name(_word(item)), self._at(_first(item, "at"))
        if not name:
            return
        if _BUS_RE.search(_word(item)):
            if item[0] == "hierarchical_label":
                self._result.warn(f"{self._sheet.name}: the bus {name} is not connected to other sheets")
            return
        if name.casefold() in ("gnd", "0"):
            self._parts.add_ground(at)
            if item[0] == "hierarchical_label":
                self._reader.grounded[self._sheet.name].add(name.casefold())
        elif item[0] == "global_label":
            self._add_label(self._global(name), at)
        elif item[0] == "hierarchical_label" and self._here.count("/") > 1:
            directions = {"input": PortDirection.INPUT, "output": PortDirection.OUTPUT}
            self._add_label(name, at, directions.get(_word(_first(item, "shape")), PortDirection.BIDIRECTIONAL))
        else:  # KiCad keeps local and global nets of the same name apart
            self._add_label(f"{name}_local" if self._is_flat and name.casefold() in self._globals else name, at)

    def _add_power(self, unit: _Unit) -> None:
        name = _name(unit.fields.get("Value", ""))
        for pin in unit.symbol.pins(unit.unit, unit.style):
            at = unit.position + unit.orientation.apply(_place((pin.x, pin.y), self._scale))
            if "PWR_FLAG" in name.upper() or not name:
                continue
            if name.casefold() in ("gnd", "0"):
                self._parts.add_ground(at)
            else:
                self._add_label(self._global(name), at)

    # -- parts -------------------------------------------------------------- #

    def _unit(self, node: Node) -> _Unit | None:
        name = _word(_first(node, "lib_name")) or _word(_first(node, "lib_id"))
        symbol = self._library.get(name)
        if symbol is None:
            self._result.warn(f"the symbol {name} is missing in the file")
            return None
        fields = _fields(node)
        for project in _all(_first(node, "instances"), "project"):
            for path in _all(project, "path"):
                if _word(path) == self._here and (reference := _word(_first(path, "reference"))):
                    fields["Reference"] = reference
        x, y, angle = _numbers(_first(node, "at"), 3)
        turns = -(angle // (90 * _UNIT)) % 4
        mirror = _word(_first(node, "mirror"))
        orientation = mirrored_last(turns + 2 if mirror == "x" else turns, bool(mirror))
        style = _word(_first(node, "body_style")) or _word(_first(node, "convert")) or "1"
        return _Unit(node, symbol, {"Reference": "", **fields}, self._at(_first(node, "at")), orientation,
                     int(_word(_first(node, "unit"), 1, "1")), int(style))  # fmt: skip

    def _add_part(self, units: list[_Unit]) -> None:
        """Make one component of all the units of a part, each drawn at its place."""
        first = units[0]
        # Seen from the first unit, whose orientation is that of the component.
        back = _inverse(first.orientation)
        pins: list[tuple[LibPin, Point]] = []
        graphics: list[Graphic] = []
        for unit in units:
            by = back.apply(unit.position - first.position)

            def moved(point: Point, unit: _Unit = unit, by: Point = by) -> Point:
                return back.apply(unit.orientation.apply(point)) + by

            for pin in unit.symbol.pins(unit.unit, unit.style):
                pins.append((pin, moved(_place((pin.x, pin.y), self._scale))))
            shapes = unit.symbol.graphics(unit.unit, unit.style, self._scale)
            graphics += shapes if unit is first else [_turned(shape, moved) for shape in shapes]
        fields: dict[str, str] = {}
        for unit in units:
            fields |= {key: text for key, text in unit.fields.items() if text or key not in fields}
        model = self._models.of(fields, [pin.number for pin, _ in pins])
        order = model.order if model is not None else []
        numbers, template = _numbering(order, len(pins))
        if model is not None and template:
            template = f"$ref {template} $value $params"
        names = [pin.name if pin.name not in ("", "~") else pin.number for pin, _ in pins]
        symbol = SymbolDef(
            first.symbol.name.rpartition(":")[2] or "symbol",
            model.letter if model is not None else "X",
            tuple(
                Pin(number, name, at, _PIN_TYPES.get(pin.kind, PinType.PASSIVE))
                for number, name, (pin, at) in zip(numbers, names, pins)
            ),
            tuple(graphics),
            kind=SymbolKind.DEVICE if pins else SymbolKind.GRAPHIC,
            description=fields.get("Description", ""),
            category="KiCad",
            spice_template=template,
            models=model.cards if model is not None else {},
            reference_prefix=re.sub(r"[\d?]+$", "", fields["Reference"]) or "U",
        )
        part = Component(
            symbol, fields["Reference"].rstrip("?"), first.position, first.orientation,
            _without_slashes(model.value) if model is not None else fields.get("Value", ""),
            dict(model.params) if model is not None else {},
        )  # fmt: skip
        part.enabled = model is not None
        off = any(_flag(unit.node, "exclude_from_sim") or _flag(unit.node, "dnp") for unit in units)
        if model is None and pins and not off:
            self._left_out.append(fields["Reference"])
        elif off:
            part.enabled = False
        part.attributes |= {key: fields[key] for key in ("Footprint", "Datasheet") if fields.get(key, "~") not in ("", "~")}
        if pins:
            leg = {number: pin.number for number, (pin, _) in zip(numbers, pins)}
            if all(leg.values()):
                part.attributes[PINS] = " ".join(leg[number] for number in sorted(leg))
            absent = any(_flag(unit.node, "dnp") or _word(_first(unit.node, "in_bom"), default="yes") == "no" for unit in units)
            if absent or model is None:  # what cannot be simulated has to be bought all the same
                part.attributes[IN_BOM] = "no" if absent else "yes"
        others = {key: text for key, text in fields.items() if key not in _HIDDEN_FIELDS and not key.startswith("ki_")}
        save_origin(part.attributes, ORIGIN, {
            "lib_id": _word(_first(first.node, "lib_id")), "pins": [pin.number for pin, _ in pins], "fields": others,
            "shown": fields.get("Value", ""), "value": part.value, "params": dict(part.params), "models": _checksum(symbol),
        })  # fmt: skip
        self._parts.add(part)
        if model is not None:
            for message in model.warnings:
                self._result.warn(f"{part.reference}: {message}", part)
        for pin, at in pins:
            if pin.is_hidden and pin.kind == "power_in":  # connected by its name alone
                position = part.to_sheet(at)
                if pin.name.casefold() == "gnd":
                    self._parts.add_ground(position)
                else:
                    self._add_label(self._global(pin.name), position)

    def _add_block(self, node: Node) -> None:
        fields = _fields(node)
        title = fields.get("Sheetname") or fields.get("Sheet name") or "sheet"
        file = fields.get("Sheetfile") or fields.get("Sheet file") or ""
        corner = self._at(_first(node, "at"))
        width, height = (round(value * self._scale) for value in _numbers(_first(node, "size")))
        pins: list[Pin] = []
        for item in _all(node, "pin"):
            if _BUS_RE.search(_word(item)):
                continue
            pins.append(Pin(len(pins) + 1, _name(_word(item)), self._at(_first(item, "at")) - corner))
        graphics = [Graphic(GraphicKind.RECTANGLE, (Point(0, 0), Point(width, height))), _text_at(width // 2, -10, title)]
        for pin in pins:
            inward = 5 * len(pin.name) * (1 if pin.position.x <= 0 else -1 if pin.position.x >= width else 0)
            graphics.append(_text_at(pin.position.x + inward, pin.position.y, pin.name))
        symbol = SymbolDef(title, "", tuple(pins), tuple(graphics), kind=SymbolKind.BLOCK, category="KiCad", reference_prefix="X")
        block = Component(symbol, title, corner)
        path = self._path.parent / file.replace("\\", "/")
        self._parts.add(block)
        if not file or not path.is_file():
            self._result.warn(f"{title}: {file or 'its file'} was not found, so the sheet is not simulated", block)
            block.enabled = False
            return
        block.sheet = self._reader.sheet(path, f"{self._here}/{_word(_first(node, 'uuid'))}")
        grounded = self._reader.grounded[block.sheet]
        for pin in pins:
            if pin.name.casefold() in grounded:
                self._parts.add_ground(corner + pin.position)
        block.symbol = replace(symbol, pins=tuple(pin for pin in pins if pin.name.casefold() not in grounded))
        add_missing_ports(block, self._result.project.sheets[block.sheet], self._result)

    def _add_text(self, node: Node) -> None:
        text = _word(node)
        is_directive = bool(_CARD_RE.search(text))
        if is_directive:
            text = _without_slashes(text)
        if text.strip():
            self._sheet.add_text(text.strip("\n"), self._at(_first(node, "at")), TextKind.DIRECTIVE if is_directive else TextKind.COMMENT)


def _checksum(symbol: SymbolDef) -> int:
    """Return a number that changes when a model does."""
    return zlib.crc32(repr(sorted(symbol.models.items())).encode())


def _text_at(x: int, y: int, text: str) -> Graphic:
    return Graphic(GraphicKind.TEXT, (Point(x, y),), text)


def _inverse(orientation: Orientation) -> Orientation:
    """Return what undoes an orientation. A mirrored one undoes itself."""
    return orientation if orientation.mirrored else Orientation().rotated(-int(orientation.rotation))


def _turned(shape: Graphic, moved: Callable[[Point], Point]) -> Graphic:
    points = tuple(moved(point) for point in shape.points)
    if shape.kind is GraphicKind.ARC:
        points = (*Rect.around(points[:2]).corners(), *points[2:])
    return replace(shape, points=points)


def _numbering(order: Sequence[int], count: int) -> tuple[list[int], str]:
    """Return a number for each pin, and the nodes of a template if one is needed.

    Args:
        order: For each node of the element, the index of its pin.
        count: How many pins there are.
    """
    if sorted(order) == list(range(count)):
        numbers = [0] * count
        for number, index in enumerate(order, start=1):
            numbers[index] = number
        return numbers, ""
    return list(range(1, count + 1)), " ".join(f"$n{index + 1}" for index in order)


def read_project(path: Path) -> ImportResult:
    """Read a schematic with its sheets and models.

    Raises:
        ParseError: if the file is not a valid schematic.
    """
    return _Reader().read(path)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

_NAMESPACE = uuid.UUID("5a1c3c0e-3f0b-4d1c-9a57-0b7d8f6f5e21")
_FONT = "(effects (font (size 1.27 1.27)){})"
_HIDE = _FONT.format(" (hide yes)")


def _mm(value: int) -> str:
    return f"{value * _MM:.4f}".rstrip("0").rstrip(".") if value else "0"


def _at_text(point: Point, angle: int = 0) -> str:
    return f"(at {_mm(point.x)} {_mm(point.y)} {angle})"


@dataclass
class _Out:
    """The parts of a file."""

    symbols: dict[str, str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)


class _Writer:
    """Writes a schematic per sheet."""

    def __init__(self, project: Project, name: str) -> None:
        self.result = ExportResult()
        self._project = project
        self._names = SheetNames(project, name)
        self._title = Path(name).stem
        self._paths: dict[str, list[str]] = defaultdict(list)
        self._references: dict[tuple[str, str], str] = {}  # path and component
        self._taken: set[str] = set()
        self._cards: list[str] = []
        self._library: list[str] = []

    def _uuid(self, *what: str) -> str:
        """Return an identifier that is the same each time the project is written."""
        return str(uuid.uuid5(_NAMESPACE, "/".join((self._title, *what))))

    def write(self) -> ExportResult:
        """Write the top level and all sheets below it."""
        self._find_paths(self._project.root, f"/{self._uuid('sheet', self._project.root)}", ())
        files = dict(self._names.used())
        for name, stem in reversed(files.items()):  # the top level last, since it gets all models
            self.result.files[f"{stem}.kicad_sch"] = self._sheet(self._project.sheets[name]).encode("utf-8")
        self.result.files = dict(reversed(self.result.files.items()))
        if self._library:
            self.result.files[self._library_name] = "\n".join(self._library).encode("utf-8")
        bundle_includes(self._project, self.result)
        return self.result

    @property
    def _library_name(self) -> str:
        return f"{self._title}_models.lib"

    def _find_paths(self, name: str, path: str, above: tuple[str, ...]) -> None:
        """Note every place where a sheet is used, and name the parts for it."""
        if name in above or name not in self._project.sheets:
            return
        self._paths[name].append(path)
        parts = self._project.sheets[name].components.values()
        # Those that can keep their names come first.
        for part in sorted(parts, key=lambda part: self._reference(part) != part.reference):
            wanted = reference = self._reference(part)
            stem = wanted.rstrip("0123456789")
            number = 0
            while reference.casefold() in self._taken:  # a sheet that is used twice
                number += 100
                reference = f"{stem}{number + int(wanted[len(stem):])}"
            self._taken.add(reference.casefold())
            self._references[path, part.id] = reference
        for part in parts:
            if part.symbol.kind is SymbolKind.BLOCK:
                self._find_paths(part.sheet, f"{path}/{part_uuid(part)}", (*above, name))

    @staticmethod
    def _reference(part: Component) -> str:
        if part.symbol.kind is SymbolKind.GROUND:
            return "#PWR01"
        return part.reference if re.search(r"\d$", part.reference) else f"{part.reference}1"

    def _new_names(self, sheet: Schematic) -> dict[str, str]:
        """Return the new names of the parts that cannot keep theirs, by the old ones."""
        path = self._paths[sheet.name][0]
        names = {part.reference.casefold(): self._references[path, part.id] for part in sheet.components.values() if part.symbol.prefix}
        return {old: new for old, new in names.items() if old != new.casefold()}

    def _sheet(self, sheet: Schematic) -> str:
        out = _Out()
        names = self._new_names(sheet)
        ours: list[Component] = []
        for part in sheet.components.values():
            if part.symbol.kind is SymbolKind.BLOCK:
                self._add_block(part, sheet, out)
            elif part.symbol.kind is SymbolKind.GROUND or is_simulated(part.symbol):
                if names and (value := _renamed_value(part, names)) != part.value:
                    part = replace(part, value=value)
                if self._add_part(part, sheet, out):
                    ours.append(part)
            else:
                self.result.warn(f"{part.reference}: KiCad has nothing like it, so it is left out")
        for start, end, wire_id in wire_pieces(sheet):
            out.lines.append(
                f"(wire (pts (xy {_mm(start.x)} {_mm(start.y)}) (xy {_mm(end.x)} {_mm(end.y)}))"
                f" (stroke (width 0) (type default)) (uuid \"{self._uuid(wire_id, str(start))}\"))"
            )
        for dot in sheet.junctions():
            out.lines.append(f"(junction (at {_mm(dot.x)} {_mm(dot.y)}) (diameter 0) (color 0 0 0 0) (uuid \"{self._uuid(sheet.name, str(dot))}\"))")
        used = self._used_names(sheet)
        for label in sheet.labels.values():
            name = f"$G_{label.name}" if label.name.casefold() in used else label.name
            self._add_label(name, label.position, label.port, label.id, out)
        for text in sheet.texts.values():
            wording = text.text if text.kind is TextKind.COMMENT else _renamed(text.text, names)
            self._add_text(wording, text.position, text.id, text.kind, out)
        self._cards += [card for card in used_model_cards(self._project, ours) if card not in self._cards]
        if sheet.name == self._project.root and self._cards:
            box = sheet.bounds() or Rect(0, 0, 0, 0)
            self._add_text("\n".join(self._cards), Point(box.left, box.bottom + 40), "models", TextKind.DIRECTIVE, out)
        page = self._paths[sheet.name][0]
        ident = page.rpartition("/")[2] if sheet.name == self._project.root else self._uuid("sheet", sheet.name)
        lines = [
            f'(kicad_sch (version {_VERSION}) (generator "opensimeda") (generator_version "1.0")',
            f'(uuid "{ident}")', f'(paper "{self._paper(sheet)}")',
            "(lib_symbols", *out.symbols.values(), ")", *out.lines,
        ]  # fmt: skip
        if sheet.name == self._project.root:
            lines.append('(sheet_instances (path "/" (page "1")))')
        return "\n".join([*lines, "(embedded_fonts no))"]) + "\n"

    def _used_names(self, sheet: Schematic) -> set[str]:
        """Return the nets that formulas use. Only global ones have the same name in KiCad."""
        texts = [*sheet.directives(), *(part.value for part in sheet.components.values())]
        names = {name.strip().casefold() for text in texts for match in _VOLTAGE_RE.finditer(text) for name in match[1].split(",")}
        if sheet.name == self._project.root:
            return names
        if used := sorted(names & {label.name.casefold() for label in sheet.labels.values()}):
            self.result.warn(f"sheet {sheet.name}: KiCad has another name for {', '.join(used)}, so check the formulas")
        return set()

    @staticmethod
    def _paper(sheet: Schematic) -> str:
        box = sheet.bounds() or Rect(0, 0, 0, 0)
        reach = max(box.right / 297, box.bottom / 210) * _MM
        return "A4" if reach <= 1 else "A3" if reach <= 1.41 else "A2" if reach <= 2 else "A1" if reach <= 2.83 else "A0"

    def _add_label(self, name: str, at: Point, port: PortDirection | None, key: str, out: _Out) -> None:
        kind, shape = "label", ""
        if name[:3].casefold() == "$g_":
            kind, name, shape = "global_label", name[3:], "(shape bidirectional) "
        elif port is not None:
            shapes = {PortDirection.INPUT: "input", PortDirection.OUTPUT: "output"}
            kind, shape = "hierarchical_label", f"(shape {shapes.get(port, 'bidirectional')}) "
        elif name.casefold() in ("0", "gnd"):
            kind, name, shape = "global_label", "GND", "(shape passive) "
        out.lines.append(f"({kind} {_quote(name)} {shape}{_at_text(at)} {_FONT.format(' (justify left bottom)')} (uuid \"{self._uuid(key)}\"))")

    def _add_text(self, text: str, at: Point, key: str, kind: TextKind, out: _Out) -> None:
        if kind is TextKind.COMMENT and _CARD_RE.search(text):
            text = "\n".join(f"* {line}" for line in text.splitlines())
        out.lines.append(
            f"(text {_quote(text)} (exclude_from_sim no) {_at_text(at)} {_FONT.format(' (justify left top)')} (uuid \"{self._uuid(key)}\"))"
        )

    # -- parts -------------------------------------------------------------- #

    def _add_part(self, part: Component, sheet: Schematic, out: _Out) -> bool:
        """Add a part, and tell whether its models must be in a text on the schematic."""
        is_ground = part.symbol.kind is SymbolKind.GROUND
        origin = load_origin(part.attributes, ORIGIN)
        numbers = [str(number) for number in origin.get("pins", ())]
        if len(numbers) != len(part.symbol.pins):
            numbers = [str(pin.number) for pin in part.symbol.pins]
            if (legs := legs_of(part)) is not None and not attribute(part, CHIP) and len(set(legs)) == len(legs):
                known = dict(zip((pin.number for pin in part.symbol.ordered_pins), legs, strict=True))
                numbers = [known[pin.number] for pin in part.symbol.pins]
        real = "yes" if is_ground or is_physical(part) else "no"
        lib_id = str(origin.get("lib_id") or f"OpenSimEDA:{'GND' if is_ground else part.symbol.name}")
        fields = {"Footprint": part.attributes.get("Footprint", ""), "Datasheet": part.attributes.get("Datasheet", ""),
                  "Description": part.symbol.description}  # fmt: skip
        value = "GND" if is_ground else part.value or part.symbol.name
        state = (part.value, part.params, _checksum(part.symbol))
        is_original = "fields" in origin and state == (origin.get("value"), origin.get("params"), origin.get("models"))
        if is_original:
            fields |= {str(key): str(text) for key, text in origin["fields"].items()}
            value = str(origin.get("shown", value))
            library = next((key for key in ("Sim.Library", "Spice_Lib_File") if fields.get(key)), "")
            if library and "${" not in fields[library] and part.symbol.models:
                fields[library] = self._library_name
                self._library += [card for card in part.symbol.models.values() if card not in self._library]
        elif not is_ground:
            fields |= self._simulation(part, numbers)
            fields |= {key: text for key, text in part.attributes.items() if not key.startswith("_") and key not in (*fields, PINS, IN_BOM)}
            value = native_value(part) or value
        key = self._define(part.symbol, lib_id, numbers, is_ground, out)
        turns = turns_before_mirror(part.orientation)
        angle = -turns % 4 * 90
        mirror = " (mirror y)" if part.orientation.mirrored else ""
        box = part.bounds()
        beside = Point(box.right + 5, part.position.y)
        name = f" (lib_name {_quote(key)})" if key != lib_id else ""
        lines = [
            f"(symbol{name} (lib_id {_quote(lib_id)}) {_at_text(part.position, angle)}{mirror} (unit 1)",
            f"(exclude_from_sim {'no' if part.enabled else 'yes'}) (in_bom {real}) (on_board {real}) (dnp no)",
            f'(uuid "{part_uuid(part)}")',
            f'(property "Reference" {_quote(self._reference(part))} {_at_text(beside - Point(0, 8))} '
            + (_HIDE if is_ground else _FONT.format(" (justify left)")) + ")",
            f'(property "Value" {_quote(value)} {_at_text(beside + Point(0, 8))} {_FONT.format(" (justify left)")})',
        ]  # fmt: skip
        lines += [f"(property {_quote(name)} {_quote(text)} {_at_text(part.position)} {_HIDE})" for name, text in fields.items()]
        lines += [f'(pin {_quote(number)} (uuid "{self._uuid(part.id, number)}"))' for number in dict.fromkeys(numbers)]
        lines.append(f"(instances (project {_quote(self._title)}")
        for path in self._paths[sheet.name]:
            lines.append(f'(path "{path}" (reference {_quote(self._references[path, part.id])}) (unit 1))')
        out.lines.append(" ".join(lines) + ")))")
        return not is_original

    def _simulation(self, part: Component, numbers: Sequence[str]) -> dict[str, str]:
        """Return the fields that tell KiCad how to simulate a part."""
        symbol, params = part.symbol, " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
        order = sorted(range(len(symbol.pins)), key=lambda index: symbol.pins[index].number)
        if native_value(part):
            return {}  # KiCad knows from the reference and the value
        nodes = [numbers[index] for index in order]
        letter, model = symbol.prefix.upper(), f"{part.value} {params}".strip()
        if symbol.spice_template == FET_TEMPLATE:
            nodes.append(nodes[2])
        elif symbol.spice_template:
            model, text = expand_to_subcircuit(part, self.result)
            letter = "X"
            self._cards.append(text)
        return {
            "Sim.Device": "SPICE",
            "Sim.Params": f'type="{letter}" model="{field_text(model)}" lib=""',
            "Sim.Pins": " ".join(f"{number}={index}" for index, number in enumerate(nodes, start=1)),
        }

    def _define(self, symbol: SymbolDef, lib_id: str, numbers: Sequence[str], is_power: bool, out: _Out) -> str:
        """Add a symbol to the file unless it is there, and return its name."""
        key, count = lib_id, 1
        while True:
            text = _symbol_text(symbol, key, numbers, is_power)
            if out.symbols.setdefault(key, text) == text:
                return key
            count += 1
            key = f"{lib_id.rpartition(':')[2]}_{count}"

    def _add_block(self, part: Component, sheet: Schematic, out: _Out) -> None:
        if not part.sheet or part.sheet not in self._project.sheets:
            self.result.warn(f"{part.reference}: the sheet of the block is missing, so it is left out")
            return
        if part.params:
            self.result.warn(f"{part.reference}: KiCad cannot pass parameters to a sheet")
        pins = list(part.pin_positions())
        box = Rect.around([at for _, at in pins] or [part.position])
        body = part.bounds()
        left, right, top, bottom = box.left, box.right, min(box.top, body.top), max(box.bottom, body.bottom)
        if right - left < 40:  # pins on one side only
            left, right = (left, body.right) if part.symbol.bounds().right > abs(part.symbol.bounds().left) else (body.left, right)
        shapes = {PortDirection.INPUT: "input", PortDirection.OUTPUT: "output"}
        ports = {label.name.casefold(): label.port for label in self._project.sheets[part.sheet].ports()}
        lines = [
            f"(sheet (at {_mm(left)} {_mm(top)}) (size {_mm(right - left)} {_mm(bottom - top)})",
            f"(exclude_from_sim {'no' if part.enabled else 'yes'}) (in_bom yes) (on_board yes) (dnp no)",
            "(stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0.0000))",
            f'(uuid "{part_uuid(part)}")',
            f'(property "Sheetname" {_quote(part.reference)} {_at_text(Point(left, top - 5))} {_FONT.format(" (justify left bottom)")})',
            f'(property "Sheetfile" {_quote(self._names[part.sheet] + ".kicad_sch")} {_at_text(Point(left, bottom + 5))} '
            f'{_FONT.format(" (justify left top)")})',
        ]
        for pin, at in pins:
            angle = 180 if at.x == left else 0 if at.x == right else 90 if at.y == top else 270
            port = ports.get(pin.name.casefold())
            shape = shapes.get(port, "bidirectional") if port is not None else "bidirectional"
            lines.append(f'(pin {_quote(pin.name)} {shape} {_at_text(at, angle)} (uuid "{self._uuid(part.id, pin.name)}") {_FONT.format("")})')
        lines.append(f"(instances (project {_quote(self._title)}")
        for path in self._paths[sheet.name]:
            lines.append(f'(path "{path}" (page "{len(out.lines) + 2}"))')
        out.lines.append(" ".join(lines) + ")))")


def _renamed(text: str, names: Mapping[str, str]) -> str:
    """Use new names of parts in directives and formulas, where it is clear that a part is meant."""

    def new(match: re.Match[str]) -> str:
        return f"{match[1]}{names.get(match[2].casefold(), match[2])}"

    if not names:
        return text
    text = re.sub(r"(\bI[a-z]{0,2}\(\s*)([^\s(),]+)(?=\s*\))", new, text, flags=re.IGNORECASE)
    text = re.sub(r"(^\s*\.(?:noise|tf)\s+[VI]\s*\([^)]*\)\s+)(\S+)", new, text, flags=re.IGNORECASE | re.MULTILINE)
    # A sweep has a source and three figures, up to two times.
    text = re.sub(r"(^\s*\.dc\s+)(\S+)", new, text, flags=re.IGNORECASE | re.MULTILINE)
    return re.sub(r"(^\s*\.dc(?:\s+\S+){4}\s+)(\S+)", new, text, flags=re.IGNORECASE | re.MULTILINE)


def _renamed_value(part: Component, names: Mapping[str, str]) -> str:
    value = _renamed(part.value, names)
    if part.symbol.prefix.upper() in ("F", "H"):  # these name the source that they measure
        value = re.sub(r"^\s*\S+", lambda match: names.get(match[0].strip().casefold(), match[0]), value)
    return value


def part_uuid(part: Component) -> str:
    """Return the identifier of a part in KiCad."""
    return str(uuid.UUID(part.id)) if re.fullmatch(r"[0-9a-f]{32}", part.id) else str(uuid.uuid5(_NAMESPACE, part.id))


_KICAD_TYPES = {PinType.INPUT: "input", PinType.OUTPUT: "output", PinType.BIDIRECTIONAL: "bidirectional", PinType.POWER: "power_in"}
_STROKE = "(stroke (width 0.2) (type default))"


def _symbol_text(symbol: SymbolDef, name: str, numbers: Sequence[str], is_power: bool) -> str:
    """Return a symbol for the library in the file."""

    def xy(point: Point) -> str:
        return f"{_mm(point.x)} {_mm(-point.y)}"

    short = name.rpartition(":")[2]
    body = []
    for item in symbol.graphics:
        fill = f"(fill (type {'outline' if item.filled else 'none'}))"
        points = item.points
        if item.kind is GraphicKind.POLYLINE:
            body.append(f"(polyline (pts {' '.join(f'(xy {xy(point)})' for point in points)}) {_STROKE} {fill})")
        elif item.kind is GraphicKind.RECTANGLE:
            body.append(f"(rectangle (start {xy(points[0])}) (end {xy(points[1])}) {_STROKE} {fill})")
        elif item.kind is GraphicKind.TEXT:
            body.append(f"(text {_quote(item.text)} (at {xy(points[0])} 0) {_FONT.format('')})")
        else:
            body.append(_round_text(item, fill))
    pins = []
    for pin, number in zip(symbol.pins, numbers):
        kind = "power_in" if is_power else _KICAD_TYPES.get(pin.type, "passive")
        pins.append(
            f"(pin {kind} line (at {xy(pin.position)} 0) (length 0) (name {_quote(pin.name)} {_FONT.format('')})"
            f" (number {_quote(number)} {_FONT.format('')}))"
        )
    prefix = "#PWR" if is_power else symbol.auto_reference_prefix
    return "\n".join([
        f"(symbol {_quote(name)}{' (power)' if is_power else ''} (pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))",
        "(exclude_from_sim no) (in_bom yes) (on_board yes)",
        f'(property "Reference" {_quote(prefix)} (at 0 0 0) {_HIDE})',
        f'(property "Value" {_quote("GND" if is_power else symbol.name)} (at 0 0 0) {_HIDE})',
        f'(property "Footprint" "" (at 0 0 0) {_HIDE})', f'(property "Datasheet" "" (at 0 0 0) {_HIDE})',
        f"(symbol {_quote(short + '_0_1')}", *body, f") (symbol {_quote(short + '_1_1')}", *pins, ") (embedded_fonts no))",
    ])  # fmt: skip


def _round_text(item: Graphic, fill: str) -> str:
    """Return an ellipse, which must be a circle in KiCad, or an arc."""
    box = Rect.around(item.points[:2])
    x, y = (box.left + box.right) / 2, (box.top + box.bottom) / 2
    reach_x, reach_y = box.width / 2, box.height / 2

    def spot(angle: float) -> str:
        return f"{(x + reach_x * math.cos(angle)) * _MM:.4f} {-(y - reach_y * math.sin(angle)) * _MM:.4f}"

    if item.kind is GraphicKind.ELLIPSE:
        if box.width == box.height:
            return f"(circle (center {x * _MM:.4f} {-y * _MM:.4f}) (radius {reach_x * _MM:.4f}) {_STROKE} {fill})"
        points = " ".join(f"(xy {spot(step * math.pi / 12)})" for step in range(25))
        return f"(polyline (pts {points}) {_STROKE} {fill})"
    start, end = (math.atan2((y - point.y) / (reach_y or 1), (point.x - x) / (reach_x or 1)) for point in item.points[2:4])
    end += 2 * math.pi if end <= start else 0
    return f"(arc (start {spot(start)}) (mid {spot((start + end) / 2)}) (end {spot(end)}) {_STROKE} {fill})"


def export_project(project: Project, name: str) -> ExportResult:
    """Return the files of a project; ``name`` is that of the main ``.kicad_sch``."""
    return _Writer(project, name).write()
