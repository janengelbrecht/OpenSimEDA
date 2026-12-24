"""What the file formats have in common: errors, encodings, results and libraries."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.code.blocks import BEHAVIOR
from core.models import (
    Component,
    Diagnostic,
    ModelError,
    Net,
    NetLabel,
    NetlistGenerator,
    Orientation,
    Point,
    PortDirection,
    Project,
    Rect,
    Rotation,
    Schematic,
    Severity,
    SymbolDef,
    SymbolKind,
    WireIndex,
)
from core.spice_text import decode_text as decode_text, split_parameters as split_parameters, split_tokens as split_tokens
from core.symbols import BUILTIN_SYMBOLS

_FARTHEST = 1e12  # no sheet of any program is as wide as this in its own units

FET_TEMPLATE = "$ref $n1 $n2 $n3 $n3 $value $params"
"""For a MOSFET symbol without a bulk pin: the bulk is tied to the source."""


class ParseError(ModelError):
    """A file does not follow its format."""

    def __init__(self, message: str, line: int = 0) -> None:
        super().__init__(f"line {line}: {message}" if line else message)
        self.line = line


@dataclass
class ImportResult:
    """A project read from another program's file, and what to know about it."""

    project: Project
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def warn(self, message: str, component: Component | None = None) -> None:
        """Add a warning, unless it has been given already."""
        if all(item.message != message for item in self.diagnostics):
            position = component.position if component else None
            self.diagnostics.append(Diagnostic(Severity.WARNING, message, component.id if component else None, position))


@dataclass
class ExportResult:
    """Files to write, by name relative to the folder of the first one."""

    files: dict[str, bytes] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def warn(self, message: str) -> None:
        """Add a warning, unless it has been given already."""
        if all(item.message != message for item in self.diagnostics):
            self.diagnostics.append(Diagnostic(Severity.WARNING, message))

    def write(self, folder: Path) -> list[Path]:
        """Write the files, each being replaced only once complete."""
        written = []
        for name, data in self.files.items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".tmp")
            try:
                temporary.write_bytes(data)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
            written.append(target)
        return written


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #


def read_text(path: Path) -> str:
    """Read a text file of unknown encoding."""
    return decode_text(path.read_bytes())


def safe_file_name(name: str) -> str:
    """Return a name that works as file, symbol and subcircuit name."""
    return re.sub(r"[^\w.\-]", "_", name.strip()) or "_"


# --------------------------------------------------------------------------- #
# Coordinates
# --------------------------------------------------------------------------- #


def whole(text: str, scale: float = 1) -> int:
    """Read a coordinate and round it.

    Raises:
        ValueError: if it is no number, or one that cannot be a place on a sheet.
    """
    value = float(text) * scale
    if not abs(value) < _FARTHEST:  # also if it is not a number
        raise ValueError(f"{text} is not a coordinate")
    return round(value)


def scaled(x: float, y: float, scale: Fraction) -> Point:
    """Scale a coordinate pair and round it to integers."""
    return Point(round(x * scale), round(y * scale))


def exact_scale(coordinates: Iterable[int], candidates: Sequence[Fraction]) -> Fraction:
    """Return the first scale that turns all coordinates into integers.

    Connections depend on equal coordinates, so these must not be rounded.
    """
    values = set(coordinates)
    for scale in candidates:
        if all(value % scale.denominator == 0 for value in values):
            return scale
    return candidates[-1]


def mirrored_last(quarter_turns: int, mirrored: bool) -> Orientation:
    """Return "rotate clockwise, then mirror" as an :class:`Orientation`.

    That is how LTspice and QSPICE do it, while ours mirrors first.
    """
    return Orientation(Rotation((-quarter_turns if mirrored else quarter_turns) % 4), mirrored)


def turns_before_mirror(orientation: Orientation) -> int:
    """Return the quarter turns of an orientation that mirrors last."""
    turns = int(orientation.rotation)
    return -turns % 4 if orientation.mirrored else turns


# --------------------------------------------------------------------------- #
# What the source file said about an item
# --------------------------------------------------------------------------- #


def load_origin(attributes: Mapping[str, str], key: str) -> dict[str, Any]:
    """Return the details kept by :func:`save_origin`, or an empty dict."""
    try:
        data = json.loads(attributes.get(key, ""))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_origin(attributes: dict[str, str], key: str, data: Mapping[str, Any]) -> None:
    """Keep details without a place in the model, so that they can be written back."""
    attributes[key] = json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class PartList:
    """Adds the parts of a file to a sheet, and makes their references unique.

    It remembers the names in use, so that sheets with thousands of parts can
    be read quickly.
    """

    def __init__(self, result: ImportResult, sheet: Schematic) -> None:
        self._result = result
        self._sheet = sheet
        self._taken = {part.reference.casefold() for part in sheet.components.values()}
        self._numbers: dict[str, int] = {}

    def _next(self, prefix: str, separator: str = "") -> str:
        key = f"{prefix}{separator}".casefold()
        number = self._numbers.get(key, 2 if separator else 1)
        while f"{key}{number}" in self._taken:
            number += 1
        self._numbers[key] = number + 1
        return f"{prefix}{separator}{number}"

    def add(self, component: Component) -> Component:
        """Add a component, renaming it if its reference is missing or taken."""
        wanted = component.reference.strip()
        if not wanted:
            component.reference = self._next(component.symbol.auto_reference_prefix)
        elif wanted.casefold() in self._taken:
            component.reference = self._next(wanted, "_")
            message = f"{self._sheet.name}: {wanted} is used more than once; one is now called {component.reference}"
            self._result.warn(message, component)
        self._taken.add(component.reference.casefold())
        self._sheet.components[component.id] = component
        return component

    def add_ground(self, position: Point) -> Component:
        """Add a ground symbol."""
        symbol = BUILTIN_SYMBOLS["ground"]
        return self.add(Component(symbol, self._next(symbol.auto_reference_prefix), position))


def add_missing_ports(part: Component, child: Schematic, result: ImportResult) -> list[NetLabel]:
    """Give the sheet of a block a port for every pin, and return the labels changed.

    A label that is there already becomes the port.
    """
    labels = {label.name.casefold(): label for label in child.labels.values() if label.port is None}
    ports = {label.name.casefold() for label in child.ports()}
    box = child.bounds() or Rect(0, 0, 0, 0)
    changed = []
    for index, pin in enumerate(part.symbol.pins):
        if pin.name.casefold() in ports:
            continue
        label = labels.get(pin.name.casefold())
        if label is None:
            result.warn(f"{part.reference}: {child.name} has no net called {pin.name}", part)
            label = child.add_label(pin.name, Point(box.left, box.bottom + 40 + 20 * index).snapped())
        label.port = PortDirection.BIDIRECTIONAL
        ports.add(pin.name.casefold())
        changed.append(label)
    return changed


# --------------------------------------------------------------------------- #
# What the writers of schematics share
# --------------------------------------------------------------------------- #


class SheetNames(Mapping[str, str]):
    """The file names, without suffix, for the sheets of a project."""

    def __init__(self, project: Project, name: str) -> None:
        self._project = project
        self._names = {project.root: Path(name).stem}
        taken = {Path(name).stem.casefold()}
        for sheet in project.sheets:
            if sheet != project.root:
                stem, number = safe_file_name(sheet), 2
                while stem.casefold() in taken:
                    stem, number = f"{safe_file_name(sheet)}_{number}", number + 1
                taken.add(stem.casefold())
                self._names[sheet] = stem

    def __getitem__(self, sheet: str) -> str:
        return self._names[sheet]

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def used(self) -> Iterator[tuple[str, str]]:
        """Yield the top level and all sheets below it, with their file names."""
        wanted, done = [self._project.root], set[str]()
        while wanted:
            name = wanted.pop()
            if name in done or name not in self._project.sheets:
                continue
            done.add(name)
            yield name, self._names[name]
            parts = self._project.sheets[name].components.values()
            wanted += [part.sheet for part in parts if part.symbol.kind is SymbolKind.BLOCK]


def wire_pieces(sheet: Schematic) -> Iterator[tuple[Point, Point, str]]:
    """Yield the wires with their ids, cut wherever something connects to them."""
    index = WireIndex(sheet.wires.values())
    points = {point for wire in sheet.wires.values() for point in (wire.start, wire.end)}
    points |= {at for part in sheet.components.values() for _, at in part.pin_positions()}
    points |= {label.position for label in sheet.labels.values()}
    cuts: dict[str, list[Point]] = {}
    for point in points:
        for wire in index.at(point):
            if wire.has_interior(point):
                cuts.setdefault(wire.id, []).append(point)
    for wire in sheet.wires.values():
        first, last = sorted((wire.start, wire.end))
        stops = [first, *sorted(cuts.get(wire.id, ())), last]
        for start, end in zip(stops, stops[1:]):
            yield start, end, wire.id


def foreign_card(directive: str) -> str:
    """Return a card in a directive that only we know, or an empty string."""
    return next((word for word in directive.lower().split() if word in (".mc", ".wc", ".control")), "")


# --------------------------------------------------------------------------- #
# Parts that other programs do not have
# --------------------------------------------------------------------------- #


def expand_to_subcircuit(component: Component, result: ExportResult, loose: Collection[int] = ()) -> tuple[str, str]:
    """Return the name and text of a subcircuit that does what a part does.

    For parts with a SPICE template, such as a potentiometer. Pins in ``loose``
    are connected to nothing, which matters to some parts; they get no port.
    """
    sheet = Schematic(component.reference)
    part = replace(component, position=Point(0, 0), orientation=Orientation(), enabled=True)
    sheet.add_component(part)
    ports = []
    for pin, position in part.pin_positions():
        if pin.number in loose:
            continue
        ports.append(f"p{pin.number}")
        sheet.add_label(ports[-1], position)
    name = safe_file_name(f"OSE_{component.reference}")
    body = NetlistGenerator(sheet).generate().body
    if any(line[:1] in "aA" for line in body):
        result.warn(f"{component.reference}: digital XSPICE models only work in ngspice")
    return name, "\n".join([f".subckt {name} {' '.join(ports)}", *body, f".ends {name}"])


def used_model_cards(project: Project, parts: Iterable[Component]) -> list[str]:
    """Return the built-in ``.model`` lines that ``parts`` need."""
    defined = {
        match.group(1).casefold()
        for text in project.root_sheet.directives()
        for match in re.finditer(r"^\s*\.(?:model|subckt)\s+([^\s(]+)", text, re.IGNORECASE | re.MULTILINE)
    }
    cards: dict[str, str] = {}
    for part in parts:
        for name, card in part.symbol.models.items():
            if name.casefold() not in defined and name.casefold() in part.value.casefold().split():
                cards.setdefault(name.casefold(), card)
    return list(cards.values())


_INCLUDE_RE = re.compile(r"^\s*\.(?:include|inc|lib)\s+(?:[\"']([^\"'\n]+)[\"']|(\S+))", re.IGNORECASE | re.MULTILINE)


def bundle_includes(project: Project, result: ExportResult) -> None:
    """Add the library files that the directives name by a relative path.

    Files that come with LTspice are left out, as is anything that would be
    written outside the folder of the schematic.
    """
    installed = ltspice_libraries()
    folders = [folder for folder in (project.folder, *map(Path, project.library_paths)) if folder is not None]
    folders = [folder for folder in folders if not any(folder.is_relative_to(place) for place in installed)]
    for sheet in project.sheets.values():
        for quoted, plain in _INCLUDE_RE.findall("\n".join(sheet.directives())):
            name = Path((quoted or plain).replace("\\", "/"))
            if name.is_absolute() or ".." in name.parts:
                continue
            path = next((folder / name for folder in folders if (folder / name).is_file()), None)
            if path is not None:
                result.files.setdefault(name.as_posix(), path.read_bytes())


def is_simulated(symbol: SymbolDef) -> bool:
    """Return whether a symbol leaves anything in the netlist."""
    if symbol.behavior == BEHAVIOR:
        return False  # no other program understands our code blocks
    return bool(symbol.spice_template) or symbol.kind in (SymbolKind.DEVICE, SymbolKind.BLOCK)


# --------------------------------------------------------------------------- #
# Installed libraries
# --------------------------------------------------------------------------- #


def ltspice_libraries() -> list[Path]:
    """Return the ``lib`` folders of installed LTspice versions, newest first."""
    home = Path.home()
    places: list[str | Path] = [
        os.environ.get("LTSPICE_LIB", ""),
        Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local") / "LTspice/lib",
        home / "Documents/LTspice/lib",
        home / "Documents/LTspiceXVII/lib",
        home / "Library/Application Support/LTspice/lib",
        "C:/Program Files/LTC/LTspiceXVII/lib",
    ]
    return [path for path in (Path(place) for place in places if place) if (path / "sym").is_dir()]


def qspice_libraries() -> list[Path]:
    """Return the folders with the model files of QSPICE."""
    places: list[str | Path] = [os.environ.get("QSPICE_LIB", ""), Path(os.environ.get("PROGRAMFILES") or "C:/Program Files") / "QSPICE"]
    return [path for path in (Path(place) for place in places if place) if path.is_dir()]


@lru_cache(maxsize=16)
def file_index(root: Path, suffix: str) -> Mapping[str, Path]:
    """Return the files below ``root`` by lower-case relative path and by stem."""
    index: dict[str, Path] = {}
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if path.suffix.lower() == suffix:
                index[path.relative_to(root).with_suffix("").as_posix().lower()] = path
                index.setdefault(path.stem.lower(), path)
    return index


# --------------------------------------------------------------------------- #
# Parts of a fixed length
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Place:
    """Where a part of fixed length goes.

    Attributes:
        origin: Where its second pin is.
        turn: Quarter turns to the right, from pointing right, of the way to the first pin.
        lead: A wire from the pin that is not where ours is, if there is one.
    """

    origin: Point
    turn: int
    lead: tuple[Point, Point] | None


class Room:
    """Finds room for parts with two pins in programs where all such parts are 60 units long."""

    LENGTH = 60

    def __init__(self, sheet: Schematic) -> None:
        self._connectivity = sheet.connectivity()
        self._wires = WireIndex(sheet.wires.values())
        self._taken: dict[Point, int] = {}

    def _is_free(self, at: Point, net: Net) -> bool:
        """Tell whether nothing but a net is at a point; wires may cross there without a connection."""
        nets = {id(self._connectivity.net_of_wire(wire.id)) for wire in self._wires.at(at)}
        if (found := self._connectivity.net_at(at)) is not None:
            nets.add(id(found))
        return nets <= {id(net)} and self._taken.get(at, id(net)) == id(net)

    def of(self, part: Component) -> Place | None:
        """Return the place of a part whose pins are in a line, or None if there is none."""
        if len(part.symbol.pins) != 2:
            return None
        numbers = [pin.number for pin in part.symbol.ordered_pins]
        first, second = (part.pin_position(number) for number in numbers)
        way = first - second
        length = first.manhattan(second)
        if (way.x and way.y) or not length:
            return None
        turn = (0 if way.x > 0 else 2) if way.x else (1 if way.y > 0 else 3)
        ahead = Orientation(Rotation(turn))
        end = second + ahead.apply(Point(self.LENGTH, 0))
        if length >= self.LENGTH:
            return Place(second, turn, (end, first) if end != first else None)
        # Too short: one end sticks out, which must not touch anything else.
        start = first - ahead.apply(Point(self.LENGTH, 0))
        for origin, lead, number, step in ((second, (first, end), numbers[0], 1), (start, (second, start), numbers[1], -1)):
            net = self._connectivity.net_of_pin(part.id, number)
            points = [lead[0] + ahead.apply(Point(step * index, 0)) for index in range(1, self.LENGTH - length + 1)]
            if all(self._is_free(at, net) for at in points):
                self._taken |= dict.fromkeys(points, id(net))
                return Place(origin, turn, lead)
        return None
