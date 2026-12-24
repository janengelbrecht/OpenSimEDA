"""Qucs-S schematics: ``.sch``.

Parts that we have too are translated both ways. A part without a counterpart
in Qucs-S becomes a subcircuit there, with our drawing as its symbol and a
SPICE file inside. Lines of a file that we do not understand are kept, and
written back unchanged.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from core.models import (
    Component,
    Connectivity,
    Graphic,
    GraphicKind,
    Orientation,
    Pin,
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
    format_spice_value,
    parse_spice_value,
)
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import (
    ExportResult,
    ImportResult,
    ParseError,
    PartList,
    Room,
    SheetNames,
    add_missing_ports,
    bundle_includes,
    expand_to_subcircuit,
    is_simulated,
    load_origin,
    read_text,
    safe_file_name,
    save_origin,
    used_model_cards,
    whole,
    wire_pieces,
)
from io_parsers.spice import SpiceFile, find_definition, load_library, parse_spice

ORIGIN = "_qucs"
_HEADER = "<Qucs Schematic 25.1.2>"
_UNIT_RE = re.compile(
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:(T|G|M|k|K|m|u|\u00b5|\u03bc|n|p|f|a)(?=$|Ohm|ohm|V|A|F|H|s|S|W|\u03a9))?"
    r"\s*(?:Ohm|ohm|\u03a9|Hz|V|A|F|H|s|S|W|m|K|%|\u00b0)?"
)
_SCALE = {"M": "Meg", "K": "k", "\u00b5": "u", "\u03bc": "u", "a": "e-18"}


def spice_value(text: str) -> str:
    """Translate a value such as ``1 MOhm``; names and formulas get braces."""
    text = text.strip()
    if match := _UNIT_RE.fullmatch(text.replace("MHz", "M").replace("GHz", "G").replace("kHz", "k").replace("mHz", "m")):
        return match[1] + _SCALE.get(match[2] or "", match[2] or "")
    try:
        parse_spice_value(text)
        return text
    except ValueError:
        return text if not text or text[0] in "{'\"" else f"{{{text}}}"


@dataclass(frozen=True)
class _Item:
    """A line of the section with components."""

    line: str
    model: str
    name: str
    state: int  # 0 is off, 1 on, 2 a short circuit
    position: Point
    mirrored: bool
    turns: int  # to the left, after the mirroring
    props: tuple[str, ...]

    def prop(self, index: int, default: str = "") -> str:
        return self.props[index] if index < len(self.props) and self.props[index] else default

    def value(self, index: int, default: str = "0") -> str:
        """Return a property as a value of SPICE."""
        return spice_value(self.prop(index, default))

    @property
    def orientation(self) -> Orientation:
        if self.mirrored:  # Qucs mirrors top to bottom
            return Orientation(Rotation((2 - self.turns) % 4), True)
        return Orientation(Rotation(-self.turns % 4))

    @property
    def text(self) -> str:
        """The lines of a part that is written as in SPICE."""
        return " ".join(re.sub(r"^\s*\+", " ", prop).strip() for prop in self.props if prop.strip())


_ITEM_RE = re.compile(r"<(\S+)\s+(\S+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(\d+)\s+(\d+)\s*(.*)>\s*$")


def _unescape(text: str) -> str:
    return text.replace("\\n", "\n").replace("''", '"')


def _escape(text: str) -> str:
    return '"' + text.replace('"', "''").replace("\n", "\\n") + '"'


def _item(line: str) -> _Item:
    match = _ITEM_RE.match(line)
    if match is None:
        raise ParseError(f"a component is not understood: {line[:60]}")
    model, name, flags, x, y, _, _, mirrored, turns, rest = match.groups()
    props = tuple(_unescape(prop) for prop in re.findall(r'"([^"]*)"', rest))
    return _Item(line, model, "" if name == "*" else name, int(flags) & 3, Point(whole(x), whole(y)), mirrored == "1", int(turns) % 4, props)


# --------------------------------------------------------------------------- #
# Symbols with the pins where Qucs has them
# --------------------------------------------------------------------------- #


def _line(*coords: int) -> Graphic:
    return Graphic(GraphicKind.POLYLINE, tuple(Point(x, y) for x, y in zip(coords[::2], coords[1::2])))


def _solid(*coords: int) -> Graphic:
    return replace(_line(*coords), filled=True)


def _symbol(name: str, letter: str, pins: Sequence[tuple[str, int, int]], *graphics: Graphic, **more: object) -> SymbolDef:
    numbered = tuple(Pin(number, title, Point(x, y)) for number, (title, x, y) in enumerate(pins, start=1))
    symbol = SymbolDef(f"qucs_{name}", letter, numbered, graphics, category="Qucs-S")
    return replace(symbol, **more)  # type: ignore[arg-type]


_BAR = (_line(-30, 0, -14, 0), _line(-14, -14, -14, 14))
_BJT_PINS = (("C", 0, -30), ("B", -30, 0), ("E", 0, 30))
_FET_PINS = (("D", 0, -30), ("G", -30, 0), ("S", 0, 30))
_BJT = (*_BAR, _line(-14, -6, 0, -18, 0, -30), _line(-14, 6, 0, 18, 0, 30))
_MOS = (_line(-30, 0, -18, 0), _line(-18, -12, -18, 12), _line(-13, -16, -13, 16), _line(-13, -11, 0, -11, 0, -30),
        _line(-13, 11, 0, 11, 0, 30))  # fmt: skip
_JFET = (_line(-30, 0, -13, 0), _line(-13, -16, -13, 16), _line(-13, -10, 0, -10, 0, -30), _line(-13, 10, 0, 10, 0, 30))
_IN, _OUT = (_solid(-13, 0, -5, -3, -5, 3, -13, 0), _line(-13, 0, 0, 0)), (_solid(-1, 0, -9, -3, -9, 3, -1, 0), _line(-13, 0, 0, 0))


def _transistor(kind: str, is_p: bool, bulk: bool = False) -> SymbolDef:
    name = f"{'p' if is_p else 'n'}{kind}"
    if kind == "bjt":
        arrow = _solid(-13, 7, -4, 9, -9, 15, -13, 7) if is_p else _solid(-1, 17, -10, 15, -5, 9, -1, 17)
        return _symbol(name, "Q", _BJT_PINS, *_BJT, arrow, reference_prefix="T")
    arrow_out = _OUT if is_p else _IN
    if kind == "jfet":
        return _symbol(name, "J", _FET_PINS, *_JFET, _solid(-20, 0, -28, -3, -28, 3, -20, 0), reference_prefix="J")
    if bulk:
        return _symbol(f"{name}4", "M", (*_FET_PINS, ("B", 20, 0)), *_MOS, *arrow_out, _line(0, 0, 20, 0), reference_prefix="T")
    return _symbol(name, "M", _FET_PINS, *_MOS, *arrow_out, _line(0, 0, 0, 11), reference_prefix="T",
                   spice_template="$ref $n1 $n2 $n3 $n3 $value $params")  # fmt: skip


_BOX = (_line(-20, -36, 20, -36, 20, 36, -20, 36, -20, -36), _line(-30, -30, -10, -30, -10, -12), _line(-30, 30, -10, 30, -10, 12),
        _line(30, -30, 12, -30, 12, -14), _line(30, 30, 12, 30, 12, 14))  # fmt: skip
_SOURCE4 = (*_BOX, _line(12, -14, 20, 0, 12, 14, 4, 0, 12, -14))
_IDEAL = (*_BOX, _line(-10, -12, -5, -6, -10, 0, -5, 6, -10, 12), _line(12, -14, 7, -7, 12, 0, 7, 7, 12, 14), _line(0, -14, 0, 14))
_CORNERS = (("1", -30, -30), ("2", 30, -30), ("3", 30, 30), ("4", -30, 30))
_RELAY = (*_BOX, _line(12, -14, 2, 10), _line(-10, -12, -10, 12))


def _placeholder(name: str) -> SymbolDef:
    box = Graphic(GraphicKind.RECTANGLE, (Point(-20, -20), Point(20, 20)))
    text = Graphic(GraphicKind.TEXT, (Point(0, 0),), name)
    return SymbolDef(name, "", (), (box, text), kind=SymbolKind.GRAPHIC, category="Qucs-S", reference_prefix="X")


# --------------------------------------------------------------------------- #
# Models of transistors and diodes, which are lists of numbers in Qucs
# --------------------------------------------------------------------------- #

_DIODE = "is n cjo m vj fc - isr nr rs tt ikf kf af - bv ibv - xti eg - trs - - - - - area".split()
_BIPOLAR = ("- is nf nr ikf ikr vaf var ise ne isc nc bf br rbm irb rc re rb cje vje mje cjc vjc mjc xcjc cjs vjs mjs fc tf xtf vtf itf tr"
            " - kf af - - - - ptf xtb xti eg - area").split()  # fmt: skip
_FET = ("- vto kp gamma phi lambda rd rs rg is n #w #l ld tox cgso cgdo cgbo cbd cbs pb mj fc cjsw mjsw tt nsub nss tpg uo rsh nrd nrs cj js"
        " #ad #as #pd #ps kf af").split()  # fmt: skip
_JUNCTION = "- vto beta lambda rd rs is n isr - cgs cgd pb fc".split()
# Where 0 is a value of its own. For others, it means that there is no such effect.
_ZERO_COUNTS = {"m", "mje", "mjc", "mjs", "mj", "mjsw", "xti", "vto", "xtb"}
# Of the MOSFETs, those that level 1 of ngspice has not got.
_UNKNOWN = {"rg", "n", "tt", "nrd", "nrs"}


def _card(name: str, kind: str, keys: Sequence[str], item: _Item) -> tuple[str, dict[str, str]]:
    """Return a ``.model`` line, and what belongs to the part itself."""
    model, own = [], {}
    for key, prop in zip(keys, item.props):
        value = spice_value(prop)
        try:
            is_zero = parse_spice_value(value) == 0
        except ValueError:
            is_zero = not value
        if key == "-" or (is_zero and key not in _ZERO_COUNTS):
            continue
        if key.startswith("#"):
            own[key[1:]] = value
        elif key == "area":
            if value not in ("1", "1.0"):
                own["area"] = value
        elif kind not in ("NMOS", "PMOS") or key not in _UNKNOWN:
            model.append(f"{key}={value}")
    return f".model {name} {kind}({' '.join(model)})", own


# --------------------------------------------------------------------------- #
# Parts
# --------------------------------------------------------------------------- #


@dataclass
class _Part:
    """What a component of Qucs is with us.

    Attributes:
        turn: Quarter turns of our symbol that put its pins where Qucs has them.
    """

    symbol: SymbolDef
    value: str = ""
    params: dict[str, str] = field(default_factory=dict)
    turn: int = 0


_Maker = Callable[[_Item], _Part]


def _ours(name: str, turn: int, value: Callable[[_Item], str]) -> _Maker:
    return lambda item: _Part(BUILTIN_SYMBOLS[name], value(item), turn=turn)


def _sine(item: _Item) -> str:
    size, rate, phase, damping, offset, delay = (item.value(index) for index in range(6))
    rate = rate if item.prop(1) else "1k"
    return f"DC {offset} AC {size} {phase} SIN({offset} {size} {rate} {delay} {damping} {phase})"


def _minus(first: str, *others: str) -> str:
    """Return a difference, worked out if there are only numbers."""
    try:
        return format_spice_value(parse_spice_value(first) - sum(map(parse_spice_value, others)))
    except ValueError:
        return "{" + "-".join(f"({text.strip('{}')})" for text in (first, *others)) + "}"


def _pulse(item: _Item) -> str:
    low, high, start, stop, rise, fall = (item.value(index) for index in range(6))
    return f"PULSE({low} {high} {start} {rise} {fall} {_minus(stop, start, rise, fall)})"


def _square(item: _Item) -> str:
    high, on, off, rise, fall, delay, low = (item.value(index) for index in range(7))
    period = _minus(on, _minus("0", off))
    return f"PULSE({low} {high} {delay} {rise} {fall} {_minus(on, rise, fall)} {period})"


def _capacitor(item: _Item) -> _Part:
    start = item.prop(1)
    return _Part(BUILTIN_SYMBOLS["capacitor"], item.value(0), {"ic": spice_value(start)} if start else {}, 3)


def _inductor(item: _Item) -> _Part:
    start = item.prop(1)
    return _Part(BUILTIN_SYMBOLS["inductor"], item.value(0), {"ic": spice_value(start)} if start else {}, 3)


def _diode(item: _Item) -> _Part:
    name = f"D_{_safe(item.name)}"
    card, own = _card(name, "D", _DIODE, item)
    params = {own["area"]: ""} if "area" in own else {}
    return _Part(replace(BUILTIN_SYMBOLS["diode"], models={name: card}), name, params, 1)


def _bipolar(item: _Item) -> _Part:
    is_p = item.prop(0).lower() == "pnp"
    name = f"Q_{_safe(item.name)}"
    card, own = _card(name, "PNP" if is_p else "NPN", _BIPOLAR, item)
    params = {own["area"]: ""} if "area" in own else {}
    return _Part(replace(_transistor("bjt", is_p), models={name: card}), name, params)


def _bipolar4(item: _Item) -> _Part:
    part = _bipolar(item)
    pins = (*part.symbol.pins, Pin(4, "S", Point(30, 0)))
    part.symbol = replace(part.symbol, pins=pins, graphics=(*part.symbol.graphics, _line(-14, 0, 30, 0)))
    return part


def _mosfet(item: _Item) -> _Part:
    is_p = item.prop(0).lower() in ("pfet", "pmos")
    name = f"M_{_safe(item.name)}"
    card, own = _card(name, "PMOS" if is_p else "NMOS", _FET, item)
    return _Part(replace(_transistor("mos", is_p, item.model == "MOSFET"), models={name: card}), name, own)


def _junction(item: _Item) -> _Part:
    is_p = item.prop(0).lower() == "pfet"
    name = f"J_{_safe(item.name)}"
    card, _ = _card(name, "PJF" if is_p else "NJF", _JUNCTION, item)
    return _Part(replace(_transistor("jfet", is_p), models={name: card}), name)


def _opamp(item: _Item) -> _Part:
    triangle = (_line(-20, -30, -20, 30, 28, 0, -20, -30), _line(-30, 20, -20, 20), _line(-30, -20, -20, -20), _line(28, 0, 40, 0),
                _line(-16, 20, -10, 20), _line(-16, -20, -10, -20), _line(-13, -23, -13, -17))  # fmt: skip
    symbol = _symbol("opamp", "", (("-", -30, 20), ("+", -30, -20), ("OUT", 40, 0)), *triangle, reference_prefix="OP",
                     default_params={"g": "1e6", "umax": "15"},
                     spice_template="B_${ref} $n3 0 V=($p_umax)*tanh(($p_g)*V($n2,$n1)/($p_umax))")  # fmt: skip
    return _Part(symbol, "", {"g": _bare(item.value(0, "1e6")), "umax": _bare(item.value(1, "15"))})


def _bare(text: str) -> str:
    return text.removeprefix("{").removesuffix("}")


_SOURCE_NODES = {"VCVS": ("E", "2 3 1 4"), "VCCS": ("G", "2 3 1 4"), "CCVS": ("H", "2 3"), "CCCS": ("F", "2 3")}


def _controlled(item: _Item) -> _Part:
    letter, nodes = _SOURCE_NODES[item.model]
    used = " ".join(f"$n{number}" for number in nodes.split())
    if letter in "EG":
        template = f"{letter}_${{ref}} {used} $value"
    else:
        template = f"V_${{ref}} $n1 $n4 0\n{letter}_${{ref}} {used} V_${{ref}} $value"
    symbol = _symbol(item.model.lower(), "", _CORNERS, *_SOURCE4, spice_template=template, reference_prefix="SRC")
    return _Part(symbol, item.value(0, "1"))


def _transformer(item: _Item) -> _Part:
    template = ("V_${ref} $n3 ${ref}_x 0\nE_${ref} $n2 ${ref}_x $n1 $n4 {1/($value)}\nF_${ref} $n1 $n4 V_${ref} {1/($value)}")  # fmt: skip
    return _Part(_symbol("transformer", "", _CORNERS, *_IDEAL, spice_template=template, reference_prefix="Tr"), _bare(item.value(0, "1")))


def _relay(item: _Item) -> _Part:
    name = f"S_{_safe(item.name)}"
    values = [item.value(index, default) for index, default in enumerate(("0.5", "0.1", "0", "1e12"))]
    # ngspice needs some resistance.
    ron = "1u" if values[2] in ("0", "0.0") else values[2]
    card = f".model {name} SW(VT={values[0]} VH={values[1]} RON={ron} ROFF={values[3]})"
    symbol = _symbol("relay", "", _CORNERS, *_RELAY, spice_template="S_${ref} $n2 $n3 $n1 $n4 $value", models={name: card},
                     reference_prefix="S")  # fmt: skip
    return _Part(symbol, name)


def _timed_switch(item: _Item) -> _Part:
    name = f"S_{_safe(item.name)}"
    level = 1 if item.prop(0).lower() == "on" else 0
    corners = [f"0 {level}"]
    for time in filter(None, map(str.strip, item.prop(1, "1 ms").split(";"))):
        now = spice_value(time)
        corners += [f"{now} {level}", f"{_minus(now, '-1n')} {1 - level}"]
        level = 1 - level
    ron = "1u" if item.value(2) in ("0", "0.0") else item.value(2)
    card = f".model {name} SW(VT=0.5 VH=0 RON={ron} ROFF={item.value(3, '1e12')})"
    template = f"V_${{ref}} ${{ref}}_c 0 PWL({' '.join(corners)})\nS_${{ref}} $n1 $n2 ${{ref}}_c 0 $value"
    symbol = _symbol("switch", "", (("1", -30, 0), ("2", 30, 0)), _line(-30, 0, -15, 0, 15, -12), _line(15, 0, 30, 0),
                     spice_template=template, models={name: card}, reference_prefix="S")  # fmt: skip
    return _Part(symbol, name)


def _potentiometer(item: _Item) -> _Part:
    ours = BUILTIN_SYMBOLS["potentiometer"]
    places = {1: Point(0, -40), 2: Point(0, 40), 3: Point(20, 0)}
    pins = tuple(replace(pin, position=places[pin.number]) for pin in ours.pins)
    symbol = replace(ours, name="qucs_potentiometer", pins=pins, graphics=(*ours.graphics, _line(0, -40, 0, -30), _line(0, 30, 0, 40)))
    try:
        position = parse_spice_value(item.value(1)) / parse_spice_value(item.value(4, "240"))
    except (ValueError, ZeroDivisionError):
        position = 0.5
    return _Part(symbol, item.value(0, "10k"), {"position": format_spice_value(min(max(position, 0), 1))}, 3)


def _gate(item: _Item) -> _Part | None:
    if item.prop(0, "2") != "2":
        return None
    ours = BUILTIN_SYMBOLS[item.model.lower()]
    places = {1: Point(-30, 10), 2: Point(-30, -10), 3: Point(30, 0)}
    return _Part(replace(ours, name=f"qucs_{ours.name}", pins=tuple(replace(pin, position=places[pin.number]) for pin in ours.pins)),
                 ours.default_value)  # fmt: skip


def _written(name: str, turn: int) -> _Maker:
    """Make a part of which the properties are the text of its line in SPICE."""
    return lambda item: _Part(BUILTIN_SYMBOLS[name], item.text, turn=turn)


def _written_simple(name: str, turn: int) -> _Maker:
    return lambda item: _Part(BUILTIN_SYMBOLS[name], " ".join(filter(None, item.props[:5])), turn=turn)


def _written_fet(kind: str, is_p: bool) -> _Maker:
    return lambda item: _Part(_transistor(kind, is_p, kind == "mos"), item.text)


def _formula(name: str, turn: int, letter: str) -> _Maker:
    return lambda item: _Part(BUILTIN_SYMBOLS[name], f"{letter}={item.text}", turn=turn)


def _paired(count: int, reach: int) -> list[Point]:
    """Return the pins of boxes that Qucs makes: left and right in turn."""
    top = 15 - (30 * ((count - 1) // 2) + 15)
    return [Point(reach if index % 2 else -reach, top + 60 * (index // 2)) for index in range(count)]


def _boxed(name: str, letter: str, titles: Sequence[str], reach: int = 30) -> SymbolDef:
    places = _paired(len(titles), reach)
    box = Rect.around(places or [Point(0, 0)])
    inside = Rect(-reach + 13, box.top - 20, reach - 13, box.bottom + 20)
    graphics = [Graphic(GraphicKind.RECTANGLE, inside.corners())]
    graphics += [_line(at.x, at.y, at.x - (13 if at.x > 0 else -13), at.y) for at in places]
    pins = [(title, at.x, at.y) for title, at in zip(titles, places)]
    return replace(_symbol(name, letter, pins, *graphics), name=name)


def _generic(item: _Item) -> _Part | None:
    count, letter = item.prop(0, "3"), item.prop(1, "X")[:1].upper()
    if not count.isdigit() or not letter.isalpha():
        return None
    symbol = _boxed(f"spice_{letter}{count}", letter, [str(number + 1) for number in range(int(count))], 40)
    return _Part(symbol, f"{item.prop(2)} {item.prop(3)}".strip())


_PARTS: dict[str, Callable[[_Item], _Part | None]] = {
    "R": _ours("resistor", 3, lambda item: item.value(0, "50")),
    "C": _capacitor,
    "L": _inductor,
    "DCBlock": _ours("capacitor", 3, lambda item: item.value(0, "1u")),
    "DCFeed": _ours("inductor", 3, lambda item: item.value(0, "1u")),
    "IProbe": _ours("voltage", 3, lambda item: "0"),
    "Vdc": _ours("voltage", 1, lambda item: f"DC {item.value(0, '1')}"),
    "Idc": _ours("current", 3, lambda item: f"DC {item.value(0, '1m')}"),
    "Vac": _ours("voltage", 1, _sine),
    "Iac": _ours("current", 3, _sine),
    "Vpulse": _ours("voltage", 1, _pulse),
    "Ipulse": _ours("current", 3, _pulse),
    "Vrect": _ours("voltage", 1, _square),
    "Irect": _ours("current", 1, _square),
    "Diode": _diode, "_BJT": _bipolar, "BJT": _bipolar4, "_MOSFET": _mosfet, "MOSFET": _mosfet, "JFET": _junction,
    "OpAmp": _opamp, "VCVS": _controlled, "VCCS": _controlled, "CCVS": _controlled, "CCCS": _controlled,
    "Tr": _transformer, "Relais": _relay, "Switch": _timed_switch, "potentiometer": _potentiometer,
    "AND": _gate, "OR": _gate, "NAND": _gate, "NOR": _gate, "XOR": _gate, "XNOR": _gate,
    "R_SPICE": _written_simple("resistor", 3), "C_SPICE": _written_simple("capacitor", 1), "L_SPICE": _written_simple("inductor", 3),
    "S4Q_V": _written("voltage", 1), "S4Q_I": _written("current", 1), "vPWL": _written("voltage", 1), "iPWL": _written("current", 3),
    "src_eqndef": _formula("bvoltage", 1, "V"), "S4Q_Ieqndef": _formula("bcurrent", 1, "I"),
    "DIODE_SPICE": _written("diode", 1),
    "NPN_SPICE": lambda item: _Part(_transistor("bjt", False), item.text), "PNP_SPICE": lambda item: _Part(_transistor("bjt", True), item.text),
    "NMOS_SPICE": _written_fet("mos", False), "PMOS_SPICE": _written_fet("mos", True),
    "NJF_SPICE": _written_fet("jfet", False), "PJF_SPICE": _written_fet("jfet", True),
    "SPICE_dev": _generic,
}  # fmt: skip


def _safe(name: str) -> str:
    return re.sub(r"\W", "_", name) or "X"


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #

_SETTINGS = {"Eqn", "NutmegEq", "SpicePar", "SpiceModel", "SpiceInclude", "SpiceLib", "SpiceOptions", "SpiceIC", "SpiceNodeset", "SpiceFunc",
             "INCLSCR", "SpGlobPar", "SpiceCSPARAM"}  # fmt: skip
_RESULT_RE = re.compile(r"\.[vViI]\b|\.[vV]t\b|\[|\b(?:dB|plot|yvalue|ac|tran|v|i|phase|mag)\s*\(")


def _sections(text: str, name: str) -> dict[str, list[str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("<Qucs Schematic"):
        raise ParseError(f"{name} is not a Qucs schematic")
    sections: dict[str, list[str]] = defaultdict(list)
    here = ""
    for number, line in enumerate(lines[1:], start=2):
        if match := re.fullmatch(r"<(/?)(Properties|Symbol|Components|Wires|Diagrams|Paintings)>", line):
            here = "" if match[1] else match[2]
        elif here:
            sections[here].append(line)
        elif here == "" and not line.startswith("<"):
            raise ParseError(f"{name}: text outside the sections", number)
    return sections


def _numbers(words: Sequence[str]) -> list[int]:
    return [whole(word) for word in words]


def _drawing(line: str) -> Graphic | None:
    """Translate a line of the symbol."""
    words = line[1:-1].split()
    kind = words[0]
    if kind in ("Line", "Arrow"):
        x, y, dx, dy = _numbers(words[1:5])
        return _line(x, y, x + dx, y + dy)
    if kind in ("Rectangle", "Ellipse"):
        x, y, width, height = _numbers(words[1:5])
        shape = GraphicKind.RECTANGLE if kind == "Rectangle" else GraphicKind.ELLIPSE
        return Graphic(shape, (Point(x, y), Point(x + width, y + height)))
    if kind == "EArc":
        x, y, width, height, start, sweep = _numbers(words[1:7])
        box = Rect(x, y, x + width, y + height)
        first, last = sorted((start, start + sweep))
        return Graphic(GraphicKind.ARC, (*box.corners(), _on_ellipse(box, first / 16), _on_ellipse(box, last / 16)))
    if kind == "Text" and (match := re.search(r'"(.*)"', line)) and match[1].strip():
        x, y = _numbers(words[1:3])
        return Graphic(GraphicKind.TEXT, (Point(x + 3 * len(match[1]), y + 7),), _unescape(match[1]))
    return None


def _on_ellipse(box: Rect, degrees: float) -> Point:
    turn = math.radians(degrees)
    x = (box.left + box.right + box.width * math.cos(turn)) / 2
    return Point(round(x), round((box.top + box.bottom - box.height * math.sin(turn)) / 2))


@dataclass
class _Child:
    """A file that is used as a subcircuit."""

    sheet: str
    symbol: SymbolDef


class _Reader:
    """Reads a schematic, and those that it uses as subcircuits."""

    def __init__(self) -> None:
        self.result = ImportResult(Project())
        self._children: dict[Path, _Child] = {}
        self._unknown: list[str] = []

    def read(self, path: Path) -> ImportResult:
        """Read the top level and all below it."""
        self._read_file(path)
        self.result.project.library_paths = [str(path.resolve().parent)]
        if self._unknown:
            self.result.warn(f"these parts are not known, and not simulated: {', '.join(self._unknown[:12])}")
        return self.result

    def _read_file(self, path: Path) -> _Child:
        key = path.resolve()
        if key in self._children:
            return self._children[key]
        sections = _sections(read_text(path), path.name)
        name, number = path.stem, 2
        while name in self.result.project.sheets:
            name, number = f"{path.stem}_{number}", number + 1
        sheet = self.result.project.add_sheet(Schematic(name))
        try:
            items = [_item(line) for line in sections["Components"]]
            child = _Child(name, self._child_symbol(name, sections["Symbol"], items, sheet))
            self._children[key] = child
            self._fill(sheet, sections, items, path)
        except (ValueError, IndexError) as exc:
            raise ParseError(f"{path.name} is damaged: {exc}") from exc
        return child

    # -- symbols ------------------------------------------------------------ #

    def _child_symbol(self, name: str, lines: Sequence[str], items: Sequence[_Item], sheet: Schematic) -> SymbolDef:
        """Return the symbol for a file as a block."""
        ports = {item.prop(0, "1"): item.name or f"P{item.prop(0, '1')}" for item in items if item.model == "Port"}
        ports = dict(sorted(ports.items(), key=lambda port: int(port[0]) if port[0].isdigit() else 0))
        pins, graphics = [], []
        for line in lines:
            words = line[1:-1].split()
            if words[0] == ".PortSym" and words[3] in ports:
                x, y, number = _numbers(words[1:4])
                pins.append(Pin(number, ports[words[3]], Point(x, y)))
            elif words[0] == ".ID":
                for setting in re.findall(r'"([^"]*)"', line):
                    _, _, rest = setting.partition("=")
                    key, _, value = rest.partition("=")
                    if key:
                        value = value.removesuffix("=").rpartition("=")[0] or value.removesuffix("=")
                        sheet.add_text(f".param {key}={spice_value(value)}", Point(0, -60))
            elif (graphic := _drawing(line)) is not None:
                graphics.append(graphic)
        if not pins:
            symbol = _boxed(name, "", list(ports.values()))
            pins, graphics = list(symbol.pins), list(symbol.graphics)
        return SymbolDef(name, "", tuple(pins), tuple(graphics), kind=SymbolKind.BLOCK, category="Qucs-S", reference_prefix="SUB")

    # -- contents ----------------------------------------------------------- #

    def _fill(self, sheet: Schematic, sections: Mapping[str, list[str]], items: Sequence[_Item], path: Path) -> None:
        parts = PartList(self.result, sheet)
        for line in sections["Wires"]:
            self._add_wire(sheet, line)
        sweeps = [item for item in items if item.model == ".SW" and item.state]
        for item in items:
            if item.model == "GND":
                parts.add_ground(item.position)
            elif item.model == "Port":
                self._add_port(sheet, item)
            elif item.model == "Sub":
                self._add_block(parts, item, path)
            elif item.model == "SPICE":
                self._add_file(parts, item, path)
            elif item.model.startswith(".") or item.model in _SETTINGS:
                self._add_setting(sheet, item, sweeps)
            else:
                self._add_part(parts, item)
        for line in sections["Paintings"]:
            if line.startswith("<Text ") and (match := re.search(r'"(.*)"', line)):
                x, y = _numbers(line.split()[1:3])
                if match[1].strip():
                    sheet.add_text(_unescape(match[1]), Point(x, y), TextKind.COMMENT)

    @staticmethod
    def _add_wire(sheet: Schematic, line: str) -> None:
        match = re.match(r'<(-?\d+) (-?\d+) (-?\d+) (-?\d+) "([^"]*)" (-?\d+) (-?\d+) (-?\d+) "([^"]*)"', line)
        if match is None:
            raise ParseError(f"a wire is not understood: {line[:60]}")
        x1, y1, x2, y2, _, _, delta = (whole(match[index]) for index in (1, 2, 3, 4, 6, 7, 8))
        start, end = Point(x1, y1), Point(x2, y2)
        if start != end:
            sheet.add_wire(start, end)
        if name := match[5].strip():
            along = Point((x2 > x1) - (x2 < x1), (y2 > y1) - (y2 < y1))
            delta = min(max(delta, 0), start.manhattan(end))
            sheet.add_label(name, Point(x1 + along.x * delta, y1 + along.y * delta))
            if match[9].strip():
                sheet.add_text(f".ic V({name})={spice_value(match[9])}", end + Point(0, 40))

    @staticmethod
    def _add_port(sheet: Schematic, item: _Item) -> None:
        directions = {"in": PortDirection.INPUT, "out": PortDirection.OUTPUT}
        sheet.add_label(item.name or f"P{item.prop(0, '1')}", item.position, directions.get(item.prop(1), PortDirection.BIDIRECTIONAL))

    def _place(self, parts: PartList, item: _Item, part: _Part) -> Component:
        orientation = item.orientation
        turn = -part.turn if item.mirrored else part.turn
        component = Component(part.symbol, item.name, item.position, orientation.rotated(turn), part.value, dict(part.params))
        component.enabled = item.state == 1
        save_origin(component.attributes, ORIGIN, {"line": item.line, "turn": part.turn, "name": item.name, "value": part.value,
                                                   "params": part.params, "enabled": component.enabled})  # fmt: skip
        parts.add(component)
        if item.state == 2:
            self.result.warn(f"{component.reference}: it is a short circuit in Qucs, but left out here", component)
        return component

    def _add_part(self, parts: PartList, item: _Item) -> None:
        maker = _PARTS.get(item.model)
        part = maker(item) if maker is not None else None
        if part is None:
            if item.model != "VProbe":
                self._unknown.append(f"{item.name} ({item.model})")
            part = _Part(_placeholder(item.model))
        self._place(parts, item, part)

    def _add_block(self, parts: PartList, item: _Item, path: Path) -> None:
        file = item.prop(0).replace("\\", "/")
        target = path.parent / file
        if not file or not target.is_file():
            self._place(parts, item, _Part(_placeholder(file or "Sub")))
            self.result.warn(f"{item.name}: {file or 'its file'} was not found, so it is not simulated")
            return
        child = self._read_file(target)
        params = {key.strip(): spice_value(value) for key, mark, value in (prop.partition("=") for prop in item.props[1:]) if mark}
        block = self._place(parts, item, _Part(child.symbol, "", params))
        block.sheet = child.sheet
        add_missing_ports(block, self.result.project.sheets[child.sheet], self.result)

    def _add_file(self, parts: PartList, item: _Item, path: Path) -> None:
        """Add a part that is a subcircuit in a SPICE file."""
        names = [name.strip().removeprefix("_net") for name in item.prop(1).split(",") if name.strip()]
        target = path.parent / item.prop(0).replace("\\", "/")
        symbol = _boxed(item.prop(0) or "SPICE", "X", names)
        library = load_library(target) if target.is_file() else None
        first = next(iter(library.subcircuits().values()), None) if library is not None else None
        if library is None or first is None:
            symbol = replace(symbol, kind=SymbolKind.GRAPHIC)
            self.result.warn(f"{item.name}: there is no subcircuit in {item.prop(0) or 'its file'}")
            self._place(parts, item, _Part(symbol))
            return
        order = {name.casefold(): number for number, name in enumerate(first.ports, start=1)}
        count = len(order)
        pins = []
        for pin in symbol.pins:
            count += pin.name.casefold() not in order
            pins.append(replace(pin, number=order.get(pin.name.casefold(), count)))
        symbol = replace(symbol, pins=tuple(pins), models={first.name: find_definition(library, first.name) or ""})
        self._place(parts, item, _Part(symbol, f"{first.name} {item.prop(4)}".strip()))

    # -- settings ----------------------------------------------------------- #

    def _add_setting(self, sheet: Schematic, item: _Item, sweeps: Sequence[_Item]) -> None:
        text = _directive(item, sweeps)
        if text is None:
            text, kind = f"{item.model}: {' '.join(item.props)}", TextKind.COMMENT
            if item.state and item.model.startswith("."):
                self.result.warn(f"{item.name}: the analysis {item.model} is not translated")
        else:
            kind = TextKind.DIRECTIVE if item.state == 1 and text else TextKind.COMMENT
        added = sheet.add_text(text or f"{item.name} ({item.model})", item.position, kind)
        save_origin(added.attributes, ORIGIN, {"line": item.line, "text": added.text})


def _sweep(item: _Item, first: int) -> tuple[str, str, str, str]:
    """Return kind, start, stop and points of a sweep."""
    kind = {"log": "dec"}.get(item.prop(first).lower(), item.prop(first).lower())
    start, stop, points = item.value(first + 1), item.value(first + 2), item.prop(first + 3, "11")
    try:
        count = float(points)
        if kind == "dec":  # Qucs gives the number for the whole range
            count = max(1, round((count - 1) / max(math.log10(parse_spice_value(stop) / parse_spice_value(start)), 1e-9)))
        points = str(round(count))
    except (ValueError, ZeroDivisionError):
        pass
    return kind, start, stop, points


def _step(start: str, stop: str, points: str) -> str:
    try:
        return format_spice_value((parse_spice_value(stop) - parse_spice_value(start)) / max(float(points) - 1, 1))
    except ValueError:
        return f"{{(({_bare(stop)})-({_bare(start)}))/{points}}}"


def _directive(item: _Item, sweeps: Sequence[_Item]) -> str | None:
    """Return a simulation or setting as in SPICE, or None if there is nothing like it."""
    model = item.model
    if model == ".TR":
        start, stop = item.value(1), item.value(2, "1m")
        return f".tran {_step(start, stop, item.prop(3, '1000'))} {stop} {start}"
    if model == ".AC":
        kind, start, stop, points = _sweep(item, 0)
        return f".ac {kind} {points} {start} {stop}" if kind in ("lin", "dec", "oct") else None
    if model == ".DC":
        by_name = {sweep.prop(0): sweep for sweep in sweeps}
        inner = by_name.get(item.name)
        if inner is None or inner.prop(1) not in ("lin", ""):
            return ".op"
        outer = by_name.get(inner.name)
        words = [".dc", inner.prop(2), _range(inner)]
        return " ".join([*words, outer.prop(2), _range(outer)] if outer is not None else words)
    if model == ".SW":
        targets = {sweep.name for sweep in sweeps}
        if item.prop(0).upper().startswith("DC") or item.prop(0) in targets:
            return ""  # in the .dc line
        kind = {"log": "dec"}.get(item.prop(1).lower(), item.prop(1).lower())
        if kind != "lin":
            return None
        name = item.prop(2)
        return f".step {name if re.match(r'[VIvi]', name) else f'param {name}'} {_range(item)}"
    if model == ".NOISE":
        kind, start, stop, points = _sweep(item, 0)
        return f".noise {item.prop(4)} {item.prop(5)} {kind} {points} {start} {stop}"
    if model == ".FOURIER":
        return f".four {item.value(2)} {item.prop(3)}"
    return _setting(item)


def _range(item: _Item) -> str:
    start, stop, points = item.value(3), item.value(4), item.prop(5, "11")
    return f"{start} {stop} {_step(start, stop, points)}"


def _setting(item: _Item) -> str | None:
    pairs = [(key.strip(), value.strip()) for key, mark, value in (prop.partition("=") for prop in item.props) if mark]
    if item.model in ("Eqn", "SpicePar", "SpGlobPar"):
        lines = [f".param {key}={spice_value(value)}" for key, value in pairs if key != "Export" and not _RESULT_RE.search(value)]
        return "\n".join(lines) or None
    if item.model == "SpiceModel":
        return "\n".join(filter(None, item.props))
    if item.model == "INCLSCR":
        return item.prop(0).strip("\n")
    if item.model == "SpiceInclude":
        return "\n".join(f'.include "{name}"' for name in item.props if name)
    if item.model == "SpiceLib":
        return f'.lib "{item.prop(0)}" {item.prop(1)}'.rstrip()
    card = {"SpiceOptions": ".options", "SpiceIC": ".ic", "SpiceNodeset": ".nodeset", "SpiceFunc": ".func"}.get(item.model)
    if card is None:
        return None
    if card == ".func":
        return "\n".join(f".func {key} {value}" for key, value in pairs)
    return "\n".join(f"{card} {key}={spice_value(value)}" for key, value in pairs if key != "XyceOptionPackage")


def read_project(path: Path) -> ImportResult:
    """Read a schematic and its subcircuits.

    Raises:
        ParseError: if the file is not a valid schematic.
    """
    return _Reader().read(path)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

_PEN = "#000080 2 1"


@dataclass
class _Out:
    components: list[str] = field(default_factory=list)
    wires: list[str] = field(default_factory=list)
    paintings: list[str] = field(default_factory=list)
    symbol: list[str] = field(default_factory=list)
    definitions: SpiceFile | None = None  # that only this sheet knows
    spare: Point = Point(0, 0)  # where parts that do not fit the drawing are put

    def text(self) -> str:
        """Return the file."""
        view = "<View=0,0,1600,1000,1,0,0>"
        lines = [_HEADER, "<Properties>", f"  {view}", "  <Grid=10,10,1>", "</Properties>"]
        for name, body in (("Symbol", self.symbol), ("Components", self.components), ("Wires", self.wires), ("Diagrams", ()),
                           ("Paintings", self.paintings)):  # fmt: skip
            lines += [f"<{name}>", *(f"  {line}" for line in body), f"</{name}>"]
        return "\n".join(lines) + "\n"

    def name(self, text: str, at: Point) -> None:
        """Give a net a name at a point."""
        self.wires.append(f'<{at.x} {at.y} {at.x} {at.y} "{text}" {at.x + 10} {at.y - 30} 0 "">')


def _placed(orientation: Orientation, turn: int) -> tuple[int, int]:
    """Return the mirroring and rotation of a part in Qucs.

    Args:
        orientation: That of the part.
        turn: See :class:`_Part`.
    """
    rotation = int(orientation.rotation)
    if orientation.mirrored:
        return 1, (2 - (rotation + turn)) % 4
    return 0, -(rotation - turn) % 4


def _component(model: str, name: str, at: Point, place: tuple[int, int], props: Sequence[tuple[str, int]], state: int = 1) -> str:
    values = "".join(f" {_escape(text)} {shown}" for text, shown in props)
    return f"<{model} {name or '*'} {state} {at.x} {at.y} 20 -26 {place[0]} {place[1]}{values}>"


def _symbol_lines(symbol: SymbolDef, numbers: Mapping[str, int], params: Mapping[str, str]) -> list[str]:
    """Return a symbol for the file of a subcircuit."""
    box = symbol.bounds()
    settings = "".join(f' "1={key}={value}=="' for key, value in params.items())
    lines = [f"<.ID {box.right + 5} {box.bottom} SUB{settings}>"]
    for item in symbol.graphics:
        points = item.points
        if item.kind is GraphicKind.POLYLINE:
            lines += [f"<Line {a.x} {a.y} {b.x - a.x} {b.y - a.y} {_PEN}>" for a, b in zip(points, points[1:])]
        elif item.kind is GraphicKind.TEXT:
            lines.append(f"<Text {points[0].x - 3 * len(item.text)} {points[0].y - 7} 8 #000000 0 {_escape(item.text)}>")
        else:
            area = Rect.around(points[:2])
            size = f"{area.left} {area.top} {area.width} {area.height}"
            if item.kind is GraphicKind.ARC:
                start, end = (_angle(area, point) for point in points[2:4])
                lines.append(f"<EArc {size} {start} {(end - start) % 5760} {_PEN}>")
            else:
                name = "Rectangle" if item.kind is GraphicKind.RECTANGLE else "Ellipse"
                lines.append(f"<{name} {size} {_PEN} #c0c0c0 1 0>")
    lines += [f"<.PortSym {pin.position.x} {pin.position.y} {numbers[pin.name]} 0>" for pin in symbol.pins if pin.name in numbers]
    return lines


def _angle(box: Rect, point: Point) -> int:
    """Return the angle of a point on an ellipse, in sixteenths of a degree."""
    x = (2 * point.x - box.left - box.right) / (box.width or 1)
    y = (box.top + box.bottom - 2 * point.y) / (box.height or 1)
    return round(math.degrees(math.atan2(y, x)) * 16) % 5760


class _Writer:
    """Writes a schematic for each sheet, and one for each kind of part that Qucs lacks."""

    def __init__(self, project: Project, name: str) -> None:
        self.result = ExportResult()
        self._project = project
        self._names = SheetNames(project, name)
        self._stems = {stem.casefold() for stem in self._names.values()}
        self._blocks: list[tuple[str, SymbolDef, str]] = []  # sheet, symbol and file name
        self._parts: dict[tuple[str, str], str] = {}
        self._nets: dict[str, str] = {}

    def write(self) -> ExportResult:
        """Write the top level and all below it."""
        root = self._project.root
        name = f"{self._names[root]}.sch"
        self.result.files[name] = b""
        self.result.files[name] = self._sheet(self._project.root_sheet, None).text().encode("utf-8")
        bundle_includes(self._project, self.result)
        return self.result

    def _stem(self, wanted: str) -> str:
        """Return a file name that no other file has."""
        stem, number = safe_file_name(wanted), 2
        while stem.casefold() in self._stems:
            stem, number = f"{safe_file_name(wanted)}_{number}", number + 1
        self._stems.add(stem.casefold())
        return stem

    def _sheet(self, sheet: Schematic, block: Component | None) -> _Out:
        out = _Out()
        box = sheet.bounds() or Rect(0, 0, 0, 0)
        out.spare = Point(box.left, box.bottom + 100).snapped()
        for start, end, _ in wire_pieces(sheet):
            out.wires.append(f'<{start.x} {start.y} {end.x} {end.y} "" 0 0 0 "">')
        numbers = {pin.name: index for index, pin in enumerate(block.symbol.ordered_pins, start=1)} if block is not None else {}
        folded = {name.casefold(): (name, number) for name, number in numbers.items()}
        for label in sheet.labels.values():
            if label.is_ground:
                out.components.append(_component("GND", "", label.position, (0, 0), ()))
                continue
            out.name(self._net(label.name), label.position)
            if label.port is not None and label.name.casefold() in folded:
                name, number = folded.pop(label.name.casefold())
                kind = {PortDirection.INPUT: "in", PortDirection.OUTPUT: "out"}.get(label.port, "analog")
                title = name if name == _safe(name) else f"{_safe(name)}_{number}"
                out.components.append(_component("Port", title, label.position, (0, 0), ((str(number), 1), (kind, 0))))
        if block is not None:
            out.symbol = _symbol_lines(block.symbol, numbers, block.params)
        ours = []
        if block is not None and any(".model" in text.lower() for text in sheet.directives()):
            out.definitions = parse_spice("\n".join(sheet.directives()), has_title=False)
        connectivity, room = sheet.connectivity(), Room(sheet)
        for part in sheet.components.values():
            if self._add_part(part, connectivity, room, out):
                ours.append(part)
        self._add_texts(sheet, block, out)
        cards = used_model_cards(self._project, ours)
        if cards:
            at = out.spare
            out.spare = at + Point(0, 60)
            out.components.append(_component("INCLSCR", "Models", at, (0, 0), (("\n".join(cards), 1), ("", 0), ("", 0))))
        return out

    def _net(self, name: str) -> str:
        """Return a name of a net that Qucs accepts."""
        if name.casefold() not in self._nets:
            wanted = safe = re.sub(r"\W", "_", name.replace("+", "p").replace("-", "n"))
            number = 2
            while safe.casefold() in map(str.casefold, self._nets.values()):
                safe, number = f"{wanted}_{number}", number + 1
            self._nets[name.casefold()] = safe
            if safe != name:
                self.result.warn(f"the net {name} is called {safe} in Qucs")
        return self._nets[name.casefold()]

    # -- parts -------------------------------------------------------------- #

    @staticmethod
    def _add_native(part: Component, room: Room, out: _Out, state: int) -> bool:
        """Add a part that Qucs has too, with wires to its pins; tell whether it was possible."""
        native = _native(part)
        turn = _direction(part.symbol) if native is not None else None
        place = room.of(part) if turn is not None else None
        if native is None or turn is None or place is None:
            return False
        model, own_turn, props = native
        first, second = (part.pin_position(pin.number) for pin in part.symbol.ordered_pins)
        length = first.manhattan(second)
        ahead = Orientation(Rotation(place.turn))
        if length <= Room.LENGTH:
            middle = place.origin + ahead.apply(Point(Room.LENGTH // 2, 0))
            leads = [place.lead] if place.lead is not None else []
        else:  # it goes in the middle
            gap = (length - Room.LENGTH) // 20 * 10
            start = second + ahead.apply(Point(gap, 0))
            middle = start + ahead.apply(Point(Room.LENGTH // 2, 0))
            leads = [(second, start), (start + ahead.apply(Point(Room.LENGTH, 0)), first)]
        out.components.append(_component(model, _safe(part.reference), middle, _placed(part.orientation, own_turn + turn), props, state))
        out.wires += [f'<{a.x} {a.y} {b.x} {b.y} "" 0 0 0 "">' for a, b in leads if a != b]
        return True

    def _add_part(self, part: Component, connectivity: Connectivity, room: Room, out: _Out) -> bool:
        """Add a part, and tell whether its models must be written on the sheet."""
        symbol, state = part.symbol, 1 if part.enabled else 0
        origin = load_origin(part.attributes, ORIGIN)
        if symbol.kind is SymbolKind.GROUND:
            out.components.append(_component("GND", "", part.position, (0, 0), ()))
            return False
        before = (origin.get("name"), origin.get("value"), origin.get("params"), origin.get("enabled"))
        if "line" in origin and symbol.kind is not SymbolKind.BLOCK and symbol.models.keys() <= {part.value.split(" ")[0]}:
            if before == (part.reference, part.value, part.params, part.enabled):
                out.components.append(self._moved(str(origin["line"]), part, int(origin.get("turn", 0))))
                self._take_file(str(origin["line"]))
                return False
        if symbol.kind is SymbolKind.BLOCK:
            self._add_block(part, out)
            return False
        if not is_simulated(symbol):
            self.result.warn(f"{part.reference}: Qucs has nothing like it, so it is left out")
            return False
        if self._add_native(part, room, out, state):
            return True
        if _needs_context(part):
            self._add_apart(part, connectivity, out)
            return True
        nets = {pin.number: connectivity.net_of_pin(part.id, pin.number) for pin in symbol.pins}
        stem = self._part_file(part, [number for number, net in nets.items() if len(net.pins) == 1 and not net.label_ids], out)
        out.components.append(_component("Sub", _safe(part.reference), part.position, _placed(part.orientation, 0), ((f"{stem}.sch", 0),), state))
        return False

    @staticmethod
    def _moved(line: str, part: Component, turn: int) -> str:
        """Return the original line of a part with its present place."""
        words = re.match(r"(<\S+\s+\S+\s+\S+)\s+\S+\s+\S+(\s+\S+\s+\S+)\s+\d+\s+\d+", line)
        if words is None:
            return line
        mirrored, turns = _placed(part.orientation, turn)
        return f"{words[1]} {part.position.x} {part.position.y}{words[2]} {mirrored} {turns}{line[words.end() :]}"

    def _take_file(self, line: str) -> None:
        """Take along the file of a part that is in SPICE."""
        item = _item(line)
        name = Path(item.prop(0).replace("\\", "/"))
        if item.model != "SPICE" or name.is_absolute() or ".." in name.parts:
            return
        for folder in (self._project.folder, *map(Path, self._project.library_paths)):
            if folder is not None and (folder / name).is_file():
                self.result.files.setdefault(name.as_posix(), (folder / name).read_bytes())
                return

    def _add_block(self, part: Component, out: _Out) -> None:
        child = self._project.sheets.get(part.sheet)
        if child is None:
            self.result.warn(f"{part.reference}: the sheet of the block is missing, so it is left out")
            return
        stem = next((stem for sheet, symbol, stem in self._blocks if (sheet, symbol) == (part.sheet, part.symbol)), None)
        if stem is None:
            is_first = all(sheet != part.sheet for sheet, _, _ in self._blocks)
            stem = self._names[part.sheet] if is_first else self._stem(self._names[part.sheet])
            self._blocks.append((part.sheet, part.symbol, stem))
            self.result.files[f"{stem}.sch"] = self._sheet(child, part).text().encode("utf-8")
        props = [(f"{stem}.sch", 0), *((f"{name}={value}", 1) for name, value in part.params.items())]
        state = 1 if part.enabled else 0
        out.components.append(_component("Sub", _safe(part.reference), part.position, _placed(part.orientation, 0), props, state))

    def _part_file(self, part: Component, loose: Sequence[int], owner: _Out) -> str:
        """Write the subcircuit for a part, unless one like it has been, and return its name."""
        name, text = expand_to_subcircuit(replace(part, reference=_safe(part.reference)), self.result, loose)
        for word in part.value.split() if owner.definitions is not None else ():
            if owner.definitions is not None and (card := find_definition(owner.definitions, word)) and f".model {word}" not in text:
                text = text.replace("\n.ends", f"\n{card}\n.ends", 1) if text.count("\n.ends") == 1 else f"{card}\n{text}"
        key = (repr(part.symbol.pins) + repr(part.symbol.graphics), text.replace(name, "?").replace(_safe(part.reference), "?"))
        if key in self._parts:
            return self._parts[key]
        stem = self._parts[key] = self._stem(f"{self._names[self._project.root]}_{part.reference}")
        self.result.files[f"{stem}.cir"] = f"{text}\n".encode()
        out = _Out()
        pins = [pin for pin in part.symbol.ordered_pins if pin.number not in loose]
        out.symbol = _symbol_lines(part.symbol, {pin.name: index for index, pin in enumerate(pins, start=1)}, {})
        ports = ",".join(f"_netp{pin.number}" for pin in pins)
        out.components.append(_component("SPICE", "X1", Point(300, 0), (0, 0), ((f"{stem}.cir", 1), (ports, 0), ("yes", 0), ("none", 0), ("", 0))))
        for index, (pin, at) in enumerate(zip(pins, _paired(len(pins), 30)), start=1):
            place = Point(0, 60 * index)
            out.components.append(_component("Port", f"P{pin.number}", place, (0, 0), ((str(index), 1), ("analog", 0))))
            out.name(f"p{pin.number}", place)
            out.name(f"p{pin.number}", at + Point(300, 0))
        self.result.files[f"{stem}.sch"] = out.text().encode("utf-8")
        return stem

    def _add_apart(self, part: Component, connectivity: Connectivity, out: _Out) -> None:
        """Write a part beside the drawing, connected by names.

        For those that refer to other parts or nets, which a subcircuit cannot.
        """
        pins = part.symbol.ordered_pins
        places = _paired(len(pins), 40)
        at = out.spare + Point(100, -min((place.y for place in places), default=0))
        out.spare = Point(out.spare.x, at.y + max((place.y for place in places), default=0) + 60)
        for pin, place in zip(pins, places):
            net = connectivity.net_of_pin(part.id, pin.number)
            if net.is_ground:
                out.components.append(_component("GND", "", at + place, (0, 0), ()))
                continue
            name = self._net(net.name)
            out.name(name, at + place)
            if not net.label_ids:
                out.name(name, part.pin_position(pin.number))
        params = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
        props = ((str(len(pins)), 0), (part.symbol.prefix, 0), (" ".join(part.value.split()), 1), (params, 0))
        out.components.append(_component("SPICE_dev", _safe(part.reference), at, (0, 0), props, 1 if part.enabled else 0))

    # -- texts -------------------------------------------------------------- #

    def _add_texts(self, sheet: Schematic, block: Component | None, out: _Out) -> None:
        counts: defaultdict[str, int] = defaultdict(int)
        for item in sheet.texts.values():
            origin = load_origin(item.attributes, ORIGIN)
            if "line" in origin and origin.get("text") == item.text:
                line = re.sub(r"^(<\S+\s+\S+\s+\S+)\s+\S+\s+\S+", rf"\1 {item.position.x} {item.position.y}", str(origin["line"]))
                out.components.append(line)
            elif item.kind is TextKind.COMMENT:
                out.paintings.append(f"<Text {item.position.x} {item.position.y} 12 #000000 0 {_escape(item.text)}>")
            else:
                self._add_directive(item, block, counts, out)

    def _add_directive(self, item: TextItem, block: Component | None, counts: dict[str, int], out: _Out) -> None:
        rest = []
        at = item.position
        for line in item.text.splitlines():
            made = _simulations(line, counts)
            for model, name, props in made:
                out.components.append(_component(model, name, at, (0, 0), props))
                at += Point(0, 100)
            if made:
                continue
            if block is not None and line.lower().startswith(".param"):  # those of the symbol are there already
                pairs = re.findall(r"([\w.]+)\s*=\s*(\{[^}]*\}|\S+)", line)
                line = " ".join([".param", *(f"{key}={value}" for key, value in pairs if key not in block.params)])
                if line == ".param":
                    continue
            rest.append(line)
        if any(line.strip() for line in rest):
            counts["script"] += 1
            props = (("\n" + "\n".join(rest), 1), ("", 0), ("", 0))
            out.components.append(_component("INCLSCR", f"INCLSCR{counts['script']}", at, (0, 0), props))
        if any(re.match(r"\s*\.(?:step|mc|wc|control)\b", line, re.IGNORECASE) for line in rest):
            self.result.warn("Qucs-S runs parameter sweeps and scripts in its own way, so set them up there")


def _native(part: Component) -> tuple[str, int, tuple[tuple[str, int], ...]] | None:
    """Return model, turn and properties of a part that Qucs has with the same pins."""
    symbol = part.symbol
    if len(symbol.pins) != 2 or symbol.spice_template:
        return None
    letter = symbol.prefix.upper()
    value = " ".join(part.value.split())
    params = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
    whole = f"{value} {params}".strip()
    if letter in ("R", "C", "L"):
        try:
            number = f"{parse_spice_value(value):.12g}"
        except ValueError:
            number = ""
        if number and not params:
            more = {"R": (("26.85", 0), ("0.0", 0), ("0.0", 0), ("26.85", 0), ("european", 0)), "C": (("", 0), ("neutral", 0)), "L": (("", 0),)}
            return letter, 3, ((_plain(value, number), 1), *more[letter])
        return f"{letter}_SPICE", 1 if letter == "C" else 3, ((whole, 1), ("", 0), ("", 0), ("", 0), ("", 0))
    if letter in ("V", "I"):
        return f"S4Q_{letter}", 1, ((whole, 1), ("", 0), ("", 0), ("", 0), ("", 0))
    if letter == "B" and (match := re.fullmatch(r"V\s*=\s*(.*)", whole, re.IGNORECASE)):
        return "src_eqndef", 1, ((match[1], 1), ("", 0), ("", 0), ("", 0), ("", 0))
    return None


def _direction(symbol: SymbolDef) -> int | None:
    """Return the quarter turns from "downwards" to the way from the first pin to the second, if they are in a line."""
    first, second = (pin.position for pin in symbol.ordered_pins)
    way = second - first
    if way.x and way.y:
        return None
    return (0 if way.y > 0 else 2) if way.y else (1 if way.x < 0 else 3)


def _plain(value: str, number: str) -> str:
    """Return a value as Qucs writes it, where M is mega."""
    match = re.fullmatch(r"([\d.]+)(meg|[tgkmunpf])?", value, re.IGNORECASE)
    if match is None:
        return number
    unit = (match[2] or "").lower()
    return f"{match[1]} {({'meg': 'M', 't': 'T', 'g': 'G'}.get(unit, unit))}".strip()


def _needs_context(part: Component) -> bool:
    """Tell whether a part names others: a current that it measures, or a net."""
    if part.symbol.spice_template or part.symbol.prefix.upper() not in "BEFGHKW":
        return False
    return part.symbol.prefix.upper() in "FHKWB" or bool(re.search(r"\b[vi]\s*\(", part.value, re.IGNORECASE))


def _simulations(line: str, counts: dict[str, int]) -> list[tuple[str, str, tuple[tuple[str, int], ...]]]:
    """Return the simulation components for an analysis, or nothing if it is something else."""
    words = line.split()
    card = words[0].lower() if words else ""

    def named(kind: str) -> str:
        counts[kind] += 1
        return f"{kind}{counts[kind]}"

    def number(text: str) -> float:
        return parse_spice_value(text)

    try:
        if card == ".tran":
            times = [number(word) for word in words[1:] if not word[0].isalpha()]
            uses_start = any(word.lower() == "uic" for word in words)
            step, stop = (times[0], times[1]) if len(times) > 1 else (0.0, times[0])
            start = times[2] if len(times) > 2 else 0.0
            step = step or (times[3] if len(times) > 3 else 0) or stop / 1000
            points = max(2, min(round((stop - start) / step) + 1, 10_000_000))
            texts = ("lin", f"{start:g}", f"{stop:g}", str(points), "Trapezoidal", "2", "1 ns", "1e-16", "150", "0.001", "1 pA", "1 uV", "26.85",
                     "1e-3", "1e-6", "1", "CroutLU", "no", "no" if uses_start else "yes", "0")  # fmt: skip
            return [(".TR", named("TR"), tuple((text, int(index < 4)) for index, text in enumerate(texts)))]
        if card == ".ac" and len(words) == 5:
            kind, points_text, first, last = words[1].lower(), words[2], number(words[3]), number(words[4])
            count = number(points_text)
            if kind != "lin":
                count = count * (math.log10(last / first) if kind == "dec" else math.log2(last / first)) + 1
            return [(".AC", named("AC"), (("lin" if kind == "lin" else "log", 1), (f"{first:g}", 1), (f"{last:g}", 1), (str(round(count)), 1), ("no", 0)))]
        if card == ".op":
            return [(".DC", named("DC"), (("26.85", 0), ("0.001", 0), ("1 pA", 0), ("1 uV", 0), ("no", 0), ("150", 0), ("no", 0), ("none", 0), ("CroutLU", 0)))]
        if card == ".dc" and len(words) in (5, 9) and words[1].lower() not in ("temp",):
            found = _simulations(".op", counts)
            target = found[0][1]
            for index in range(1, len(words), 4):
                first, last, step = (number(word) for word in words[index + 1 : index + 4])
                points = abs(round((last - first) / step)) + 1
                name = named("SW")
                found.append((".SW", name, ((target, 1), ("lin", 1), (words[index], 1), (f"{first:g}", 1), (f"{last:g}", 1), (str(points), 1))))
                target = name
            return found
    except (ValueError, IndexError, ZeroDivisionError):
        return []
    return []


def export_project(project: Project, name: str) -> ExportResult:
    """Return the files of a project; ``name`` is that of the main ``.sch``."""
    return _Writer(project, name).write()
