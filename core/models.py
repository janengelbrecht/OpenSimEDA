"""Core data models: geometry, symbols, components, wires, schematics and netlists.

This module has no Qt dependency, so it can be used by parsers, scripts and
headless tests alike.

Conventions
-----------
* Coordinates are integers and the y axis points *down*, as on screen.
* Net names, junction dots and connectivity are always *derived* from the
  drawing and never stored, so they cannot get out of step with it.
* SPICE is case-insensitive; names are compared with :meth:`str.casefold`.
"""

from __future__ import annotations

import json
import math
import os
import re
import uuid
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, IntEnum
from itertools import accumulate
from pathlib import Path
from string import Template
from typing import Any, NamedTuple

from core.dialect import translate
from core.sealed import BEHAVIOR as LOCKED, LOCK_MARK, circuit_of, concealed, element_name
from core.spice_text import renamed_model, self_contained

GRID = 10
"""Default schematic grid pitch in drawing units."""

FORMAT_NAME = "opensimeda-project"
FORMAT_VERSION = 1

GROUND_NET = "0"
_GROUND_NAMES = frozenset({"0", "gnd"})


# --------------------------------------------------------------------------- #
# Errors and diagnostics
# --------------------------------------------------------------------------- #


class ModelError(Exception):
    """Base class for all errors raised by the data model."""


class SchematicError(ModelError):
    """An edit would leave the schematic in an inconsistent state."""


class NetlistError(ModelError):
    """The schematic cannot be translated into a valid SPICE netlist."""


class ProjectFormatError(ModelError):
    """A project file or dictionary is malformed."""


class Severity(str, Enum):
    """Importance of a :class:`Diagnostic`."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class FixKind(str, Enum):
    """What a :class:`Fix` does. ``text`` is what it needs to know."""

    GROUND = "ground"  # a ground symbol at the pin
    SHUNT = "shunt"  # a resistor from the pin to ground; text: its value
    OPEN = "open"  # a label that marks the pin as open; text: the label
    PARAMETER = "parameter"  # a parameter of the component; text: name=value
    VALUE = "value"  # a new value; text: the value
    DIRECTIVE = "directive"  # a directive on the sheet; text: the directive


@dataclass(frozen=True, slots=True)
class Fix:
    """A correction that can be made with one click; see :mod:`core.fixes`."""

    kind: FixKind
    title: str
    sheet: str = ""
    component_id: str = ""
    pin: int = 0
    text: str = ""


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A non-fatal finding that the UI can list and locate on the canvas.

    ``topic`` is a key of :data:`core.advisor.TOPICS`, where it is explained.
    ``nets`` are names of nets on ``sheet``, which is the top level if empty.
    """

    severity: Severity
    message: str
    component_id: str | None = None
    position: Point | None = None
    topic: str = ""
    fixes: tuple[Fix, ...] = ()
    sheet: str = ""
    nets: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# SPICE numbers
# --------------------------------------------------------------------------- #

_SI_SCALE: dict[str, float] = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "mil": 25.4e-6,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
}
_NUMBER_RE = re.compile(
    r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(meg|mil|[tgkmunpfa])?([a-z%]*)\s*",
    re.IGNORECASE,
)
_FORMAT_STEPS: tuple[tuple[int, str], ...] = (
    (12, "T"),
    (9, "G"),
    (6, "Meg"),
    (3, "k"),
    (0, ""),
    (-3, "m"),
    (-6, "u"),
    (-9, "n"),
    (-12, "p"),
    (-15, "f"),
)


def to_spice_ascii(text: str) -> str:
    """Replace the micro and ohm signs, which SPICE does not understand."""
    return text.replace("\u00b5", "u").replace("\u03bc", "u").replace("\u2126", "Ohm").replace("\u03a9", "Ohm")


def parse_spice_value(text: str) -> float:
    """Convert a SPICE number such as ``4.7k``, ``10Meg`` or ``100nF`` to float.

    As in SPICE, suffixes are case-insensitive: ``m`` is milli, ``meg`` is mega
    and ``1F`` is one *femto*. Trailing unit letters are ignored.

    Raises:
        ValueError: if ``text`` is not a plain number, e.g. an expression or
            RKM notation such as ``4k7`` (which ngspice would misread as 4k).
    """
    match = _NUMBER_RE.fullmatch(to_spice_ascii(text))
    if match is None:
        raise ValueError(f"not a SPICE number: {text!r}")
    suffix = (match.group(2) or "").lower()
    return float(match.group(1)) * _SI_SCALE.get(suffix, 1.0)


def format_spice_value(value: float, digits: int = 6) -> str:
    """Format ``value`` with an SI suffix that SPICE reads back correctly."""
    if not math.isfinite(value):
        raise ValueError(f"cannot format non-finite value: {value!r}")
    if value == 0:
        return "0"
    # Round first, so that 999.9999999 becomes 1k rather than 1000.
    # In decimal: as a binary number, 1e-6 is a little less than that.
    rounded = Decimal(f"{value:.{digits}g}")
    exponent = rounded.adjusted()
    for power, suffix in _FORMAT_STEPS:
        if exponent >= power and exponent < power + 3:
            mantissa = float(rounded.scaleb(-power))
            return f"{mantissa:.{max(digits, 3)}g}{suffix}"
    return f"{float(rounded):.{digits}g}"


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True, order=True)
class Point:
    """An integer drawing coordinate. Ordering is by x, then y."""

    x: int
    y: int

    def __add__(self, other: Point) -> Point:
        return Point(self.x + other.x, self.y + other.y)

    def __sub__(self, other: Point) -> Point:
        return Point(self.x - other.x, self.y - other.y)

    def snapped(self, grid: int = GRID) -> Point:
        """Return the nearest grid point; halves round towards +infinity."""
        if grid <= 0:
            raise ValueError("grid must be positive")
        return Point((2 * self.x + grid) // (2 * grid) * grid, (2 * self.y + grid) // (2 * grid) * grid)

    def manhattan(self, other: Point) -> int:
        """Return the length of an orthogonal path to ``other``."""
        return abs(self.x - other.x) + abs(self.y - other.y)


@dataclass(frozen=True, slots=True)
class Rect:
    """An axis-aligned rectangle with inclusive edges."""

    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def around(cls, points: Iterable[Point]) -> Rect:
        """Return the smallest rectangle containing all ``points``."""
        items = list(points)
        if not items:
            raise ValueError("at least one point is required")
        xs = [p.x for p in items]
        ys = [p.y for p in items]
        return cls(min(xs), min(ys), max(xs), max(ys))

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def corners(self) -> tuple[Point, Point]:
        """Return the top-left and bottom-right corners."""
        return Point(self.left, self.top), Point(self.right, self.bottom)

    def contains(self, point: Point) -> bool:
        return self.left <= point.x <= self.right and self.top <= point.y <= self.bottom

    def intersects(self, other: Rect) -> bool:
        return (
            self.left <= other.right
            and other.left <= self.right
            and self.top <= other.bottom
            and other.top <= self.bottom
        )

    def united(self, other: Rect) -> Rect:
        return Rect.around((*self.corners(), *other.corners()))

    def expanded(self, margin: int) -> Rect:
        return Rect(self.left - margin, self.top - margin, self.right + margin, self.bottom + margin)


class Rotation(IntEnum):
    """Clockwise rotation (on screen) in quarter turns."""

    R0 = 0
    R90 = 1
    R180 = 2
    R270 = 3

    @property
    def degrees(self) -> int:
        return int(self) * 90


@dataclass(frozen=True, slots=True)
class Orientation:
    """Mirror (x -> -x) followed by a clockwise rotation.

    LTspice and QSPICE do it in the opposite order; see :mod:`io_parsers`.
    """

    rotation: Rotation = Rotation.R0
    mirrored: bool = False

    def apply(self, point: Point) -> Point:
        """Transform a symbol-local point."""
        x = -point.x if self.mirrored else point.x
        y = point.y
        for _ in range(int(self.rotation)):
            x, y = -y, x
        return Point(x, y)

    def rotated(self, quarter_turns: int = 1) -> Orientation:
        """Return this orientation turned further clockwise."""
        return Orientation(Rotation((int(self.rotation) + quarter_turns) % 4), self.mirrored)

    def flipped_horizontally(self) -> Orientation:
        """Return this orientation flipped left/right as seen on screen."""
        return Orientation(Rotation(-int(self.rotation) % 4), not self.mirrored)

    def flipped_vertically(self) -> Orientation:
        """Return this orientation flipped up/down as seen on screen."""
        return self.flipped_horizontally().rotated(2)


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #


class PinType(str, Enum):
    """Electrical type of a pin."""

    PASSIVE = "passive"
    INPUT = "input"
    OUTPUT = "output"
    BIDIRECTIONAL = "bidirectional"
    POWER = "power"


@dataclass(frozen=True, slots=True)
class Pin:
    """A connection point of a symbol.

    ``number`` is the 1-based position of the pin in the SPICE node list.
    """

    number: int
    name: str
    position: Point
    type: PinType = PinType.PASSIVE


class PinRef(NamedTuple):
    """Identifies one pin of one placed component."""

    component_id: str
    pin_number: int


class GraphicKind(str, Enum):
    """Shape of a :class:`Graphic`; the comments give the meaning of its points."""

    POLYLINE = "polyline"  # two or more vertices
    RECTANGLE = "rectangle"  # two opposite corners
    ELLIPSE = "ellipse"  # two opposite corners of the bounding box
    ARC = "arc"  # bounding box corners, start, end; drawn counter-clockwise
    TEXT = "text"  # anchor


_MIN_POINTS = {
    GraphicKind.POLYLINE: 2,
    GraphicKind.RECTANGLE: 2,
    GraphicKind.ELLIPSE: 2,
    GraphicKind.ARC: 4,
    GraphicKind.TEXT: 1,
}


@dataclass(frozen=True, slots=True)
class Graphic:
    """One drawing primitive of a symbol."""

    kind: GraphicKind
    points: tuple[Point, ...]
    text: str = ""
    filled: bool = False

    def __post_init__(self) -> None:
        count, needed = len(self.points), _MIN_POINTS[self.kind]
        if count < needed or (count > needed and self.kind is not GraphicKind.POLYLINE):
            raise ValueError(f"{self.kind.value} cannot be drawn from {count} point(s)")

    def extent(self) -> tuple[Point, ...]:
        """Return the points that determine the bounding box."""
        return self.points[:2] if self.kind is GraphicKind.ARC else self.points


class SymbolKind(str, Enum):
    """How a symbol takes part in the netlist."""

    DEVICE = "device"  # an ordinary SPICE element or subcircuit call
    GROUND = "ground"  # ties its pins to node 0
    BLOCK = "block"  # hierarchical instance of another sheet
    INSTRUMENT = "instrument"  # emitted only if it has a SPICE template
    GRAPHIC = "graphic"  # never emitted


@dataclass(frozen=True)
class SymbolDef:
    """The shared definition behind every placed :class:`Component`.

    Attributes:
        name: Unique library name.
        prefix: SPICE element letter, e.g. ``R`` or ``X``.
        spice_template: Optional :class:`string.Template` for elements that do
            not follow ``name nodes value params``. Placeholders: ``$ref``,
            ``$value``, ``$params``, ``$nodes``, ``$n1``... for pin nets and
            ``$p_<name>`` for a single parameter.
        reference_prefix: Prefix for automatic references, e.g. ``LED``;
            defaults to ``prefix``.
        models: ``.model`` lines by model name; those that are used but not
            defined by the user are added to the netlist.
        behavior: What the part does beyond SPICE, e.g. ``switch``; see
            :mod:`core.interactive`.
    """

    name: str
    prefix: str = ""
    pins: tuple[Pin, ...] = ()
    graphics: tuple[Graphic, ...] = ()
    kind: SymbolKind = SymbolKind.DEVICE
    description: str = ""
    category: str = ""
    default_value: str = ""
    default_params: Mapping[str, str] = field(default_factory=dict)
    spice_template: str = ""
    reference_prefix: str = ""
    models: Mapping[str, str] = field(default_factory=dict)
    behavior: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a symbol needs a name")
        numbers = [pin.number for pin in self.pins]
        if len(set(numbers)) != len(numbers):
            raise ValueError(f"symbol {self.name!r} has duplicate pin numbers")
        if self.prefix and not (len(self.prefix) == 1 and self.prefix.isalpha()):
            raise ValueError(f"symbol {self.name!r}: SPICE prefix must be a single letter")

    @property
    def ordered_pins(self) -> tuple[Pin, ...]:
        """Pins in SPICE node order."""
        return tuple(sorted(self.pins, key=lambda pin: pin.number))

    @property
    def auto_reference_prefix(self) -> str:
        return self.reference_prefix or self.prefix or "U"

    def pin(self, number: int) -> Pin:
        """Return the pin with this number, or raise :class:`KeyError`."""
        for pin in self.pins:
            if pin.number == number:
                return pin
        raise KeyError(f"symbol {self.name!r} has no pin {number}")

    def bounds(self) -> Rect:
        """Return the local bounding box of graphics and pins."""
        points = [pin.position for pin in self.pins]
        for graphic in self.graphics:
            points.extend(graphic.extent())
        return Rect.around(points or [Point(0, 0)])


# --------------------------------------------------------------------------- #
# Placed items
# --------------------------------------------------------------------------- #


def new_id() -> str:
    """Return a new unique item id."""
    return uuid.uuid4().hex


@dataclass(slots=True)
class Component:
    """A symbol placed on a sheet.

    Attributes:
        value: Value or model name, emitted after the nodes.
        params: Instance parameters, emitted as ``name=value`` (or just
            ``name`` when the value is empty, e.g. ``OFF``).
        attributes: Metadata that is never emitted, e.g. ``tolerance``. Names
            that start with ``_`` are for the program itself, and hidden.
        sheet: Name of the child sheet, for hierarchical blocks.
        enabled: Disabled components stay on the drawing but are not simulated.
    """

    symbol: SymbolDef
    reference: str
    position: Point = Point(0, 0)
    orientation: Orientation = Orientation()
    value: str = ""
    params: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, str] = field(default_factory=dict)
    sheet: str = ""
    enabled: bool = True
    id: str = field(default_factory=new_id)

    @classmethod
    def create(
        cls,
        symbol: SymbolDef,
        reference: str,
        position: Point = Point(0, 0),
        orientation: Orientation = Orientation(),
        value: str | None = None,
    ) -> Component:
        """Create a component that starts from the symbol's default values."""
        return cls(
            symbol=symbol,
            reference=reference,
            position=position,
            orientation=orientation,
            value=symbol.default_value if value is None else value,
            params=dict(symbol.default_params),
        )

    def to_sheet(self, local: Point) -> Point:
        """Transform a symbol-local point to sheet coordinates."""
        return self.orientation.apply(local) + self.position

    def pin_position(self, number: int) -> Point:
        """Return the sheet position of a pin."""
        return self.to_sheet(self.symbol.pin(number).position)

    def pin_positions(self) -> Iterator[tuple[Pin, Point]]:
        """Yield every pin with its sheet position, in SPICE order."""
        for pin in self.symbol.ordered_pins:
            yield pin, self.to_sheet(pin.position)

    def bounds(self) -> Rect:
        """Return the bounding box in sheet coordinates."""
        return Rect.around(self.to_sheet(corner) for corner in self.symbol.bounds().corners())


_BUS_RE = re.compile(r"(.+?)\[(\d+)(?:\.\.|:)(\d+)\]$")
_LARGEST_BUS = 1024


def bus_members(name: str) -> list[str]:
    """Return the nets of a bus: ``D[0..2]`` has ``D0``, ``D1`` and ``D2``. Empty if it is no name of a bus."""
    match = _BUS_RE.match(name.strip())
    if match is None:
        return []
    first, last = int(match.group(2)), int(match.group(3))
    step = 1 if last >= first else -1
    if abs(last - first) >= _LARGEST_BUS:
        return []
    return [f"{match.group(1)}{index}" for index in range(first, last + step, step)]


@dataclass(slots=True)
class Wire:
    """A straight wire segment. Diagonals are legal, since LTspice has them.

    A bus stands for many nets. It connects to nothing but other buses; the
    wires that branch off it are named with labels: ``DATA3`` is a member of the
    bus that has the label ``DATA[0..7]``.
    """

    start: Point
    end: Point
    id: str = field(default_factory=new_id)
    is_bus: bool = False

    @property
    def is_degenerate(self) -> bool:
        return self.start == self.end

    @property
    def is_horizontal(self) -> bool:
        return self.start.y == self.end.y

    @property
    def is_vertical(self) -> bool:
        return self.start.x == self.end.x

    def direction(self) -> Point:
        """Return the primitive lattice step from start to end."""
        delta = self.end - self.start
        divisor = math.gcd(delta.x, delta.y) or 1
        return Point(delta.x // divisor, delta.y // divisor)

    def contains(self, point: Point) -> bool:
        """Return whether ``point`` lies exactly on the segment, ends included."""
        d, p = self.end - self.start, point - self.start
        return d.x * p.y == d.y * p.x and Rect.around((self.start, self.end)).contains(point)

    def has_interior(self, point: Point) -> bool:
        """Return whether ``point`` lies on the segment but is not an end."""
        return point != self.start and point != self.end and self.contains(point)


class PortDirection(str, Enum):
    """Signal direction of a hierarchical port."""

    INPUT = "input"
    OUTPUT = "output"
    BIDIRECTIONAL = "bidirectional"


@dataclass(slots=True)
class NetLabel:
    """Names the net at a position; with ``port`` set it is a sheet port too."""

    name: str
    position: Point
    port: PortDirection | None = None
    id: str = field(default_factory=new_id)
    attributes: dict[str, str] = field(default_factory=dict)

    @property
    def is_ground(self) -> bool:
        return self.name.strip().casefold() in _GROUND_NAMES


class TextKind(str, Enum):
    """Meaning of a :class:`TextItem`."""

    DIRECTIVE = "directive"
    COMMENT = "comment"


@dataclass(slots=True)
class TextItem:
    """Free text: a comment, or SPICE lines copied into the netlist."""

    text: str
    position: Point = Point(0, 0)
    kind: TextKind = TextKind.DIRECTIVE
    id: str = field(default_factory=new_id)
    attributes: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Connectivity
# --------------------------------------------------------------------------- #


class _UnionFind:
    """Disjoint sets over hashable keys."""

    def __init__(self) -> None:
        self._parent: dict[object, object] = {}

    def find(self, key: object) -> object:
        parent = self._parent
        parent.setdefault(key, key)
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != root:
            parent[key], key = root, parent[key]
        return root

    def union(self, a: object, b: object) -> None:
        self._parent[self.find(a)] = self.find(b)


class WireIndex:
    """Finds the wires through a point without scanning the whole sheet."""

    def __init__(self, wires: Iterable[Wire]) -> None:
        rows: defaultdict[int, list[tuple[int, int, Wire]]] = defaultdict(list)
        columns: defaultdict[int, list[tuple[int, int, Wire]]] = defaultdict(list)
        self._diagonals: list[Wire] = []
        for wire in wires:
            a, b = wire.start, wire.end
            if a.y == b.y:
                rows[a.y].append((min(a.x, b.x), max(a.x, b.x), wire))
            elif a.x == b.x:
                columns[a.x].append((min(a.y, b.y), max(a.y, b.y), wire))
            else:
                self._diagonals.append(wire)
        self._rows = {y: _SpanIndex(spans) for y, spans in rows.items()}
        self._columns = {x: _SpanIndex(spans) for x, spans in columns.items()}

    def at(self, point: Point) -> list[Wire]:
        found: list[Wire] = []
        if (row := self._rows.get(point.y)) is not None:
            found += row.at(point.x)
        if (column := self._columns.get(point.x)) is not None:
            found += column.at(point.y)
        if self._diagonals:
            found += [wire for wire in self._diagonals if wire.contains(point)]
        return found


class _SpanIndex:
    """The wires on one line of the sheet, which may overlap."""

    def __init__(self, spans: list[tuple[int, int, Wire]]) -> None:
        spans.sort(key=lambda span: span[:2])
        self._spans = spans
        self._lows = [low for low, _, _ in spans]
        self._reach = list(accumulate((high for _, high, _ in spans), max))  # highest end so far

    def at(self, position: int) -> list[Wire]:
        found: list[Wire] = []
        index = bisect_right(self._lows, position) - 1
        while index >= 0 and self._reach[index] >= position:
            _, high, wire = self._spans[index]
            if high >= position:
                found.append(wire)
            index -= 1
        return found


@dataclass(slots=True)
class Net:
    """A set of electrically connected items. ``name`` is safe for SPICE."""

    name: str
    pins: list[PinRef] = field(default_factory=list)
    wire_ids: list[str] = field(default_factory=list)
    label_ids: list[str] = field(default_factory=list)
    is_bus: bool = False

    @property
    def is_ground(self) -> bool:
        return self.name == GROUND_NET


_ILLEGAL_NAME_RE = re.compile(r"[^\w.+\-/#:!@&|<>?*^]")


def sanitize_name(name: str) -> str:
    """Replace characters that would break a SPICE node or element name."""
    return _ILLEGAL_NAME_RE.sub("_", to_spice_ascii(name.strip())) or "_"


def _claim_name(base: str, used: set[str]) -> str:
    """Return ``base``, or ``base_2`` and so on if taken, and reserve it."""
    name, index = base, 2
    while name.casefold() in used:
        name, index = f"{base}_{index}", index + 1
    used.add(name.casefold())
    return name


class Connectivity:
    """A snapshot of the nets of one sheet.

    Items connect when a wire end, pin or label touches a wire or another pin.
    Wires that merely cross do not connect. Labels with equal names connect.
    Buses connect to buses only, and to the pins and labels that have the name
    of a bus. They are kept apart, in :attr:`buses`.
    """

    def __init__(self, schematic: Schematic) -> None:
        self.nets: list[Net] = []
        self.buses: list[Net] = []
        self.diagnostics: list[Diagnostic] = []
        self._by_pin: dict[PinRef, Net] = {}
        self._by_wire: dict[str, Net] = {}
        self._by_label: dict[str, Net] = {}
        self._by_point: dict[Point, Net] = {}
        self._labels = schematic.labels
        self._index = WireIndex(wire for wire in schematic.wires.values() if not wire.is_bus)
        self._bus_index = WireIndex(wire for wire in schematic.wires.values() if wire.is_bus)
        self._build(schematic)
        self._build_buses(schematic)

    def net_of_pin(self, component_id: str, pin_number: int) -> Net:
        """Return the net of a pin, or raise :class:`KeyError`."""
        return self._by_pin[PinRef(component_id, pin_number)]

    def net_of_wire(self, wire_id: str) -> Net:
        """Return the net of a wire, or raise :class:`KeyError`."""
        return self._by_wire[wire_id]

    def net_of_label(self, label_id: str) -> Net:
        """Return the net of a label, or raise :class:`KeyError`."""
        return self._by_label[label_id]

    def net_at(self, point: Point) -> Net | None:
        """Return the net under ``point``, for probing.

        Where wires cross without connecting, one of them is returned.
        """
        if (net := self._by_point.get(point)) is not None:
            return net
        wires = self._index.at(point) or self._bus_index.at(point)
        return self._by_wire[wires[0].id] if wires else None

    def bus_at(self, point: Point) -> Net | None:
        """Return the bus that passes a point."""
        wires = self._bus_index.at(point)
        return self._by_wire[wires[0].id] if wires else None

    def bus_nets(self, bus: Net) -> list[str]:
        """Return the names in the netlist of the nets of a bus."""
        by_name = {label.name.strip().casefold(): self._by_label[key].name for key, label in self._labels.items()}
        return [by_name.get(member.casefold(), sanitize_name(member)) for member in bus_members(bus.name)]

    def net_named(self, name: str) -> Net | None:
        """Return the net with this SPICE name, ignoring case."""
        wanted = name.casefold()
        return next((net for net in self.nets if net.name.casefold() == wanted), None)

    def _build(self, schematic: Schematic) -> None:
        sets = _UnionFind()
        ground = ("net", GROUND_NET)
        pins: list[tuple[PinRef, Point]] = []
        points: set[Point] = set()

        plain_wires = [wire for wire in schematic.wires.values() if not wire.is_bus]
        plain_labels = [label for label in schematic.labels.values() if not bus_members(label.name)]
        for wire in plain_wires:
            sets.union(wire.start, wire.end)
            points.update((wire.start, wire.end))
        for component in schematic.components.values():
            for pin, position in component.pin_positions():
                if bus_members(pin.name):
                    continue
                pins.append((PinRef(component.id, pin.number), position))
                points.add(position)
                if component.symbol.kind is SymbolKind.GROUND:
                    sets.union(position, ground)
        for label in plain_labels:
            points.add(label.position)
            key = ground if label.is_ground else ("net", label.name.strip().casefold())
            sets.union(label.position, key)
        for point in points:
            for wire in self._index.at(point):
                sets.union(point, wire.start)

        by_root: dict[object, Net] = {}
        anchors: dict[object, Point] = {}
        for point in points:
            root = sets.find(point)
            net = by_root.setdefault(root, Net(""))
            self._by_point[point] = net
            anchors[root] = min(anchors.get(root, point), point)
        for ref, position in pins:
            self._by_pin[ref] = net = self._by_point[position]
            net.pins.append(ref)
        for wire in plain_wires:
            self._by_wire[wire.id] = net = self._by_point[wire.start]
            net.wire_ids.append(wire.id)
        for label in plain_labels:
            self._by_label[label.id] = net = self._by_point[label.position]
            net.label_ids.append(label.id)

        ordered = sorted(by_root, key=lambda root: anchors[root])
        self.nets = [by_root[root] for root in ordered]
        grounded = by_root.get(sets.find(ground))
        self._name_nets(schematic, grounded)

    def _build_buses(self, schematic: Schematic) -> None:
        sets = _UnionFind()
        places: set[Point] = set()
        wires = [wire for wire in schematic.wires.values() if wire.is_bus]
        labels = [label for label in schematic.labels.values() if bus_members(label.name)]
        pins = [
            (PinRef(component.id, pin.number), position)
            for component in schematic.components.values()
            for pin, position in component.pin_positions()
            if bus_members(pin.name)
        ]
        for wire in wires:
            sets.union(wire.start, wire.end)
            places.update((wire.start, wire.end))
        for label in labels:
            sets.union(label.position, label.name.strip().casefold())
            places.add(label.position)
        places.update(position for _, position in pins)
        for place in places:
            for wire in self._bus_index.at(place):
                sets.union(place, wire.start)
        by_root: dict[object, Net] = {}

        def bus_at(place: Point) -> Net:
            return by_root.setdefault(sets.find(place), Net("", is_bus=True))

        for wire in wires:
            self._by_wire[wire.id] = bus = bus_at(wire.start)
            bus.wire_ids.append(wire.id)
        for ref, position in pins:
            self._by_pin[ref] = bus = bus_at(position)
            bus.pins.append(ref)
        for label in labels:
            self._by_label[label.id] = bus = bus_at(label.position)
            bus.label_ids.append(label.id)
            if bus.name and bus.name.casefold() != label.name.strip().casefold():
                self._warn(f"bus {bus.name!r} is also labelled {label.name!r}", label.position)
            bus.name = bus.name or label.name.strip()
        for place in places:
            self._by_point.setdefault(place, bus_at(place))
        self.buses = list(by_root.values())
        for bus in self.buses:
            if bus.wire_ids and not bus.name:
                self._warn("a bus has no name; put a label such as DATA[0..7] on it", schematic.wires[bus.wire_ids[0]].start)

    def _name_nets(self, schematic: Schematic, grounded: Net | None) -> None:
        used = set(_GROUND_NAMES)
        for net in self.nets:
            labels = [schematic.labels[label_id] for label_id in net.label_ids]
            # Ports win over plain labels, since the parent sheet relies on them.
            labels.sort(key=lambda item: (item.port is None, item.name.casefold(), item.name))
            unique: dict[str, str] = {}
            for item in labels:
                unique.setdefault(item.name.strip().casefold(), item.name.strip())
            names = list(unique.values())
            if net is grounded:
                net.name = GROUND_NET
                names = [GROUND_NET, *(name for name in names if name.casefold() not in _GROUND_NAMES)]
            elif names:
                net.name = _claim_name(sanitize_name(names[0]), used)
                if net.name != names[0]:
                    self._warn(f"net {names[0]!r} is called {net.name!r} in the netlist", labels[0].position)
            if len(names) > 1:
                others = ", ".join(repr(name) for name in names[1:])
                self._warn(f"net {net.name!r} is also labelled {others}", labels[0].position)

        counters = {"N": 0, "NC_": 0}
        for net in self.nets:
            if net.name:
                continue
            prefix = "NC_" if len(net.pins) == 1 and not net.wire_ids else "N"
            while not net.name:
                counters[prefix] += 1
                candidate = f"{prefix}{counters[prefix]:03d}"
                if candidate.casefold() not in used:
                    used.add(candidate.casefold())
                    net.name = candidate

    def _warn(self, message: str, position: Point | None = None) -> None:
        self.diagnostics.append(Diagnostic(Severity.WARNING, message, position=position))


# --------------------------------------------------------------------------- #
# Schematic and project
# --------------------------------------------------------------------------- #


@dataclass
class Schematic:
    """One sheet: components, wires, labels and texts, each keyed by id."""

    name: str = "Untitled"
    components: dict[str, Component] = field(default_factory=dict)
    wires: dict[str, Wire] = field(default_factory=dict)
    labels: dict[str, NetLabel] = field(default_factory=dict)
    texts: dict[str, TextItem] = field(default_factory=dict)

    # -- editing ------------------------------------------------------------ #

    def add_component(self, component: Component) -> Component:
        """Add a component; its id and reference must be unused."""
        if component.id in self.components:
            raise SchematicError(f"component id {component.id} is already in use")
        if component.symbol.kind is not SymbolKind.GROUND:
            self._check_reference(component.reference)
        self.components[component.id] = component
        return component

    def place(
        self,
        symbol: SymbolDef,
        position: Point,
        *,
        value: str | None = None,
        reference: str | None = None,
        orientation: Orientation = Orientation(),
    ) -> Component:
        """Create and add a component, numbering it unless told otherwise."""
        name = reference or self.next_reference(symbol.auto_reference_prefix)
        return self.add_component(Component.create(symbol, name, position, orientation, value))

    def rename_component(self, component_id: str, reference: str) -> None:
        """Change a reference, keeping references unique."""
        component = self.components[component_id]
        if reference.casefold() != component.reference.casefold():
            self._check_reference(reference)
        component.reference = reference

    def _check_reference(self, reference: str) -> None:
        if not reference.strip():
            raise SchematicError("a component needs a reference")
        if self.find_component(reference) is not None:
            raise SchematicError(f"reference {reference!r} is already in use")

    def find_component(self, reference: str) -> Component | None:
        """Return the non-ground component with this reference, ignoring case."""
        wanted = reference.casefold()
        for component in self.components.values():
            if component.symbol.kind is not SymbolKind.GROUND and component.reference.casefold() == wanted:
                return component
        return None

    def next_reference(self, prefix: str) -> str:
        """Return the lowest unused reference such as ``R3``."""
        used = {component.reference.casefold() for component in self.components.values()}
        number = 1
        while f"{prefix}{number}".casefold() in used:
            number += 1
        return f"{prefix}{number}"

    def add_wire(self, start: Point, end: Point, is_bus: bool = False) -> Wire:
        """Add one wire segment of non-zero length."""
        wire = Wire(start, end, is_bus=is_bus)
        if wire.is_degenerate:
            raise SchematicError("a wire must have a length")
        self.wires[wire.id] = wire
        return wire

    def add_wire_path(self, points: Sequence[Point], is_bus: bool = False) -> list[Wire]:
        """Add wires through ``points``, skipping repeated points."""
        return [self.add_wire(a, b, is_bus) for a, b in zip(points, points[1:]) if a != b]

    def add_label(self, name: str, position: Point, port: PortDirection | None = None) -> NetLabel:
        """Name the net at ``position``."""
        if not name.strip():
            raise SchematicError("a net label needs a name")
        label = NetLabel(name.strip(), position, port)
        self.labels[label.id] = label
        return label

    def add_text(self, text: str, position: Point = Point(0, 0), kind: TextKind = TextKind.DIRECTIVE) -> TextItem:
        """Add a comment or a SPICE directive."""
        item = TextItem(text, position, kind)
        self.texts[item.id] = item
        return item

    def remove(self, item_id: str) -> Component | Wire | NetLabel | TextItem:
        """Remove and return any item, or raise :class:`KeyError`."""
        if item_id in self.components:
            return self.components.pop(item_id)
        if item_id in self.wires:
            return self.wires.pop(item_id)
        if item_id in self.labels:
            return self.labels.pop(item_id)
        if item_id in self.texts:
            return self.texts.pop(item_id)
        raise KeyError(item_id)

    def normalize_wires(self) -> None:
        """Merge overlapping and end-to-end collinear wires.

        Connectivity is preserved: where a merge would turn a connection into a
        mere crossing, the wire stays split.
        """
        groups: dict[tuple[Point, int, bool], list[Wire]] = {}
        for wire in self.wires.values():
            if wire.is_degenerate:
                continue
            if wire.end < wire.start:
                wire.start, wire.end = wire.end, wire.start
            step = wire.direction()
            offset = step.x * wire.start.y - step.y * wire.start.x
            groups.setdefault((step, offset, wire.is_bus), []).append(wire)

        # One line at a time, so each merge sees the outcome of earlier ones.
        for key in groups:
            groups[key] = self._merge_collinear(groups[key], [w for k, g in groups.items() if k != key and k[2] == key[2] for w in g])
        self.wires = {wire.id: wire for group in groups.values() for wire in group}

    @staticmethod
    def _merge_collinear(wires: list[Wire], others: list[Wire]) -> list[Wire]:
        ends = {point for wire in wires for point in (wire.start, wire.end)}
        index = WireIndex(others)
        keep = {point for point in ends if any(wire.has_interior(point) for wire in index.at(point))}
        # Points on one line sort along it, so they can serve as 1-D positions.
        spans: list[Wire] = []
        for wire in sorted(wires, key=lambda item: (item.start, item.end)):
            if spans and wire.start <= spans[-1].end:
                spans[-1].end = max(spans[-1].end, wire.end)
            else:
                spans.append(wire)
        result: list[Wire] = []
        for span in spans:
            cuts = sorted(point for point in keep if span.start < point < span.end)
            stops = [*cuts, span.end]
            span.end = stops[0]
            result.append(span)
            result.extend(Wire(a, b, is_bus=span.is_bus) for a, b in zip(stops, stops[1:]))
        return result

    # -- queries ------------------------------------------------------------ #

    def connectivity(self) -> Connectivity:
        """Compute the nets of the sheet as currently drawn."""
        return Connectivity(self)

    def junctions(self) -> set[Point]:
        """Return the points where at least three branches meet. Buses have none."""
        plain = [wire for wire in self.wires.values() if not wire.is_bus]
        index = WireIndex(plain)
        pin_count: defaultdict[Point, int] = defaultdict(int)
        for component in self.components.values():
            for _, position in component.pin_positions():
                pin_count[position] += 1
        ends = {point for wire in plain for point in (wire.start, wire.end)}
        result: set[Point] = set()
        for point in ends | set(pin_count):
            branches: set[Point] = set()
            for wire in index.at(point):
                step = wire.direction()
                if point != wire.end:
                    branches.add(step)
                if point != wire.start:
                    branches.add(Point(-step.x, -step.y))
            if len(branches) + pin_count.get(point, 0) >= 3:
                result.add(point)
        return result

    def drop_buses(self) -> int:
        """Remove the buses and their labels, which other programs draw in another way.

        The single wires are connected by the names of their labels, so the
        circuit stays the same.

        Returns:
            How many pins on blocks were connected to buses, and are no more.
        """
        self.wires = {key: wire for key, wire in self.wires.items() if not wire.is_bus}
        self.labels = {key: label for key, label in self.labels.items() if not bus_members(label.name)}
        return sum(bool(bus_members(pin.name)) for part in self.components.values() for pin in part.symbol.pins)

    def ports(self) -> list[NetLabel]:
        """Return the hierarchical ports, one per name, in placement order."""
        unique: dict[str, NetLabel] = {}
        for label in self.labels.values():
            if label.port is not None:
                unique.setdefault(label.name.casefold(), label)
        return list(unique.values())

    def directives(self) -> list[str]:
        """Return all SPICE directive texts in placement order."""
        return [item.text for item in self.texts.values() if item.kind is TextKind.DIRECTIVE]

    def bounds(self) -> Rect | None:
        """Return the bounding box of everything drawn, or None if empty."""
        points: list[Point] = []
        for component in self.components.values():
            points.extend(component.bounds().corners())
        for wire in self.wires.values():
            points.extend((wire.start, wire.end))
        points.extend(label.position for label in self.labels.values())
        points.extend(item.position for item in self.texts.values())
        return Rect.around(points) if points else None

    # -- serialization ------------------------------------------------------ #

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation with embedded symbols."""
        symbols: dict[str, SymbolDef] = {}
        components = []
        for component in self.components.values():
            key, index = component.symbol.name, 2
            while key in symbols and symbols[key] != component.symbol:
                key, index = f"{component.symbol.name}#{index}", index + 1
            symbols[key] = component.symbol
            components.append(_component_to_dict(component, key))
        return {
            "name": self.name,
            "symbols": {key: symbol_to_dict(symbol) for key, symbol in symbols.items()},
            "components": components,
            "wires": [
                {"id": w.id, "start": _xy(w.start), "end": _xy(w.end), **({"bus": True} if w.is_bus else {})}
                for w in self.wires.values()
            ],
            "labels": [
                {
                    "id": label.id,
                    "name": label.name,
                    "at": _xy(label.position),
                    "port": label.port.value if label.port else None,
                    "attributes": dict(label.attributes),
                }
                for label in self.labels.values()
            ],
            "texts": [
                {
                    "id": t.id,
                    "text": t.text,
                    "at": _xy(t.position),
                    "kind": t.kind.value,
                    "attributes": dict(t.attributes),
                }
                for t in self.texts.values()
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Schematic:
        """Rebuild a schematic; raises :class:`ProjectFormatError` if malformed."""
        try:
            sheet = cls(str(data["name"]))
            symbols = {key: symbol_from_dict(item) for key, item in data["symbols"].items()}
            for item in data["components"]:
                sheet.add_component(_component_from_dict(item, symbols))
            for item in data["wires"]:
                sheet.wires[item["id"]] = Wire(_point(item["start"]), _point(item["end"]), item["id"], bool(item.get("bus")))
            for item in data["labels"]:
                port = PortDirection(item["port"]) if item["port"] else None
                extra = dict(item.get("attributes", {}))  # missing in files from before it existed
                sheet.labels[item["id"]] = NetLabel(item["name"], _point(item["at"]), port, item["id"], extra)
            for item in data["texts"]:
                kind, extra = TextKind(item["kind"]), dict(item.get("attributes", {}))
                sheet.texts[item["id"]] = TextItem(item["text"], _point(item["at"]), kind, item["id"], extra)
        except (KeyError, TypeError, ValueError, AttributeError, SchematicError) as exc:
            raise ProjectFormatError(f"malformed schematic data: {exc!r}") from exc
        return sheet


@dataclass
class Project:
    """A set of sheets, one of which is the top level.

    Attributes:
        library_paths: Folders where the files named by ``.include`` and
            ``.lib`` directives are looked for.
        folder: Where the project is stored; it is searched first.
        scripts: Python scripts by name. They run only when the user asks.
    """

    sheets: dict[str, Schematic] = field(default_factory=dict)
    root: str = ""
    library_paths: list[str] = field(default_factory=list)
    folder: Path | None = field(default=None, compare=False)
    scripts: dict[str, str] = field(default_factory=dict)

    @classmethod
    def single(cls, schematic: Schematic) -> Project:
        """Wrap one sheet in a project."""
        return cls({schematic.name: schematic}, schematic.name)

    @property
    def root_sheet(self) -> Schematic:
        try:
            return self.sheets[self.root]
        except KeyError:
            raise ModelError(f"the project has no top-level sheet {self.root!r}") from None

    def add_sheet(self, schematic: Schematic) -> Schematic:
        """Add a sheet; the first one becomes the top level."""
        if schematic.name in self.sheets:
            raise SchematicError(f"a sheet called {schematic.name!r} already exists")
        self.sheets[schematic.name] = schematic
        self.root = self.root or schematic.name
        return schematic

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""
        return {
            "format": FORMAT_NAME,
            "version": FORMAT_VERSION,
            "root": self.root,
            "library_paths": list(self.library_paths),
            "scripts": dict(self.scripts),
            "sheets": [sheet.to_dict() for sheet in self.sheets.values()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Project:
        """Rebuild a project; raises :class:`ProjectFormatError` if malformed."""
        if not isinstance(data, Mapping) or data.get("format") != FORMAT_NAME:
            raise ProjectFormatError("not an OpenSimEDA project")
        if data.get("version") != FORMAT_VERSION:
            raise ProjectFormatError(f"unsupported project version: {data.get('version')!r}")
        try:
            project = cls()
            for item in data["sheets"]:
                project.add_sheet(Schematic.from_dict(item))
            project.root = str(data["root"])
            project.library_paths = [str(item) for item in data.get("library_paths", [])]
            project.scripts = {str(name): str(text) for name, text in dict(data.get("scripts", {})).items()}
        except (KeyError, TypeError, ValueError, SchematicError) as exc:
            raise ProjectFormatError(f"malformed project data: {exc!r}") from exc
        if project.root not in project.sheets:
            raise ProjectFormatError(f"top-level sheet {project.root!r} is missing")
        return project

    def save(self, path: str | os.PathLike[str]) -> None:
        """Write the project as JSON, replacing the file only once complete."""
        target = Path(path)
        temporary = target.with_name(target.name + ".tmp")
        text = json.dumps(self.to_dict(), indent=1, ensure_ascii=False)
        try:
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        self.folder = target.parent

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Project:
        """Read a project written by :meth:`save`."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ProjectFormatError(f"{path} is not valid JSON: {exc}") from exc
        project = cls.from_dict(data)
        project.folder = Path(path).parent
        return project


def _xy(point: Point) -> list[int]:
    return [point.x, point.y]


def _point(data: Sequence[int]) -> Point:
    x, y = data
    if type(x) is not int or type(y) is not int:
        raise ValueError(f"coordinates must be integers: {data!r}")
    return Point(x, y)


def symbol_to_dict(symbol: SymbolDef) -> dict[str, Any]:
    """Return a JSON-compatible representation of a symbol."""
    return {
        "name": symbol.name,
        "prefix": symbol.prefix,
        "kind": symbol.kind.value,
        "description": symbol.description,
        "category": symbol.category,
        "default_value": symbol.default_value,
        "default_params": dict(symbol.default_params),
        "spice_template": symbol.spice_template,
        "reference_prefix": symbol.reference_prefix,
        "models": dict(symbol.models),
        "behavior": symbol.behavior,
        "pins": [
            {"number": p.number, "name": p.name, "at": _xy(p.position), "type": p.type.value} for p in symbol.pins
        ],
        "graphics": [
            {"kind": g.kind.value, "points": [_xy(p) for p in g.points], "text": g.text, "filled": g.filled}
            for g in symbol.graphics
        ],
    }


def symbol_from_dict(data: Mapping[str, Any]) -> SymbolDef:
    """Rebuild a symbol written by :func:`symbol_to_dict`."""
    return SymbolDef(
        name=data["name"],
        prefix=data["prefix"],
        kind=SymbolKind(data["kind"]),
        description=data["description"],
        category=data["category"],
        default_value=data["default_value"],
        default_params=dict(data["default_params"]),
        spice_template=data["spice_template"],
        reference_prefix=data["reference_prefix"],
        models=dict(data["models"]),
        behavior=data.get("behavior", ""),  # missing in files from before it existed
        pins=tuple(Pin(p["number"], p["name"], _point(p["at"]), PinType(p["type"])) for p in data["pins"]),
        graphics=tuple(
            Graphic(GraphicKind(g["kind"]), tuple(_point(p) for p in g["points"]), g["text"], g["filled"])
            for g in data["graphics"]
        ),
    )


def _component_to_dict(component: Component, symbol_key: str) -> dict[str, Any]:
    return {
        "id": component.id,
        "symbol": symbol_key,
        "reference": component.reference,
        "at": _xy(component.position),
        "rotation": component.orientation.rotation.degrees,
        "mirrored": component.orientation.mirrored,
        "value": component.value,
        "params": dict(component.params),
        "attributes": dict(component.attributes),
        "sheet": component.sheet,
        "enabled": component.enabled,
    }


def _component_from_dict(data: Mapping[str, Any], symbols: Mapping[str, SymbolDef]) -> Component:
    quarter_turns, remainder = divmod(data["rotation"], 90)
    if remainder:
        raise ValueError(f"unsupported rotation: {data['rotation']}")
    return Component(
        symbol=symbols[data["symbol"]],
        reference=data["reference"],
        position=_point(data["at"]),
        orientation=Orientation(Rotation(quarter_turns), data["mirrored"]),
        value=data["value"],
        params=dict(data["params"]),
        attributes=dict(data["attributes"]),
        sheet=data["sheet"],
        enabled=data["enabled"],
        id=data["id"],
    )


# --------------------------------------------------------------------------- #
# Netlist
# --------------------------------------------------------------------------- #


@dataclass
class Netlist:
    """The result of translating a project to SPICE.

    ``pin_nets`` and ``element_names`` cover the top-level sheet. They let the
    UI map simulation vectors back to the drawing, and the engine find the
    element to ``alter`` for a component. ``elements`` has the lines of each
    sheet before translation, with the id of the component they come from.
    """

    title: str
    body: list[str] = field(default_factory=list)
    pin_nets: dict[PinRef, str] = field(default_factory=dict)
    element_names: dict[str, str] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    elements: dict[str, list[tuple[str | None, str]]] = field(default_factory=dict)

    @property
    def lines(self) -> list[str]:
        """Complete deck, one physical line per entry, for ``ngSpice_Circ``."""
        return [self.title, *self.body, ".end"]

    @property
    def text(self) -> str:
        """Complete deck as a single string, to be shown: without the insides of locked blocks."""
        return concealed("\n".join(self.lines) + "\n")


_DEFINITION_RE = re.compile(r"^\s*\.(?:model|subckt)\s+([^\s(]+)", re.IGNORECASE)
_SHEET_LOCAL_CARDS = frozenset({".model", ".param", ".func", ".include", ".inc", ".lib", ".subckt"})


class NetlistGenerator:
    """Translates a :class:`Project` or a single :class:`Schematic` to SPICE.

    Hierarchical blocks become ``.subckt`` definitions, emitted once per sheet.
    """

    def __init__(self, source: Project | Schematic) -> None:
        self._project = source if isinstance(source, Project) else Project.single(source)
        self._diagnostics: list[Diagnostic] = []
        self._models: dict[str, tuple[str, str]] = {}
        self._defined: set[str] = set()  # models and subcircuits that the user has written
        self._subcircuits: dict[str, list[str]] = {}
        self._subcircuit_names: dict[str, str] = {}
        self._used_subcircuit_names: set[str] = set()
        self._globals: dict[str, str] = {}
        self._elements: dict[str, list[tuple[str | None, str]]] = {}
        self._sheet_name = ""  # the sheet that messages are about

    def generate(self) -> Netlist:
        """Build the netlist.

        Raises:
            NetlistError: if no valid netlist exists for the drawing. Lesser
                problems are reported in :attr:`Netlist.diagnostics`.
        """
        self._diagnostics = []
        self._models = {}
        self._subcircuits = {}
        self._subcircuit_names = {}
        self._globals = {}
        self._elements = {}
        root = self._project.root_sheet
        directives = self._directive_lines(root, top_level=True)
        defined = {m.group(1).casefold() for line in directives if (m := _DEFINITION_RE.match(line))}
        self._defined = defined
        self._used_subcircuit_names = set(defined)

        netlist = Netlist(title=" ".join(root.name.split()) or "Untitled")
        connectivity = root.connectivity()
        elements = self._emit_sheet(root, connectivity, (root.name,), netlist.element_names)
        if elements and not any(net.is_ground for net in connectivity.nets):
            self._report(Severity.ERROR, "the circuit has no ground (node 0)", topic="ground", fixes=self._ground_fix(root))
        self._elements[root.name] += [(None, line) for line in _written_elements(directives)]

        for lines in self._subcircuits.values():
            netlist.body.extend(lines)
        netlist.body.extend(elements)
        for key, (_, card) in self._models.items():  # as written, and as it goes into the netlist
            if key not in defined:
                netlist.body.extend(card.splitlines())
        netlist.body.extend(directives)
        if self._globals:
            netlist.body.append(" ".join((".global", *self._globals.values())))
        self._translate(netlist)
        for component in root.components.values():
            for pin in component.symbol.pins:
                ref = PinRef(component.id, pin.number)
                netlist.pin_nets[ref] = connectivity.net_of_pin(*ref).name
        netlist.diagnostics = self._diagnostics
        netlist.elements = self._elements
        return netlist

    def subcircuit(self, name: str) -> tuple[str, str]:
        """Return the name and the text of a sheet as a subcircuit that needs nothing else.

        Raises:
            NetlistError: if the sheet cannot stand alone.
        """
        root = self._project.root_sheet
        directives = self._directive_lines(root, top_level=True)
        self._defined = {m.group(1).casefold() for line in directives if (m := _DEFINITION_RE.match(line))}
        self._used_subcircuit_names = set(self._defined)
        own = self._subcircuit(self._project.sheets[name], (root.name,))
        if self._globals:
            raise NetlistError(f"sheet {name!r} uses the global net {next(iter(self._globals.values()))}")
        header, *lines = self._subcircuits.pop(name)
        inner = [line for other in self._subcircuits.values() for line in other]
        cards = [card for key, (_, card) in self._models.items() if key not in self._defined]
        return own, "\n".join([header, *inner, *cards, *lines])

    @staticmethod
    def _ground_fix(root: Schematic) -> tuple[Fix, ...]:
        """Propose the minus side of the first voltage source as ground."""
        active = [item for item in root.components.values() if item.enabled and item.symbol.pins]
        source = next((item for item in active if item.symbol.prefix.upper() == "V" and len(item.symbol.pins) == 2), None)
        if source is None:
            return ()
        return (Fix(FixKind.GROUND, f"Ground the minus side of {source.reference}", root.name, source.id, 2),)

    def _translate(self, netlist: Netlist) -> None:
        """Turn what is written for LTspice and the like into what ngspice knows."""
        translation = translate(netlist.body, self._folders())
        netlist.body = translation.lines
        owners = {name.casefold(): self._project.root_sheet.components[key] for key, name in netlist.element_names.items()}
        for note in translation.notes:
            severity = Severity.WARNING if note.is_warning else Severity.INFO
            self._report(severity, note.message, owners.get(note.element.casefold()))

    # -- sheets ------------------------------------------------------------- #

    def _emit_sheet(
        self,
        sheet: Schematic,
        connectivity: Connectivity,
        path: tuple[str, ...],
        element_names: dict[str, str],
    ) -> list[str]:
        self._diagnostics.extend(connectivity.diagnostics)
        if len(path) > 1:  # as in LTspice, $G_ makes a net global
            for label in sheet.labels.values():
                if label.name[:3].casefold() == "$g_":
                    name = connectivity.net_of_label(label.id).name
                    self._globals[name.casefold()] = name
        active = [c for c in sheet.components.values() if c.enabled and self._is_emitted(c.symbol)]
        references: dict[str, Component] = {}
        for component in active:
            if references.setdefault(component.reference.casefold(), component) is not component:
                raise NetlistError(f"sheet {sheet.name!r}: reference {component.reference!r} is used more than once")

        lines: list[str] = []
        emitted = self._elements.setdefault(sheet.name, [])
        used: set[str] = set()
        # Names that need no change are claimed first, so they keep it.
        for component in sorted(active, key=lambda c: self._element_name(c) != c.reference):
            element_names[component.id] = _claim_name(self._element_name(component), used)
        for component in active:
            self._sheet_name = sheet.name
            self._check_pins(component, connectivity)
            name = element_names[component.id]
            if component.symbol.kind is SymbolKind.BLOCK:
                own = [self._block_line(component, name, connectivity, path)]
            else:
                own = self._device_lines(component, name, connectivity)
            lines += own
            emitted += [(component.id, line) for line in own]
        return lines

    @staticmethod
    def _is_emitted(symbol: SymbolDef) -> bool:
        if symbol.kind is SymbolKind.INSTRUMENT:
            return bool(symbol.spice_template)
        return symbol.kind in (SymbolKind.DEVICE, SymbolKind.BLOCK)

    @staticmethod
    def _element_name(component: Component) -> str:
        """Return the SPICE name; its first letter selects the element type."""
        name = sanitize_name(component.reference)
        if component.symbol.behavior == LOCKED:
            return element_name(name)
        prefix = "X" if component.symbol.kind is SymbolKind.BLOCK else component.symbol.prefix
        if not prefix and not component.symbol.spice_template:
            raise NetlistError(f"{component.reference}: symbol {component.symbol.name!r} has no SPICE prefix")
        if prefix and name[0].casefold() != prefix.casefold():
            return f"{prefix}_{name}"
        return name

    def _check_pins(self, component: Component, connectivity: Connectivity) -> None:
        if component.symbol.kind is SymbolKind.INSTRUMENT:
            return  # few use all the inputs of an instrument
        for pin, position in component.pin_positions():
            net = connectivity.net_of_pin(component.id, pin.number)
            if len(net.pins) == 1 and not net.label_ids and not net.is_ground:
                message = f"{component.reference}: pin {pin.name!r} is not connected"
                reference = sanitize_name(component.reference)
                fix = Fix(FixKind.OPEN, "Leave it open", self._sheet_name, component.id, pin.number,
                          f"NC_{reference}_{sanitize_name(pin.name)}")  # fmt: skip
                self._report(Severity.WARNING, message, component, position, "unconnected", (fix,))

    # -- devices ------------------------------------------------------------ #

    def _device_lines(self, component: Component, name: str, connectivity: Connectivity) -> list[str]:
        symbol = component.symbol
        nodes = [connectivity.net_of_pin(component.id, pin.number).name for pin in symbol.ordered_pins]
        value = _one_line(component.value)
        params = {key: _one_line(text) for key, text in component.params.items()}
        joined = " ".join(f"{key}={text}" if text else key for key, text in params.items())
        if symbol.behavior == "code":
            return self._code_lines(component, name, nodes)
        self._check_prefix(component, value)
        if not symbol.spice_template:
            if not value:
                self._report(Severity.WARNING, f"{component.reference}: no value given", component)
            lines = [" ".join(part for part in (name, *nodes, value, joined) if part)]
        else:
            fields = {"ref": name, "value": value, "params": joined, "nodes": " ".join(nodes)}
            fields.update({f"n{pin.number}": node for pin, node in zip(symbol.ordered_pins, nodes)})
            for key, text in {**symbol.default_params, **params}.items():
                fields[f"p_{key}"] = text
            try:
                fields.update(_behavior_fields(component, value, {**symbol.default_params, **params}))
                expanded = Template(symbol.spice_template).substitute(fields)
            except (KeyError, ValueError) as exc:
                raise NetlistError(f"{component.reference}: bad SPICE template: {exc}") from exc
            except _SettingError as exc:
                raise NetlistError(f"{component.reference}: {exc}") from exc
            lines = [line.strip() for line in expanded.splitlines() if line.strip()]
        return self._collect_models(symbol, lines)

    def _code_lines(self, component: Component, name: str, nodes: list[str]) -> list[str]:
        from core.code.blocks import CodeError, netlist_lines  # which itself needs this module

        try:
            return netlist_lines(component, name, nodes)
        except CodeError as exc:
            place = f", line {exc.line}" if exc.line else ""
            self._report(Severity.ERROR, f"{component.reference}{place}: {exc}", component, topic="code")
            return []

    def _check_prefix(self, component: Component, value: str) -> None:
        """Warn of the two traps in SPICE numbers: M is milli, and F is femto."""
        if component.symbol.prefix == "R" and re.fullmatch(r"[\d.]+\s*M", value):
            message = f"{component.reference}: {value} means {value[:-1]} milliohms in SPICE; write {value[:-1]}meg for megohms"
            better = f"{value[:-1].strip()}meg"
        elif component.symbol.prefix == "C" and re.fullmatch(r"[\d.]+\s*F", value, re.IGNORECASE):
            message = f"{component.reference}: {value} means {value[:-1]} femtofarads in SPICE; write {value[:-1]} for farads"
            better = value[:-1].strip()
        else:
            return
        fix = Fix(FixKind.VALUE, f"Write {better}", self._sheet_name, component.id, text=better)
        self._report(Severity.WARNING, message, component, topic="value", fixes=(fix,))

    def _collect_models(self, symbol: SymbolDef, lines: list[str]) -> list[str]:
        """Note the models that the lines use. A second model of the same name gets a new one."""
        tokens = {token.casefold() for line in lines for token in re.split(r"[\s()=,]+", line)}
        for model_name, card in symbol.models.items():
            key = model_name.casefold()
            if key not in tokens:
                continue
            name, count = model_name, 1
            while name.casefold() in self._models and self._models[name.casefold()][0] != card:
                count += 1
                name = f"{model_name}_{count}"
            if name.casefold() not in self._models:
                if card.startswith(LOCK_MARK):
                    try:
                        circuit = circuit_of(card)
                    except ValueError as exc:
                        raise NetlistError(f"{model_name}: {exc}") from exc
                    self._models[name.casefold()] = card, renamed_model(circuit, model_name, name)
                else:
                    self._models[name.casefold()] = card, self_contained(renamed_model(card, model_name, name), name)
            if count > 1 and key not in self._defined:
                own = re.compile(rf"(?<![^\s()=,]){re.escape(model_name)}(?![^\s()=,])", re.IGNORECASE)
                lines = [own.sub(name, line) for line in lines]
        return lines

    # -- hierarchy ---------------------------------------------------------- #

    def _block_line(
        self, component: Component, name: str, connectivity: Connectivity, path: tuple[str, ...]
    ) -> str:
        child = self._project.sheets.get(component.sheet)
        if child is None:
            raise NetlistError(f"{component.reference}: sheet {component.sheet!r} does not exist")
        if child.name in path:
            raise NetlistError(f"sheet {child.name!r} contains itself: {' > '.join((*path, child.name))}")
        subcircuit = self._subcircuit(child, path)

        ports = {port.name.casefold(): port for port in child.ports()}
        pins: dict[str, Pin] = {}
        for pin in component.symbol.ordered_pins:
            if pin.name.casefold() not in ports:
                raise NetlistError(f"{component.reference}: sheet {child.name!r} has no port {pin.name!r}")
            if pins.setdefault(pin.name.casefold(), pin) is not pin:
                raise NetlistError(f"{component.reference}: pin name {pin.name!r} is used more than once")
        nodes: list[str] = []
        taken = {net.name.casefold() for net in connectivity.nets}
        for key, port in ports.items():
            if members := bus_members(port.name):
                bus = connectivity.net_of_pin(component.id, pins[key].number) if key in pins else None
                outside = connectivity.bus_nets(bus) if bus is not None else []
                if outside and len(outside) != len(members):
                    message = f"{component.reference}: {bus.name if bus else ''} has {len(outside)} nets, but port {port.name} has {len(members)}"
                    raise NetlistError(message)
                if not outside:
                    self._report(Severity.WARNING, f"{component.reference}: nothing is connected to bus {port.name}", component)
                    outside = [_claim_name(f"NC_{name}_{sanitize_name(member)}", taken) for member in members]
                nodes += outside
            elif key in pins:
                nodes.append(connectivity.net_of_pin(component.id, pins[key].number).name)
            else:
                nodes.append(_claim_name(f"NC_{name}_{sanitize_name(port.name)}", taken))
                message = f"{component.reference}: port {port.name!r} has no pin on the block"
                self._report(Severity.WARNING, message, component)
        params = " ".join(f"{key}={_one_line(text)}" for key, text in component.params.items())
        return " ".join(part for part in (name, *nodes, subcircuit, params) if part)

    def _subcircuit(self, sheet: Schematic, path: tuple[str, ...]) -> str:
        """Emit the sheet as a subcircuit on first use and return its name."""
        if sheet.name in self._subcircuit_names:
            return self._subcircuit_names[sheet.name]
        name = _claim_name(sanitize_name(sheet.name), self._used_subcircuit_names)
        self._subcircuit_names[sheet.name] = name
        connectivity = sheet.connectivity()
        nodes: list[str] = []
        for port in sheet.ports():
            net = connectivity.net_of_label(port.id)
            if net.is_bus:
                members = connectivity.bus_nets(net)
                if GROUND_NET in members or {name.casefold() for name in members} & {name.casefold() for name in nodes}:
                    raise NetlistError(f"sheet {sheet.name!r}: port {port.name!r} is connected to ground or to another port")
                nodes += members
                continue
            if net.is_ground:
                raise NetlistError(f"sheet {sheet.name!r}: port {port.name!r} is connected to ground")
            if net.name in nodes:
                raise NetlistError(f"sheet {sheet.name!r}: port {port.name!r} is shorted to another port")
            nodes.append(net.name)
        elements = self._emit_sheet(sheet, connectivity, (*path, sheet.name), {})
        local = self._directive_lines(sheet, top_level=False)
        defaults = self._subcircuit_parameters(sheet, local)
        header = " ".join((".subckt", name, *nodes, *(f"{key}={value}" for key, value in defaults.items())))
        self._subcircuits[sheet.name] = [header, *elements, *local, f".ends {name}"]
        return name

    def _subcircuit_parameters(self, sheet: Schematic, local: list[str]) -> dict[str, str]:
        """Return the parameters that blocks pass to a sheet, with default values.

        ngspice wants them declared. A default given by a ``.param`` on the
        sheet is moved, since it would win over the value from the block.
        """
        blocks = [
            component
            for other in self._project.sheets.values()
            for component in other.components.values()
            if component.symbol.kind is SymbolKind.BLOCK and component.sheet == sheet.name
        ]
        defaults: dict[str, str] = {}
        for key in dict.fromkeys(key for block in blocks for key in block.params):
            pattern = re.compile(rf"(?<![\w.]){re.escape(key)}\s*=\s*(\{{[^}}]*\}}|\S+)", re.IGNORECASE)
            defaults[key] = "0"
            for index, line in enumerate(local):
                if line.lower().startswith(".param") and (match := pattern.search(line)):
                    defaults[key] = match.group(1)
                    local[index] = (line[: match.start()] + line[match.end() :]).strip()
        local[:] = [line for line in local if line.lower().split() not in ([".param"], [".params"])]
        return defaults

    # -- directives --------------------------------------------------------- #

    def _directive_lines(self, sheet: Schematic, *, top_level: bool) -> list[str]:
        """Return directive lines without ``.end``.

        In child sheets only definitions are kept: analyses and control blocks
        belong to the top level and are illegal inside a subcircuit.
        """
        result: list[str] = []
        keep = True
        depth = 0
        in_control = False
        for text in sheet.directives():
            for raw in _SPLIT_FILE_CARD_RE.sub(r"\1 ", text).splitlines():
                line = to_spice_ascii(raw.rstrip())
                words = line.split()
                if not words:
                    continue
                card = words[0].lower()
                if card == ".end" and not in_control:
                    continue
                if not (card.startswith("+") or depth or in_control or top_level):
                    keep = not card.startswith(".") or card in _SHEET_LOCAL_CARDS
                    if not keep:
                        self._report(Severity.WARNING, f"sheet {sheet.name!r}: {words[0]} is ignored below top level")
                in_control = card == ".control" or (in_control and card != ".endc")
                depth = max(0, depth + (card == ".subckt") - (card == ".ends"))
                if keep:
                    if not in_control:
                        line = self._adapted(card, line)
                    result.append(line)
        if depth:
            raise NetlistError(f"sheet {sheet.name!r}: .subckt without .ends")
        if in_control:
            raise NetlistError(f"sheet {sheet.name!r}: .control without .endc")
        return result

    def _adapted(self, card: str, line: str) -> str:
        """Return a directive in the form that ngspice wants."""
        if card in (".include", ".inc", ".lib"):
            return self._with_full_path(line)
        return _complete_transient(line) if card == ".tran" else line

    def _folders(self) -> list[Path]:
        """Return where to look for the files that the circuit names."""
        own = self._project.folder
        return [*([own] if own is not None else []), *map(Path, self._project.library_paths)]

    def _with_full_path(self, line: str) -> str:
        match = _FILE_CARD_RE.match(line)
        if match is None:
            return line
        card, quoted, plain, section = match.groups()
        name = quoted or plain
        for folder in self._folders():
            if (path := folder / Path(name.replace("\\", "/"))).is_file():
                name = path.resolve().as_posix()
                break
        else:
            if card.lower() == ".lib" and not section and not Path(name).suffix:
                return line  # the start of a library section, not a file
            if not Path(name).is_file():
                self._report(Severity.WARNING, f"{card} {name}: the file was not found")
        # Without a section, .lib means the whole file. ngspice has .include for that.
        return f".lib \"{name}\" {section}" if section else f".include \"{name}\""

    def _report(
        self,
        severity: Severity,
        message: str,
        component: Component | None = None,
        position: Point | None = None,
        topic: str = "",
        fixes: tuple[Fix, ...] = (),
    ) -> None:
        where = position or (component.position if component else None)
        sheet = self._sheet_name if component else ""
        self._diagnostics.append(Diagnostic(severity, message, component.id if component else None, where, topic, fixes, sheet))


def _written_elements(directives: Iterable[str]) -> Iterator[str]:
    """Return the elements that the user has written as text, outside subcircuits."""
    depth = 0
    in_control = False
    for line in directives:
        card = (line.split(None, 1) or [""])[0].lower()
        in_control = card == ".control" or in_control and card != ".endc"
        depth += (card == ".subckt") - (card == ".ends")
        if depth <= 0 and not in_control and card[:1].isalpha():
            yield line


_SPLIT_FILE_CARD_RE = re.compile(r"^([ \t]*\.(?:include|inc|lib))[ \t]*\r?\n[ \t]*\+[ \t]*", re.IGNORECASE | re.MULTILINE)
_FILE_CARD_RE = re.compile(r"\s*(\.\w+)\s+(?:[\"']([^\"']+)[\"']|(\S+))\s*(\S*)\s*$")


def _complete_transient(line: str) -> str:
    """Give ``.tran`` the step that LTspice and QSPICE leave out or set to 0."""
    words = line.split()
    options = [word for word in words[1:] if word[0].isalpha()]  # uic, startup ...
    times = [word for word in words[1:] if not word[0].isalpha()]
    try:
        if len(times) == 1:
            times = [format_spice_value(parse_spice_value(times[0]) / 1000), times[0]]
        elif len(times) > 1 and parse_spice_value(times[0]) == 0:
            times[0] = times[3] if len(times) > 3 else format_spice_value(parse_spice_value(times[1]) / 1000)
        else:
            return line
    except ValueError:
        return line  # an expression
    return " ".join([words[0], *times, *options])


class _SettingError(Exception):
    """A setting of an interactive part is not valid."""


def _behavior_fields(component: Component, value: str, params: Mapping[str, str]) -> dict[str, str]:
    from core.interactive import template_fields  # which itself needs this module

    try:
        return template_fields(component.symbol.behavior, value, params)
    except ValueError as exc:
        raise _SettingError(str(exc)) from exc


def _one_line(text: str) -> str:
    """Join lines, since a value must stay on its element's line."""
    return to_spice_ascii(" ".join(part.strip() for part in text.splitlines()).strip())
