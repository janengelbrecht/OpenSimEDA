"""Micro-Cap circuits: ``.cir``, with the drawing inside.

The file is a list of sections with settings. It brings the pins and shapes of
the parts it uses, so no library is needed to read it. Only basic parts can be
written; for the rest there is the SPICE netlist, which Micro-Cap reads too.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.model_maker import opamp
from core.models import (
    Component,
    Graphic,
    GraphicKind,
    Orientation,
    Pin,
    Point,
    Project,
    Rotation,
    Schematic,
    SymbolDef,
    SymbolKind,
    TextKind,
    format_spice_value,
    parse_spice_value,
)
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import (
    FET_TEMPLATE,
    ExportResult,
    ImportResult,
    ParseError,
    PartList,
    Room,
    read_text,
    used_model_cards,
    whole,
    wire_pieces,
)
from io_parsers.spice import ModelCard, Subcircuit, find_definition, parse_spice

_GRID = 10  # of ours, for one of Micro-Cap
_SHAPE = 8  # units of a shape for one of the grid


def is_microcap(text: str) -> bool:
    """Tell whether a text is a circuit of Micro-Cap, rather than a netlist."""
    head = text[:2000]
    return bool(re.search(r"^\s*\[main\]", head, re.IGNORECASE | re.MULTILINE)) and "micro-cap" in head.casefold()


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


@dataclass
class _Section:
    """A section: its settings in order, and lines of text after them."""

    name: str
    settings: list[tuple[str, str]] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    def get(self, key: str, default: str = "") -> str:
        """Return a setting without its quotes."""
        return next((value.strip().strip('"') for name, value in self.settings if name.casefold() == key.casefold()), default)

    def numbers(self, key: str) -> list[int]:
        """Return a setting that is a list of whole numbers."""
        return [whole(word) for word in self.get(key, "0").split(",") if word.strip()]

    def attributes(self) -> dict[str, str]:
        """Return the attributes of a part."""
        found: dict[str, str] = {}
        for key, value in self.settings:
            if key.upper() == "ONV":
                parts = value.split(",", 3)
                if len(parts) == 4:
                    found.setdefault(parts[2].strip().upper(), parts[3].strip())
        return found


def _sections(text: str) -> list[_Section]:
    sections: list[_Section] = []
    in_text = False
    for line in text.splitlines():
        match = re.fullmatch(r"\s*\[([^\]]+)\]\s*", line)
        if match is not None:
            sections.append(_Section(match[1].strip().casefold()))
            in_text = False
        elif not sections:
            if line.strip():
                raise ParseError("this is not a circuit of Micro-Cap", 1)
        elif in_text:
            sections[-1].lines.append(line)
        elif "=" in line:
            key, _, value = line.partition("=")
            sections[-1].settings.append((key.strip(), value))
            # What follows the length is the text itself.
            in_text = sections[-1].name == "text area" and key.strip().casefold() == "len"
    return sections


# --------------------------------------------------------------------------- #
# Kinds of parts
# --------------------------------------------------------------------------- #

# The beginnings of the names of pins, in the order of SPICE.
_TWO = (("plus", "pos", "+", "in"), ("minus", "neg", "-", "out"))
_NODES: dict[str, tuple[tuple[str, ...], ...]] = {
    "R": _TWO, "C": _TWO, "L": _TWO, "V": _TWO, "I": _TWO,
    "D": (("anode",), ("cathode",)),
    "Q": (("collector",), ("base",), ("emitter",), ("substrate",)),
    "M": (("drain",), ("gate",), ("source",), ("body", "bulk", "substrate")),
    "J": (("drain",), ("gate",), ("source",)),
}  # fmt: skip
_LETTERS = {
    "resistor": "R", "capacitor": "C", "inductor": "L", "diode": "D", "zener": "D", "schottky": "D", "battery": "V", "vspice": "V",
    "ispice": "I", "isource": "I", "voltage source": "V", "current source": "I", "sine source": "V", "pulse source": "V",
    "npn": "Q", "pnp": "Q", "npn4": "Q", "pnp4": "Q", "nmos": "M", "pmos": "M", "dnmos": "M", "dpmos": "M", "njfet": "J", "pjfet": "J",
    "subckt": "X", "opamp": "X",
}  # fmt: skip
_OWN_SHAPES = {"R": "resistor", "C": "capacitor", "L": "inductor", "D": "diode", "V": "voltage", "I": "current"}
_VALUE_KEYS = {"R": "RESISTANCE", "C": "CAPACITANCE", "L": "INDUCTANCE"}


@dataclass
class _Kind:
    """A kind of part that the file describes."""

    name: str
    definition: str
    shape: str
    pins: list[tuple[str, Point]]

    @classmethod
    def read(cls, section: _Section) -> _Kind:
        pins = []
        for key, value in section.settings:
            if key.casefold() != "pin":
                continue
            match = re.match(r'\s*"([^"]*)"\s*,(?:\s*[A-Za-z]\w*\s*,)?\s*(-?\d+)\s*,\s*(-?\d+)', value)
            if match is None:
                raise ParseError(f"a pin of {section.get('Name')} is not understood: {value[:40]}")
            pins.append((match[1], Point(int(match[2]) * _GRID, int(match[3]) * _GRID)))
        return cls(section.get("Name"), section.get("Definition"), section.get("Shape"), pins)

    @property
    def letter(self) -> str:
        """The letter of the element in SPICE, or nothing if there is none."""
        for word in (self.definition, self.name, self.shape):
            if letter := _LETTERS.get(word.casefold()):
                return letter
        return ""

    def order(self) -> list[int]:
        """Return the pins in the order of SPICE, as far as their names tell."""
        rest = list(range(len(self.pins)))
        found = []
        for names in _NODES.get(self.letter, ()):
            index = next((index for index in rest if self.pins[index][0].casefold().startswith(names)), None)
            if index is not None:
                rest.remove(index)
                found.append(index)
        return found + rest


# For files that leave them out, and for writing.
_STANDARD = {
    name: _Kind(name, definition, shape, [(first, Point(60, 0)), (second, Point(0, 0))])
    for name, definition, shape, first, second in (
        ("Resistor", "Resistor", "Resistor", "Plus", "Minus"), ("Capacitor", "Capacitor", "Capacitor", "Plus", "Minus"),
        ("Inductor", "Inductor", "Inductor", "Plus", "Minus"), ("Diode", "Diode", "Diode", "Anode", "Cathode"),
        ("Battery", "Battery", "Battery", "Plus", "Minus"), ("Voltage Source", "VSpice", "SPICE_V", "Plus", "Minus"),
        ("Sine Source", "Sine source", "Sine_Source", "Plus", "Minus"),
    )
} | {"Ground": _Kind("Ground", "Ground", "Ground", [("PinA", Point(0, 0))])}  # fmt: skip


class _Shapes:
    """The drawings of the parts."""

    def __init__(self, sections: Sequence[_Section]) -> None:
        self._sections = {section.get("Name").casefold(): section for section in sections}

    def graphics(self, name: str, depth: int = 0) -> list[Graphic]:
        """Return a shape; it may contain others."""
        section = self._sections.get(name.casefold())
        found: list[Graphic] = []
        if section is None or depth > 5:
            return found
        line: list[Point] = []
        for key, value in [*section.settings, ("", "")]:
            kind = key.casefold()
            if kind != "polyline" and line:
                if len(line) > 1:
                    found.append(Graphic(GraphicKind.POLYLINE, tuple(line)))
                line = []
            if kind == "root":
                inner = self.graphics(value.split(",")[0].strip().strip('"').removesuffix(".root"), depth + 1)
                shift, turn = self._placing(value)
                found += [_moved(item, shift, turn) for item in inner]
                continue
            points = self._points(value)
            if kind == "polyline":
                line += points
            elif kind == "line" and len(points) > 1:
                found.append(Graphic(GraphicKind.POLYLINE, tuple(points[:2])))
            elif kind in ("ellipse", "rectangle") and len(points) > 1:
                found.append(Graphic(GraphicKind.ELLIPSE if kind == "ellipse" else GraphicKind.RECTANGLE, tuple(points[:2])))
        return found

    @staticmethod
    def _points(value: str) -> list[Point]:
        try:
            numbers = [whole(word, _GRID / _SHAPE) for word in value.split(",") if word.strip()]
        except ValueError:
            return []
        return [Point(x, y) for x, y in zip(numbers[::2], numbers[1::2])]

    @staticmethod
    def _placing(value: str) -> tuple[Point, Orientation]:
        numbers = [int(word) for word in value.split(",")[1:] if re.fullmatch(r"\s*-?\d+\s*", word)]
        x, y, turn, *_ = [*numbers, 0, 0, 0]
        return Point(round(x * _GRID / _SHAPE), round(y * _GRID / _SHAPE)), _orientation(turn)


def _moved(item: Graphic, shift: Point, turn: Orientation) -> Graphic:
    return Graphic(item.kind, tuple(turn.apply(point) + shift for point in item.points), item.text, item.filled)


def _orientation(code: int) -> Orientation:
    """Translate the rotation of Micro-Cap: quarter turns to the right, and 4 for a flip upside down after that."""
    if code & 4:
        return Orientation(Rotation((2 - code) % 4), True)
    return Orientation(Rotation(code % 4))


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def _settings_of(card: ModelCard) -> Callable[[str, str], str]:
    return lambda key, default: card.params.get(key.lower(), default)


def _wave(card: ModelCard) -> str | None:
    """Translate the model of a sine or pulse source."""
    get = _settings_of(card)
    if card.kind.upper() == "SIN":
        offset, size, rate, phase = get("dc", "0"), get("a", "1"), get("f", "1meg"), get("ph", "0")
        return f"DC {offset} AC 1 SIN({offset} {size} {rate} 0 0 {phase})"
    if card.kind.upper() == "PUL":
        times = [get(key, default) for key, default in (("p1", "100n"), ("p2", "110n"), ("p3", "500n"), ("p4", "510n"), ("p5", "1u"))]
        try:
            p1, p2, p3, p4, p5 = map(parse_spice_value, times)
        except ValueError:
            return None
        spans = " ".join(format_spice_value(value, 9) for value in (p1, max(p2 - p1, 1e-12), max(p4 - p3, 1e-12), p3 - p2, p5))
        return f"PULSE({get('vzero', '0')} {get('vone', '5')} {spans})"
    return None


def _amplifier(card: ModelCard, name: str) -> str:
    """Make a model of an operational amplifier from that of Micro-Cap."""
    get = _settings_of(card)

    def number(key: str, default: float) -> float:
        try:
            return parse_spice_value(get(key, str(default)))
        except ValueError:
            return default

    gain = max(number("a", 2e5), 1)
    slew = min(number("srp", 5e5), number("srn", 5e5))
    return opamp(name, gbw=max(number("gbw", 1e6), 1), slew=max(slew, 1), gain_db=20 * math.log10(gain),
                 output_resistance=max(number("routdc", 75), 1), current_limit=max(number("iosc", 20e-3), 1e-6),
                 headroom_high=max(number("vcc", 15) - number("vps", 13), 0), headroom_low=max(number("vns", -13) - number("vee", -15), 0),
                 offset=number("voff", 0))  # fmt: skip


class _Reader:
    """Turns the sections of a file into a drawing."""

    def __init__(self, sections: Sequence[_Section], name: str, folder: Path) -> None:
        self._sheet = Schematic(name)
        self.result = ImportResult(Project.single(self._sheet))
        self.result.project.library_paths = [str(folder)]
        self._sections = sections
        self._parts = PartList(self.result, self._sheet)
        self._shapes = _Shapes([section for section in sections if section.name == "shapedef"])
        kinds = [_Kind.read(section) for section in sections if section.name == "compdef"]
        self._kinds = {kind.casefold(): item for kind, item in _STANDARD.items()} | {kind.name.casefold(): kind for kind in kinds}
        text = "\n".join("\n".join([*section.lines, ""]) for section in sections if section.name == "text area")
        self._definitions = parse_spice(self._translated(text), has_title=False)
        self._unknown: list[str] = []
        self._used: set[str] = set()

    @staticmethod
    def _translated(text: str) -> str:
        text = re.sub(r"(?im)^\s*\.define\s+(\S+)\s+(.+?)\s*$", r".param \1={\2}", text)
        return re.sub(r"(?m)^\s*;", "*", text)

    def read(self) -> ImportResult:
        """Translate everything."""
        comps: list[tuple[_Section, dict[str, str]]] = []
        for section in self._sections:
            if section.name == "comp":
                comps.append((section, {}))
            elif section.name == "attr" and comps:
                for key, value in section.attributes().items():
                    comps[-1][1].setdefault(key, value)
            elif section.name == "wire":
                x1, y1, x2, y2 = (value * _GRID for value in section.numbers("Grids"))
                if (x1, y1) != (x2, y2):
                    self._sheet.add_wire(Point(x1, y1), Point(x2, y2))
        for section, attributes in comps:
            self._add_part(section, attributes)
        for section in self._sections:
            if section.name == "grid text":
                self._add_text(section)
        self._add_directives()
        if self._unknown:
            self.result.warn(f"these parts have no counterpart in SPICE, and are not simulated: {', '.join(self._unknown[:12])}")
        return self.result

    # -- parts -------------------------------------------------------------- #

    def _add_part(self, section: _Section, attributes: Mapping[str, str]) -> None:
        kind = self._kinds.get(section.get("Name").casefold())
        reference = attributes.get("PART", "")
        if kind is None:
            self._unknown.append(reference or section.get("Name"))
            return
        x, y = section.numbers("Grid")[:2]
        position, orientation = Point(x * _GRID, y * _GRID), _orientation(int(section.get("Rot", "0")))
        if kind.definition.casefold() == "ground":
            for _, at in kind.pins:
                self._parts.add_ground(position + orientation.apply(at))
            return
        if kind.definition.casefold() in ("tie", "jumper") and attributes.get("PART"):
            for _, at in kind.pins:
                self._sheet.add_label(attributes["PART"], position + orientation.apply(at))
            return
        letter = kind.letter
        value, cards = self._value(letter, kind, attributes)
        order = kind.order()
        if letter == "X" and value and (definition := self._definitions.subcircuits().get(value.casefold())):
            # The pins of these are called as in the .subckt line.
            names = [name.casefold() for name, _ in kind.pins]
            ports = [port.casefold() for port in definition.ports]
            if sorted(names) == sorted(ports):
                order = [names.index(port) for port in ports]
        if letter == "X" and kind.definition.casefold() == "opamp":
            order = self._opamp_order(kind)
        numbers = {index: number for number, index in enumerate(order, start=1)}
        template = FET_TEMPLATE if letter == "M" and len(kind.pins) == 3 else ""
        pins = tuple(Pin(numbers[index], name, at) for index, (name, at) in enumerate(kind.pins))
        graphics = self._shapes.graphics(kind.shape) or _own_shape(letter, kind) or _outline([at for _, at in kind.pins])
        is_known = bool(letter) and bool(value)
        symbol = SymbolDef(kind.name or "part", letter or "X", pins, tuple(graphics), category="Micro-Cap", spice_template=template, models=cards,
                           kind=SymbolKind.DEVICE if pins else SymbolKind.GRAPHIC, reference_prefix=letter if letter != "X" else "U")  # fmt: skip
        part = Component(symbol, reference, position, orientation, value)
        part.enabled = is_known
        if package := attributes.get("PACKAGE"):
            part.attributes["Footprint"] = package
        self._parts.add(part)
        if not is_known:
            self._unknown.append(part.reference)

    @staticmethod
    def _opamp_order(kind: _Kind) -> list[int]:
        """Return the pins of an amplifier in the order: plus, minus, positive and negative supply, output."""
        names = [name.casefold() for name, _ in kind.pins]
        found = [next((index for index, name in enumerate(names) if name.startswith(start)), -1) for start in ("plus", "minus", "vcc", "vee", "out")]
        return [index for index in found if index >= 0] + [index for index in range(len(names)) if index not in found]

    def _value(self, letter: str, kind: _Kind, attributes: Mapping[str, str]) -> tuple[str, dict[str, str]]:
        """Return the value of a part, and the models it brings."""
        value = attributes.get(_VALUE_KEYS.get(letter, "VALUE"), "") or attributes.get("VALUE", "")
        model = attributes.get("MODEL", "")
        if letter in "RCL" and letter:
            return " ".join(filter(None, (value, model))), self._card(model)
        if letter in ("V", "I") and letter:
            card = self._definitions.models().get(model.casefold()) if model else None
            wave = _wave(card) if card is not None else None
            if wave is None and model and card is None:
                self.result.warn(f"{attributes.get('PART', '')}: the model {model} is not in the file")
            if kind.definition.casefold() == "battery" and value:
                value = f"DC {value}"
            return wave or value or "DC 0", {}
        name = model or attributes.get("NAME", "") or attributes.get("VALUE", "")
        card = self._definitions.models().get(name.casefold())
        if letter == "X" and kind.definition.casefold() == "opamp":
            if len(kind.pins) != 5:
                return "", {}
            if card is None:
                card = ModelCard.create(name or "OPAMP", "OPA", {})
            own = "OPA_" + re.sub(r"\W", "_", name or "OPAMP")
            return own, {own: _amplifier(card, own)}
        if letter == "D" and card is None and name:
            self.result.warn(f"{attributes.get('PART', '')}: the model {name} is not in the file; an ordinary diode is used")
            return name, {name: f".model {name} D"}
        if letter in ("Q", "M", "J") and card is None and name:
            base = {"Q": "NPN", "M": "NMOS", "J": "NJF"}[letter]
            is_p = "p" in (kind.name + kind.definition).casefold().replace("npn", "").replace("dpmos", "p")[:2]
            base = {"NPN": "PNP", "NMOS": "PMOS", "NJF": "PJF"}[base] if is_p else base
            self.result.warn(f"{attributes.get('PART', '')}: the model {name} is not in the file; an ordinary {base} is used")
            return name, {name: f".model {name} {base}"}
        if letter == "X" and name.casefold() not in self._definitions.subcircuits():
            return "", {}
        return name, self._card(name)

    def _card(self, name: str) -> dict[str, str]:
        text = find_definition(self._definitions, name) if name else None
        if text is None:
            return {}
        self._used.add(name.casefold())
        return {name: text}

    # -- texts -------------------------------------------------------------- #

    def _add_text(self, section: _Section) -> None:
        text = section.get("Text").replace("\\n", "\n")
        x, y = section.numbers("Grid")[:2]
        at = Point(x * _GRID, y * _GRID)
        if not text.strip():
            return
        if text.lstrip().startswith("."):
            self._sheet.add_text(self._translated(text), at, TextKind.DIRECTIVE)
        elif re.fullmatch(r"\S+", text) and self._is_connected(at):
            self._sheet.add_label(text, at)
        else:
            self._sheet.add_text(text, at, TextKind.COMMENT)

    def _is_connected(self, at: Point) -> bool:
        if any(wire.contains(at) for wire in self._sheet.wires.values()):
            return True
        return any(at == position for part in self._sheet.components.values() for _, position in part.pin_positions())

    def _add_directives(self) -> None:
        box = self._sheet.bounds()
        at = Point(box.left, box.bottom + 60).snapped() if box is not None else Point(0, 0)
        lines = [line for item in self._definitions.items if self._is_wanted(item) for line in item.lines()]
        lines = [line for line in lines if line.strip() and not line.lstrip().startswith("*")]
        analyses = [line for section in self._sections if section.name == "limits" if (line := _analysis(section))]
        # What is written in full says more than the settings, which lack the number of points.
        written = {line.split()[0].casefold() for line in lines}
        analyses = [line for line in analyses if line.split()[0] not in written]
        for text in ("\n".join(lines), "\n".join(dict.fromkeys(analyses))):
            if text:
                self._sheet.add_text(text, at)
                at += Point(0, 20 * (text.count("\n") + 2))

    def _is_wanted(self, item: object) -> bool:
        """Tell whether a definition is of use: not if a part has it, or if it is only for Micro-Cap."""
        if isinstance(item, ModelCard) and item.kind.upper() in ("SIN", "PUL", "OPA", "RES", "CAP", "IND"):
            return False
        return not (isinstance(item, ModelCard | Subcircuit) and item.name.casefold() in self._used)


def _own_shape(letter: str, kind: _Kind) -> list[Graphic]:
    """Return our drawing of a part whose file relies on the library of Micro-Cap, or nothing if it does not fit."""
    symbol = BUILTIN_SYMBOLS.get(_OWN_SHAPES.get(letter, ""))
    if symbol is None or len(kind.pins) != 2:
        return []
    ours = [pin.position for pin in sorted(symbol.pins, key=lambda pin: pin.number)]
    theirs = [kind.pins[index][1] for index in kind.order()]
    for turn in Rotation:
        a, b = (Orientation(turn).apply(at) for at in ours)
        extra = (theirs[1] - theirs[0]) - (b - a)
        along = b - a
        # The same direction, with room for leads of the same length at both ends.
        if along.x * extra.y != along.y * extra.x or along.x * extra.x + along.y * extra.y < 0:
            continue
        shift = theirs[0] - a + Point(extra.x // 2, extra.y // 2)
        found = [_moved(item, shift, Orientation(turn)) for item in symbol.graphics]
        ends = zip(theirs, (a + shift, b + shift))
        return found + [Graphic(GraphicKind.POLYLINE, (outer, inner)) for outer, inner in ends if outer != inner]
    return []


def _outline(pins: Sequence[Point]) -> list[Graphic]:
    """Return a box for a part without a drawing."""
    if len(pins) == 2:
        a, b = pins
        third = Point((b.x - a.x) // 3, (b.y - a.y) // 3)
        side = Point(-third.y // 2, third.x // 2)
        corners = (a + third + side, b - third + side, b - third - side, a + third - side, a + third + side)
        return [Graphic(GraphicKind.POLYLINE, (a, a + third)), Graphic(GraphicKind.POLYLINE, corners), Graphic(GraphicKind.POLYLINE, (b - third, b))]
    xs, ys = [pin.x for pin in pins] or [0], [pin.y for pin in pins] or [0]
    return [Graphic(GraphicKind.RECTANGLE, (Point(min(xs), min(ys)), Point(max(max(xs), min(xs) + 20), max(max(ys), min(ys) + 20))))]


def _analysis(section: _Section) -> str:
    """Return an analysis as in SPICE, or nothing."""
    kind = section.get("Analysis").casefold()
    try:
        if kind == "transient":
            # The end comes first, then the start.
            times = [parse_spice_value(word) for word in section.get("TRange").split(",") if word.strip()]
            if not times or times[0] <= 0:
                return ""
            step = parse_spice_value(section.get("TStep", "0") or "0") or times[0] / 1000
            start = f" {format_spice_value(times[1])}" if len(times) > 1 and times[1] > 0 else ""
            return f".tran {format_spice_value(step)} {format_spice_value(times[0])}{start}"
        if kind == "ac":
            last, first, *_ = [parse_spice_value(word) for word in section.get("FRange").split(",") if word.strip()]
            return f".ac dec 50 {format_spice_value(first)} {format_spice_value(last)}" if 0 < first < last else ""
    except ValueError:
        return ""
    return ""


def read_text_project(text: str, name: str, folder: Path) -> ImportResult:
    """Read a circuit from its text.

    Raises:
        ParseError: if it is not a valid circuit.
    """
    try:
        return _Reader(_sections(text), name, folder).read()
    except (ValueError, IndexError) as exc:
        raise ParseError(f"{name} is damaged: {exc}") from exc


def read_project(path: Path) -> ImportResult:
    """Read a circuit file."""
    text = read_text(path)
    if not is_microcap(text):
        raise ParseError(f"{path.name} is not a circuit of Micro-Cap")
    return read_text_project(text, path.stem, path.parent)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

_WRITTEN = {"R": "Resistor", "C": "Capacitor", "L": "Inductor", "D": "Diode", "V": "Voltage Source"}


def _rows(name: str, *settings: tuple[str, object]) -> Iterator[str]:
    yield f"[{name}]"
    for key, value in settings:
        yield f"{key}={value}"
    yield ""


def export_project(project: Project, name: str) -> ExportResult:
    """Return the circuit file with the basic parts of the top level.

    The rest is left out, with a warning. ``name`` gets ``.cir`` if it has no suffix.
    """
    result = ExportResult()
    sheet = project.root_sheet
    lines = [*_rows("Main", ("FileType", "CIR"), ("Version", "12.00"), ("Program", "Micro-Cap"))]
    body: list[str] = []
    used: set[str] = set()
    left_out: list[str] = []
    ours: list[Component] = []

    places = Room(sheet)

    def cell(value: int) -> int:
        return round(value / _GRID)

    def wire(a: Point, b: Point) -> None:
        body.extend(_rows("Wire", ("Grids", f"{cell(a.x)},{cell(a.y)},{cell(b.x)},{cell(b.y)}")))

    points = [point for item in sheet.wires.values() for point in (item.start, item.end)]
    points += [at for part in sheet.components.values() for _, at in part.pin_positions()]
    if any(point.x % _GRID or point.y % _GRID for point in points):
        result.warn("the drawing is not on the grid, so connections may be lost in Micro-Cap")
    for part in sheet.components.values():
        if part.symbol.kind is SymbolKind.GROUND:
            used.add("Ground")
            body += _rows("Comp", ("Name", "Ground"), ("Grid", f"{cell(part.position.x)},{cell(part.position.y)}"), ("Rot", 1))
            continue
        kind = _WRITTEN.get(part.symbol.prefix.upper())
        can_write = kind is not None and part.enabled and part.symbol.kind is SymbolKind.DEVICE
        place = places.of(part) if can_write and not part.symbol.spice_template else None
        if kind is None or place is None:
            left_out.append(part.reference)
            continue
        used.add(kind)
        ours.append(part)
        body += _rows("Comp", ("Name", kind), ("Grid", f"{cell(place.origin.x)},{cell(place.origin.y)}"), *([("Rot", place.turn)] if place.turn else []))
        key = {"D": "MODEL", "V": "VALUE"}.get(part.symbol.prefix.upper()) or _VALUE_KEYS[part.symbol.prefix.upper()]
        for index, (title, text) in enumerate((("PART", part.reference), (key, " ".join(part.value.split())))):
            body += _rows("Attr", ("ONV", f"8,{-25 - 14 * index},{title},{text}"), ("Style", 8192))
        if place.lead is not None:
            wire(*place.lead)
    for start, end, _ in wire_pieces(sheet):
        wire(start, end)
    for label in sheet.labels.values():
        body += _rows("Grid Text", ("Text", f'"{label.name}"'), ("Grid", f"{cell(label.position.x)},{cell(label.position.y)}"), ("CBorder", "NONE"))
    texts = [text for text in sheet.directives() if text.strip()]
    for kind in sorted(used):
        lines += _definition(_STANDARD[kind])
    cards = used_model_cards(project, ours)
    analyses = _limits(texts)
    models = "\n".join([*texts, *cards])
    lines += [*body, *_rows("Section", ("Name", f'"{Path(name).stem}"'), ("Type", "Main"))]
    if models:
        lines += ["[Text Area]", "Section=0", "Page=2", f"Len={len(models)}", *filter(str.strip, models.splitlines()), ""]
    lines += analyses
    if left_out:
        names = ", ".join(left_out[:12]) + (" ..." if len(left_out) > 12 else "")
        result.warn(f"only R, C, L, D and V can be written for Micro-Cap; export a SPICE netlist to take these along: {names}")
    result.files[name if name.lower().endswith(".cir") else f"{name}.cir"] = "\r\n".join(lines).encode("cp1252", "replace")
    return result


def _definition(kind: _Kind) -> Iterator[str]:
    pins = [("Pin", f'"{name}",{at.x // _GRID},{at.y // _GRID},0,0') for name, at in kind.pins]
    yield from _rows("compdef", ("Name", kind.name), ("Definition", kind.definition), ("Shape", kind.shape), ("PinCnt", len(pins)), *pins)


def _limits(texts: Sequence[str]) -> list[str]:
    """Return the settings for the analyses in the directives."""
    counts: dict[str, int] = defaultdict(int)
    lines: list[str] = []
    for line in "\n".join(texts).splitlines():
        words = line.split()
        card = words[0].lower() if words else ""
        counts[card] += 1
        if card == ".tran" and counts[card] == 1 and len(words) > 1:
            times = [word for word in words[1:] if not word[0].isalpha()]
            step, stop = (times[0], times[1]) if len(times) > 1 else ("0", times[0])
            start = f",{times[2]}" if len(times) > 2 else ""
            lines += _rows("Limits", ("Analysis", "Transient"), ("TRange", f'"{stop}{start}"'), ("TStep", f'"{step}"'))
        elif card == ".ac" and counts[card] == 1 and len(words) > 4:
            lines += _rows("Limits", ("Analysis", "AC"), ("FRange", f'"{words[4]},{words[3]}"'))
    return lines
