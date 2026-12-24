"""Built-in symbols for the basic SPICE elements, and a generator for boxes.

All pins lie on the default grid. Two-terminal parts are drawn vertically with
pin 1 (positive, or anode) at the top.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from core.interactive import LED_COLORS, SEGMENTS, WORD_BITS, moving_parts
from core.model_maker import opamp
from core.models import (
    GRID,
    Graphic,
    GraphicKind,
    Pin,
    PinType,
    Point,
    SymbolDef,
    SymbolKind,
)


def _line(*coords: int) -> Graphic:
    points = tuple(Point(x, y) for x, y in zip(coords[::2], coords[1::2]))
    return Graphic(GraphicKind.POLYLINE, points)


def _shape(*coords: int) -> Graphic:
    points = tuple(Point(x, y) for x, y in zip(coords[::2], coords[1::2]))
    return Graphic(GraphicKind.POLYLINE, points, filled=True)


def _circle(x: int, y: int, radius: int) -> Graphic:
    return Graphic(GraphicKind.ELLIPSE, (Point(x - radius, y - radius), Point(x + radius, y + radius)))


def _arc(left: int, top: int, right: int, bottom: int, x1: int, y1: int, x2: int, y2: int) -> Graphic:
    return Graphic(GraphicKind.ARC, (Point(left, top), Point(right, bottom), Point(x1, y1), Point(x2, y2)))


def _text(x: int, y: int, text: str) -> Graphic:
    return Graphic(GraphicKind.TEXT, (Point(x, y),), text)


def _pins(*items: tuple[str, int, int]) -> tuple[Pin, ...]:
    return tuple(Pin(number, name, Point(x, y)) for number, (name, x, y) in enumerate(items, start=1))


_TWO_PINS = _pins(("1", 0, -30), ("2", 0, 30))
_POLAR_PINS = _pins(("+", 0, -30), ("-", 0, 30))
_DIODE_PINS = _pins(("A", 0, -30), ("K", 0, 30))
_ROUND_SOURCE = (_line(0, -30, 0, -20), _line(0, 20, 0, 30), _circle(0, 0, 20))
_DIAMOND_SOURCE = (_line(0, -30, 0, -20), _line(0, 20, 0, 30), _line(0, -20, 16, 0, 0, 20, -16, 0, 0, -20))
_POLARITY = (_line(-4, -9, 4, -9), _line(0, -13, 0, -5), _line(-4, 9, 4, 9))
_ARROW_DOWN = (_line(0, -11, 0, 11), _shape(-4, 4, 4, 4, 0, 11, -4, 4))
_DIODE_BODY = (
    _line(0, -30, 0, -8),
    _line(0, 8, 0, 30),
    _shape(-10, -8, 10, -8, 0, 8, -10, -8),
    _line(-10, 8, 10, 8),
)
_CONTROL_PINS = _pins(("+", 0, -30), ("-", 0, 30), ("C+", -30, -10), ("C-", -30, 10))
_CONTROL_LEADS = (_line(-30, -10, -20, -10), _line(-30, 10, -20, 10))
_TRANSISTOR_PINS = {
    "bjt": _pins(("C", 20, -30), ("B", -20, 0), ("E", 20, 30)),
    "fet": _pins(("D", 20, -30), ("G", -20, 0), ("S", 20, 30)),
    "mos4": _pins(("D", 20, -30), ("G", -20, 0), ("S", 20, 30), ("B", 40, 0)),
}


def _bjt(name: str, description: str, arrow: Graphic, model: str) -> SymbolDef:
    body = (
        _line(-20, 0, 0, 0),
        _line(0, -16, 0, 16),
        _line(0, -7, 20, -20, 20, -30),
        _line(0, 7, 20, 20, 20, 30),
        arrow,
    )
    return SymbolDef(
        name,
        "Q",
        _TRANSISTOR_PINS["bjt"],
        body,
        description=description,
        category="Transistors",
        default_value=f"{model}_DEFAULT",
        models={f"{model}_DEFAULT": f".model {model}_DEFAULT {model}(IS=1e-14 BF=100 VAF=100)"},
    )


def _jfet(name: str, description: str, arrow: Graphic, model: str) -> SymbolDef:
    body = (
        _line(-20, 0, 0, 0),
        _line(0, -16, 0, 16),
        _line(0, -10, 20, -10, 20, -30),
        _line(0, 10, 20, 10, 20, 30),
        arrow,
    )
    return SymbolDef(
        name,
        "J",
        _TRANSISTOR_PINS["fet"],
        body,
        description=description,
        category="Transistors",
        default_value=f"{model}_DEFAULT",
        models={f"{model}_DEFAULT": f".model {model}_DEFAULT {model}(VTO=-2 BETA=1m LAMBDA=1m)"},
    )


def _mosfet(name: str, description: str, arrow: Graphic, model: str, *, bulk_pin: bool) -> SymbolDef:
    threshold = "1" if model == "NMOS" else "-1"
    body = [
        _line(-20, 0, -6, 0),
        _line(-6, -14, -6, 14),
        _line(0, -18, 0, -8),
        _line(0, -5, 0, 5),
        _line(0, 8, 0, 18),
        _line(0, -13, 20, -13, 20, -30),
        _line(0, 13, 20, 13, 20, 30),
        arrow,
    ]
    body.append(_line(0, 0, 40, 0) if bulk_pin else _line(0, 0, 20, 0, 20, 13))
    return SymbolDef(
        name,
        "M",
        _TRANSISTOR_PINS["mos4" if bulk_pin else "fet"],
        tuple(body),
        description=description,
        category="Transistors",
        default_value=f"{model}_DEFAULT",
        # Without a bulk pin, the bulk is tied to the source.
        spice_template="" if bulk_pin else "$ref $n1 $n2 $n3 $n3 $value $params",
        models={f"{model}_DEFAULT": f".model {model}_DEFAULT {model}(LEVEL=1 VTO={threshold} KP=1m LAMBDA=10m)"},
    )


def _gate(name: str, model: str, description: str, body: tuple[Graphic, ...], inputs: int, inverted: bool) -> SymbolDef:
    """Build an XSPICE gate with its output at the right."""
    rows = [0] if inputs == 1 else [-10, 10]
    pins = [Pin(index, chr(64 + index), Point(-40, y), PinType.INPUT) for index, y in enumerate(rows, start=1)]
    pins.append(Pin(inputs + 1, "Y", Point(40, 0), PinType.OUTPUT))
    leads = [_line(-40, y, -20, y) for y in rows]
    leads.append(_line(28, 0, 40, 0) if inverted else _line(20, 0, 40, 0))
    if inverted:
        leads.append(_circle(24, 0, 4))
    sources = "$n1" if inputs == 1 else "[$n1 $n2]"
    card = f"{model.upper()}_DEFAULT"
    return SymbolDef(
        name,
        "A",
        tuple(pins),
        (*body, *leads),
        description=description,
        category="Digital",
        default_value=card,
        spice_template=f"$ref {sources} $n{inputs + 1} $value",
        reference_prefix="U",
        models={card: f".model {card} {model}(rise_delay=1n fall_delay=1n input_load=0.5p)"},
    )


_TRIANGLE = (_line(-20, -18, 20, 0, -20, 18, -20, -18),)
_AND_BODY = (_line(0, -20, -20, -20, -20, 20, 0, 20), _arc(-20, -20, 20, 20, 0, 20, 0, -20))
_OR_BODY = (
    _line(-20, -20, -4, -20, 6, -16, 14, -9, 20, 0, 14, 9, 6, 16, -4, 20, -20, 20),
    _line(-20, -20, -16, -10, -14, 0, -16, 10, -20, 20),
)
_XOR_BODY = (*_OR_BODY, _line(-26, -20, -22, -10, -20, 0, -22, 10, -26, 20))


def _flip_flop(name: str, description: str, with_reset: bool) -> SymbolDef:
    pins = [("D", -50, -20), ("CLK", -50, 20), ("Q", 50, -20), ("QN", 50, 20)]
    graphics = [
        Graphic(GraphicKind.RECTANGLE, (Point(-30, -40), Point(30, 40))),
        _line(-30, 14, -20, 20, -30, 26),
        _text(-22, -20, "D"),
        _text(22, -20, "Q"),
        _text(20, 20, "QN"),
        *(_line(x, y, x + (20 if x < 0 else -20), y) for _, x, y in pins),
    ]
    if with_reset:
        pins += [("SET", 0, -60), ("RST", 0, 60)]
        graphics += [_line(0, -60, 0, -40), _line(0, 40, 0, 60), _text(0, -32, "S"), _text(0, 32, "R")]
    return SymbolDef(
        name,
        "A",
        _pins(*pins),
        tuple(graphics),
        description=description,
        category="Digital",
        default_value="D_DFF_DEFAULT",
        spice_template=f"$ref $n1 $n2 {'$n5 $n6' if with_reset else 'null null'} $n3 $n4 $value",
        reference_prefix="U",
        models={"D_DFF_DEFAULT": ".model D_DFF_DEFAULT d_dff(clk_delay=1n set_delay=1n reset_delay=1n ic=0)"},
    )


def _bridge(name: str, label: str, description: str, card: str, model: str) -> SymbolDef:
    return SymbolDef(
        name,
        "A",
        _pins(("IN", -40, 0), ("OUT", 40, 0)),
        (
            Graphic(GraphicKind.RECTANGLE, (Point(-20, -14), Point(20, 14))),
            _line(-40, 0, -20, 0),
            _line(20, 0, 40, 0),
            _text(0, 0, label),
        ),
        description=description,
        category="Digital",
        default_value=card,
        spice_template="$ref [$n1] [$n2] $value",
        reference_prefix="U",
        models={card: f".model {card} {model}"},
    )


def make_box_symbol(
    name: str,
    left: Sequence[str],
    right: Sequence[str] = (),
    *,
    kind: SymbolKind = SymbolKind.DEVICE,
    pin_order: Sequence[str] | None = None,
    description: str = "",
    category: str = "Subcircuits",
) -> SymbolDef:
    """Build a rectangular symbol for a subcircuit or a hierarchical block.

    Args:
        name: Symbol name; also the default value, i.e. the subcircuit name.
        left: Pin names on the left side, from the top. Must be unique.
        right: Pin names on the right side, from the top.
        kind: ``DEVICE`` for an ``X`` element, ``BLOCK`` for a child sheet.
        pin_order: Pin names in SPICE order; defaults to left, then right.
    """
    names = [*left, *right]
    order = list(pin_order) if pin_order is not None else names
    if len(set(names)) != len(names) or sorted(order) != sorted(names):
        raise ValueError(f"symbol {name!r}: pin names must be unique and match pin_order")
    pitch = 2 * GRID
    half_width = max(4, (max(map(len, names), default=0) * 14) // GRID // 2 * 2) * GRID
    rows = max(len(left), len(right), 1)
    top = -(rows - 1) * GRID
    graphics = [
        Graphic(
            GraphicKind.RECTANGLE,
            (Point(-half_width, top - pitch), Point(half_width, top + (rows - 1) * pitch + pitch)),
        ),
        _text(0, top - pitch - GRID, name),
    ]
    pins: list[Pin] = []
    for side, side_names in ((-1, left), (1, right)):
        for row, pin_name in enumerate(side_names):
            y = top + row * pitch
            edge = side * half_width
            position = Point(edge + side * pitch, y)
            pins.append(Pin(order.index(pin_name) + 1, pin_name, position, PinType.PASSIVE))
            graphics.append(_line(edge, y, position.x, y))
            graphics.append(_text(edge - side * max(GRID, 4 + 3 * len(pin_name)), y, pin_name))  # it is centred there
    return SymbolDef(
        name,
        "X",
        tuple(pins),
        tuple(graphics),
        kind=kind,
        description=description,
        category=category,
        default_value=name if kind is SymbolKind.DEVICE else "",
        reference_prefix="U",
    )


_OPAMP_MODEL = opamp("OPAMP_DEFAULT", gbw=1e6, slew=1e6, headroom_high=0.05, headroom_low=0.05)


def _custom(count: int) -> SymbolDef:
    """Build a part of which the user writes the netlist."""
    names = [str(number) for number in range(1, count + 1)]
    half = (count + 1) // 2
    name = f"CUSTOM{count}"
    box = make_box_symbol(name, names[:half], names[half:])
    resistors = "\n".join(f"R{number} {number} m 1k" for number in names)
    # The name of the box is left out: the name of the model is shown as the value.
    graphics = tuple(item for item in box.graphics if item.text != name)
    return replace(
        box, name=f"custom{count}", graphics=graphics, category="Custom models",
        description=f"Your own model, {count} pins", models={name: f".subckt {name} {' '.join(names)}\n{resistors}\n.ends"},
    )  # fmt: skip


def _powered(symbol: SymbolDef) -> SymbolDef:
    """Give a gate supply pins, for models that behave like the real chip."""
    count = len(symbol.pins)
    power = (Pin(count + 1, "VCC", Point(0, -30), PinType.POWER), Pin(count + 2, "GND", Point(0, 30), PinType.POWER))
    reach = 9 if count == 2 else 20
    leads = (_line(0, -30, 0, -reach), _line(0, reach, 0, 30))
    return replace(symbol, name=f"logic_{symbol.name}", prefix="X", spice_template="", models={},
                   pins=(*symbol.pins, *power), graphics=(*symbol.graphics, *leads), default_value="")  # fmt: skip


def _led_model(name: str, saturation: str, emission: int, resistance: int) -> str:
    return f".model {name} D(IS={saturation} N={emission} RS={resistance} CJO=20p)"


# Forward voltages at 20 mA: red 1.8 V, yellow 2.0 V, green 2.1 V, blue and white 3.2 V.
_LED_SATURATION = {"LED_RED": ("3.4e-16", 2), "LED_YELLOW": ("6.9e-18", 2), "LED_GREEN": ("1e-18", 2),
                   "LED_BLUE": ("1.9e-19", 3), "LED_WHITE": ("1.9e-19", 3)}  # fmt: skip
_LED_MODELS = {name: _led_model(name, *_LED_SATURATION[name], 8) for name in LED_COLORS}
_LIGHT_ARROWS = (
    _line(12, -2, 20, -10), _shape(20, -10, 15, -9, 19, -5, 20, -10),
    _line(14, 6, 22, -2), _shape(22, -2, 17, -1, 21, 3, 22, -2),
)  # fmt: skip


def _interactive(
    name: str, description: str, pins: tuple[Pin, ...], graphics: tuple[Graphic, ...], template: str,
    prefix: str, params: Mapping[str, str], value: str = "", models: Mapping[str, str] | None = None,
) -> SymbolDef:  # fmt: skip
    return SymbolDef(
        name,
        pins=pins,
        graphics=(*graphics, *moving_parts(name, params)),
        description=description,
        category="Interactive",
        default_value=value,
        default_params=dict(params),
        spice_template=template,
        reference_prefix=prefix,
        models=models or {},
        behavior=name,
    )


def _seven_segment(name: str, description: str, common_anode: bool) -> SymbolDef:
    rows = [(segment, -50, -70 + 20 * index) for index, segment in enumerate(SEGMENTS)]
    pins = _pins(*rows, ("COM", 0, 100))
    graphics = [Graphic(GraphicKind.RECTANGLE, (Point(-30, -80), Point(40, 80))), _line(0, 80, 0, 100)]
    for segment, _, y in rows:
        graphics += [_line(-50, y, -30, y), _text(-23, y, segment)]
    lines = []
    for number, segment in enumerate(SEGMENTS, start=1):
        nodes = f"$n9 $n{number}" if common_anode else f"$n{number} $n9"
        lines.append(f"D_${{ref}}_{segment} {nodes} $value")
    return SymbolDef(
        name,
        pins=pins,
        graphics=tuple(graphics),
        description=description,
        category="Interactive",
        default_value="SEGMENT_RED",
        spice_template="\n".join(lines),
        reference_prefix="DS",
        # The resistance stands for the series resistors, so logic can drive it directly.
        models={"SEGMENT_RED": _led_model("SEGMENT_RED", *_LED_SATURATION["LED_RED"], 68)},
        behavior="seven_segment",
    )


def _instrument(
    name: str, behavior: str, description: str, prefix: str, size: tuple[int, int], pins: tuple[Pin, ...],
    icon: tuple[Graphic, ...], template: str, params: Mapping[str, str] | None = None,
) -> SymbolDef:  # fmt: skip
    """Build an instrument: a box with its leads, and an icon in the middle."""
    x, y = size
    leads = []
    for pin in pins:
        at = pin.position
        inside = Point(max(-x, min(x, at.x)), max(-y, min(y, at.y)))
        leads.append(_line(at.x, at.y, inside.x, inside.y))
        inwards = Point((at.x < -x) - (at.x > x), (at.y < -y) - (at.y > y))
        leads.append(_text(inside.x + 8 * inwards.x, inside.y + 8 * inwards.y, pin.name))
    return SymbolDef(
        name,
        pins=pins,
        graphics=(Graphic(GraphicKind.RECTANGLE, (Point(-x, -y), Point(x, y))), *leads, *icon),
        kind=SymbolKind.INSTRUMENT,
        description=description,
        category="Instruments",
        default_params=dict(params or {}),
        spice_template=template,
        reference_prefix=prefix,
        behavior=behavior,
    )


def _analyser(name: str, description: str, source: str, mode: str, size: str) -> SymbolDef:
    """Build a stimulus for a frequency response in the time domain."""
    return SymbolDef(
        name,
        pins=_pins(("OUT", -40, 0), ("IN" if not mode else "REF", 40, 0)),
        graphics=(Graphic(GraphicKind.RECTANGLE, (Point(-30, -20), Point(30, 20))), _line(-40, 0, -30, 0), _line(30, 0, 40, 0),
                  _text(-16, 12, "OUT"), _text(18, 12, "IN" if not mode else "REF"), _text(0, -11, "FRA" if not mode else "FRA Z"),
                  _line(-12, 0, -8, -5, -4, 0, 0, 5, 4, 0, 8, -5, 12, 0)),
        description=description,
        category="Instruments",
        default_params={"pp": size, "fstart": "", "fend": "", "dec": ""},
        spice_template=f"{source}\n*%fra $ref {source.split()[0]} $n1 $n2{mode} $settings",
        reference_prefix="FRA",
        behavior="frequency_response",
    )  # fmt: skip


def _loads(names: Sequence[str], ohms: str) -> str:
    """Return a template with the input resistance of each pin."""
    return "\n".join(f"R_${{ref}}_{name} $n{number} 0 {ohms}" for number, name in enumerate(names, start=1))


_SCREEN = Graphic(GraphicKind.RECTANGLE, (Point(-20, -26), Point(20, 0)))
_SINE_ICON = _line(-16, -13, -12, -20, -8, -22, -4, -20, 0, -13, 4, -6, 8, -4, 12, -6, 16, -13)
_BITS = tuple(f"D{bit}" for bit in range(WORD_BITS))
_LONG_BITS = tuple(f"D{bit}" for bit in range(2 * WORD_BITS))


def _word_template(bits: int) -> str:
    lines = [f"V_${{ref}}_{bit} $n{bit + 1} 0 $bit{bit}" for bit in range(bits)]
    return "\n".join([*lines, f"V_${{ref}}_C $n{bits + 1} 0 $clock"])


_INTERACTIVE_SYMBOLS: tuple[SymbolDef, ...] = (
    _interactive("switch", "Switch", _TWO_PINS,
                 (_line(0, -30, 0, -14), _line(0, 14, 0, 30), _circle(0, -14, 2), _circle(0, 14, 2)),
                 "R_${ref} $n1 $n2 $contact", "S", {"closed": "0"}),
    _interactive("button", "Push button", _TWO_PINS,
                 (_line(0, -30, 0, -12), _line(0, 12, 0, 30), _circle(0, -12, 2), _circle(0, 12, 2)),
                 "R_${ref} $n1 $n2 $contact", "S", {"closed": "0"}),
    _interactive("changeover", "Changeover switch", _pins(("A", -10, -30), ("B", 10, -30), ("COM", 0, 30)),
                 (_line(-10, -30, -10, -14), _line(10, -30, 10, -14), _line(0, 14, 0, 30),
                  _circle(-10, -14, 2), _circle(10, -14, 2), _circle(0, 14, 2)),
                 "R_${ref}_A $n3 $n1 $contact_a\nR_${ref}_B $n3 $n2 $contact_b", "S", {"closed": "0"}),
    _interactive("potentiometer", "Potentiometer", _pins(("1", 0, -30), ("2", 0, 30), ("W", 30, 0)),
                 (_line(0, -30, 0, -20, 8, -17, -8, -10, 8, -3, -8, 4, 8, 11, -8, 17, 0, 20, 0, 30),),
                 "R_${ref}_A $n1 $n3 $upper\nR_${ref}_B $n3 $n2 $lower", "RV", {"position": "0.5"}, "10k"),
    _interactive("fuse", "Fuse; the value is the rated current", _TWO_PINS,
                 (_line(0, -30, 0, 30), Graphic(GraphicKind.RECTANGLE, (Point(-6, -16), Point(6, 16)))),
                 # The heat rises with the square of the overcurrent. From 0.4 on it feeds itself: a blown
                 # fuse stays blown. At time zero nothing heats up, so that the operating point is found.
                 # The load follows the current with a delay of 1 us. Otherwise the heating would end at the
                 # instant the contact opens, and ngspice would find no solution after a short circuit.
                 "V_${ref} $n1 ${ref}_m 0\n"
                 "S_${ref} ${ref}_m $n2 0 ${ref}_heat FUSE_CONTACT\n"
                 "B_${ref}_L 0 ${ref}_load I=min(max((I(V_${ref})/$rating)^2-1,0),1e6)\n"
                 "R_${ref}_L ${ref}_load 0 1\n"
                 "C_${ref}_L ${ref}_load 0 1u\n"
                 "B_${ref} 0 ${ref}_heat I=(time>0)*((V(${ref}_heat)>0.4)*(2-V(${ref}_heat))*1e-3"
                 "+V(${ref}_load)*1e-6/$melt)\n"
                 "C_${ref} ${ref}_heat 0 1u\n"
                 "R_${ref} ${ref}_heat 0 1g", "F", {"melt": "10m"}, "1",
                 {"FUSE_CONTACT": ".model FUSE_CONTACT sw(vt=-0.5 vh=0 ron=10m roff=1e9)"}),
    SymbolDef("led", "D", _DIODE_PINS, (*_DIODE_BODY, *_LIGHT_ARROWS), description="LED; the value sets the colour",
              category="Interactive", default_value="LED_RED", reference_prefix="LED", models=_LED_MODELS, behavior="led"),
    _seven_segment("seven_segment", "7-segment display, common cathode", False),
    _seven_segment("seven_segment_ca", "7-segment display, common anode", True),
    _instrument("oscilloscope2", "oscilloscope", "Oscilloscope, 2 channels", "XSC", (30, 30),
                _pins(("A", -10, 40), ("B", 10, 40)), (_SCREEN, _SINE_ICON), _loads("AB", "1meg")),
    _instrument("oscilloscope4", "oscilloscope", "Oscilloscope, 4 channels", "XSC", (40, 30),
                _pins(("A", -30, 40), ("B", -10, 40), ("C", 10, 40), ("D", 30, 40)), (_SCREEN, _SINE_ICON),
                _loads("ABCD", "1meg")),
    _instrument("function_generator", "function_generator", "Function generator", "XFG", (30, 30),
                _pins(("+", 40, -10), ("-", 40, 10)),
                (_line(-22, -10, -18, -17, -14, -10, -10, -3, -6, -10), _line(-22, 18, -22, 8, -14, 8, -14, 18, -6, 18, -6, 8)),
                "V_${ref}_S $n1 ${ref}_m DC $offset AC 1 SIN($sine)\nV_${ref}_P ${ref}_m $n2 DC 0 PULSE($pulse)",
                {"shape": "sine", "frequency": "1k", "amplitude": "1", "offset": "0", "duty": "50"}),
    _instrument("multimeter", "multimeter", "Multimeter", "XMM", (30, 30), _pins(("+", -10, 40), ("-", 10, 40)),
                (_SCREEN, _text(0, -13, "8.88")), "R_${ref} $n1 $n2 $shunt\nI_${ref} $n2 $n1 DC $test", {"mode": "V"}),
    _instrument("bode_plotter", "bode_plotter", "Bode plotter", "XBP", (30, 30), _pins(("IN", -10, 40), ("OUT", 10, 40)),
                (_SCREEN, _line(-17, -20, -2, -20, 4, -17, 16, -5)), _loads(("IN", "OUT"), "1g")),
    _instrument("distortion_analyzer", "distortion_analyzer", "Spectrum and distortion analyser", "XSA", (30, 30),
                _pins(("IN", 0, 40)), (_SCREEN, *(_line(x, -3, x, top) for x, top in ((-14, -22), (-6, -12), (2, -16), (10, -8)))),
                _loads(("IN",), "1meg")),
    _analyser("fra", "Frequency response analyser: breaks a feedback loop, for .fra", "V_${ref} $n1 $n2 0", "", ""),
    _analyser("fra_impedance", "Impedance analyser: measures with a current, for .fra", "I_${ref} $n2 $n1 0", " zm", "0.1"),
    _instrument("logic_analyzer", "logic_analyzer", "Logic analyser, 8 channels", "XLA", (30, 90),
                _pins(*((name, -40, 20 * index - 70) for index, name in enumerate(_BITS))),
                (_line(-6, -20, -6, -30, 4, -30, 4, -20, 14, -20, 14, -30, 22, -30), _line(-6, 0, 8, 0, 8, -10, 22, -10),
                 _line(-6, 10, 2, 10, 2, 20, 12, 20, 12, 10, 22, 10)), _loads(_BITS, "10meg")),
    _instrument("word_generator", "word_generator", "Word generator, 8 bits", "XWG", (30, 100),
                _pins(*((name, 40, 20 * index - 80) for index, name in enumerate(_BITS)), ("CLK", 40, 80)),
                (_line(-24, -10, -18, -10, -18, -22, -8, -22, -8, -10, 2, -10), _text(-11, 8, "1010")),
                _word_template(WORD_BITS),
                {"words": "00 01 02 03 04 05 06 07 08 09 0A 0B 0C 0D 0E 0F", "rate": "1k", "level": "5"}),
    _instrument("logic_analyzer16", "logic_analyzer", "Logic analyser, 16 channels", "XLA", (30, 170),
                _pins(*((name, -40, 20 * index - 150) for index, name in enumerate(_LONG_BITS))),
                (_line(-2, -20, -2, -30, 6, -30, 6, -20, 14, -20, 14, -30, 22, -30), _line(-2, 0, 8, 0, 8, -10, 22, -10),
                 _line(-2, 10, 4, 10, 4, 20, 12, 20, 12, 10, 22, 10)), _loads(_LONG_BITS, "10meg")),
    _instrument("word_generator16", "word_generator", "Word generator, 16 bits", "XWG", (30, 180),
                _pins(*((name, 40, 20 * index - 160) for index, name in enumerate(_LONG_BITS)), ("CLK", 40, 160)),
                (_line(-24, -10, -18, -10, -18, -22, -8, -22, -8, -10, 0, -10), _text(-11, 8, "1010")),
                _word_template(2 * WORD_BITS),
                {"words": "0000 0001 0002 0004 0008 0010 0020 0040 0080 0100 0200 0400 0800 1000 2000 4000 8000",
                 "rate": "1k", "level": "5", "bits": "16"}),
    _instrument("wattmeter", "wattmeter", "Wattmeter; V across the load, I in series", "XWM", (40, 30),
                _pins(("V+", -30, 40), ("V-", -10, 40), ("I+", 10, 40), ("I-", 30, 40)), (_SCREEN, _text(0, -13, "W")),
                "R_${ref}_V $n1 $n2 10meg\nV_${ref}_I $n3 $n4 0"),
    _instrument("frequency_counter", "frequency_counter", "Frequency counter", "XFC", (30, 30), _pins(("IN", 0, 40)),
                (_SCREEN, _text(0, -13, "Hz")), _loads(("IN",), "1meg")),
    _instrument("iv_analyzer", "iv_analyzer", "IV analyser: diode (1, 2), or C B E and D G S (1, 2, 3)", "XIV", (30, 30),
                _pins(("1", -20, 40), ("2", 0, 40), ("3", 20, 40)),
                (_SCREEN, _line(-17, -3, -12, -10, -6, -12, 17, -13), _line(-17, -3, -12, -17, -6, -20, 17, -22)),
                _loads(("1", "2", "3"), "1g")),
    _instrument("network_analyzer", "network_analyzer", "Network analyser: S-parameters", "XNA", (30, 30),
                _pins(("P1", -10, 40), ("P2", 10, 40)), (_SCREEN, _circle(0, -13, 11), _circle(5, -13, 6), _line(-11, -13, 11, -13)),
                _loads(("P1", "P2"), "1g")),
    _instrument("logic_converter", "logic_converter", "Logic converter: circuit, truth table and expression", "XLC", (70, 40),
                _pins(*((name, -70 + 20 * index, 50) for index, name in enumerate("ABCDEFGH")), ("OUT", 80, 0)),
                (_text(-30, -14, "01"), _line(-14, -14, 8, -14), _shape(4, -18, 4, -10, 10, -14, 4, -18), _text(26, -14, "A+B")),
                _loads((*"ABCDEFGH", "OUT"), "1g")),
)  # fmt: skip

_SYMBOLS: tuple[SymbolDef, ...] = (
    SymbolDef(
        "ground",
        pins=_pins(("0", 0, 0)),
        graphics=(_line(0, 0, 0, 10), _line(-10, 10, 10, 10), _line(-6, 14, 6, 14), _line(-2, 18, 2, 18)),
        kind=SymbolKind.GROUND,
        description="Ground, node 0",
        category="Sources",
        reference_prefix="GND",
    ),
    SymbolDef(
        "resistor",
        "R",
        _TWO_PINS,
        (_line(0, -30, 0, -20, 8, -17, -8, -10, 8, -3, -8, 4, 8, 11, -8, 17, 0, 20, 0, 30),),
        description="Resistor",
        category="Passive",
        default_value="1k",
    ),
    SymbolDef(
        "capacitor",
        "C",
        _TWO_PINS,
        (_line(0, -30, 0, -4), _line(-12, -4, 12, -4), _line(-12, 4, 12, 4), _line(0, 4, 0, 30)),
        description="Capacitor",
        category="Passive",
        default_value="100n",
    ),
    SymbolDef(
        "inductor",
        "L",
        _TWO_PINS,
        (
            _line(0, -30, 0, -20),
            _arc(-7, -20, 7, -7, 0, -7, 0, -20),
            _arc(-7, -7, 7, 7, 0, 7, 0, -7),
            _arc(-7, 7, 7, 20, 0, 20, 0, 7),
            _line(0, 20, 0, 30),
        ),
        description="Inductor",
        category="Passive",
        default_value="1m",
    ),
    SymbolDef(
        "diode",
        "D",
        _DIODE_PINS,
        _DIODE_BODY,
        description="Diode",
        category="Diodes",
        default_value="D_DEFAULT",
        models={"D_DEFAULT": ".model D_DEFAULT D(IS=1e-14 RS=0.1 CJO=1p)"},
    ),
    SymbolDef(
        "zener",
        "D",
        _DIODE_PINS,
        (*_DIODE_BODY, _line(-10, 8, -13, 12), _line(10, 8, 13, 4)),
        description="Zener diode",
        category="Diodes",
        default_value="ZENER_DEFAULT",
        models={"ZENER_DEFAULT": ".model ZENER_DEFAULT D(IS=1e-14 RS=1 BV=5.1 IBV=5m)"},
    ),
    SymbolDef(
        "schottky",
        "D",
        _DIODE_PINS,
        (*_DIODE_BODY, _line(-10, 8, -10, 4, -6, 4), _line(10, 8, 10, 12, 6, 12)),
        description="Schottky diode",
        category="Diodes",
        default_value="SCHOTTKY_DEFAULT",
        models={"SCHOTTKY_DEFAULT": ".model SCHOTTKY_DEFAULT D(IS=1u RS=0.05 N=1.05 CJO=100p EG=0.69 XTI=2 BV=40)"},
    ),
    SymbolDef(
        "varicap",
        "D",
        _DIODE_PINS,
        (*_DIODE_BODY[:1], _line(0, 13, 0, 30), *_DIODE_BODY[2:], _line(-10, 13, 10, 13)),
        description="Varicap (varactor) diode",
        category="Diodes",
        default_value="VARICAP_DEFAULT",
        models={"VARICAP_DEFAULT": ".model VARICAP_DEFAULT D(IS=1e-14 RS=0.5 CJO=40p VJ=0.75 M=0.5 BV=30)"},
    ),
    _bjt("npn", "NPN bipolar transistor", _shape(20, 20, 11, 19, 15, 12, 20, 20), "NPN"),
    _bjt("pnp", "PNP bipolar transistor", _shape(4, 10, 9, 18, 13, 11, 4, 10), "PNP"),
    _jfet("njf", "N-channel JFET", _shape(0, 0, -8, -4, -8, 4, 0, 0), "NJF"),
    _jfet("pjf", "P-channel JFET", _shape(-10, 0, -2, -4, -2, 4, -10, 0), "PJF"),
    _mosfet("nmos", "N-channel MOSFET", _shape(1, 0, 9, -4, 9, 4, 1, 0), "NMOS", bulk_pin=False),
    _mosfet("pmos", "P-channel MOSFET", _shape(11, 0, 3, -4, 3, 4, 11, 0), "PMOS", bulk_pin=False),
    _mosfet("nmos4", "N-channel MOSFET with bulk pin", _shape(1, 0, 9, -4, 9, 4, 1, 0), "NMOS", bulk_pin=True),
    _mosfet("pmos4", "P-channel MOSFET with bulk pin", _shape(11, 0, 3, -4, 3, 4, 11, 0), "PMOS", bulk_pin=True),
    SymbolDef(
        "voltage",
        "V",
        _POLAR_PINS,
        (*_ROUND_SOURCE, *_POLARITY),
        description="Voltage source",
        category="Sources",
        default_value="DC 5",
    ),
    SymbolDef(
        "current",
        "I",
        _POLAR_PINS,
        (*_ROUND_SOURCE, *_ARROW_DOWN),
        description="Current source; current flows from + through the source to -",
        category="Sources",
        default_value="DC 1m",
    ),
    SymbolDef(
        "bvoltage",
        "B",
        _POLAR_PINS,
        (*_DIAMOND_SOURCE, *_POLARITY),
        description="Behavioural voltage source",
        category="Sources",
        default_value="V=0",
    ),
    SymbolDef(
        "bcurrent",
        "B",
        _POLAR_PINS,
        (*_DIAMOND_SOURCE, *_ARROW_DOWN),
        description="Behavioural current source",
        category="Sources",
        default_value="I=0",
    ),
    SymbolDef(
        "vcvs",
        "E",
        _CONTROL_PINS,
        (*_DIAMOND_SOURCE, *_POLARITY, *_CONTROL_LEADS),
        description="Voltage-controlled voltage source",
        category="Sources",
        default_value="1",
    ),
    SymbolDef(
        "vccs",
        "G",
        _CONTROL_PINS,
        (*_DIAMOND_SOURCE, *_ARROW_DOWN, *_CONTROL_LEADS),
        description="Voltage-controlled current source",
        category="Sources",
        default_value="1m",
    ),
    SymbolDef(
        "cccs",
        "F",
        _POLAR_PINS,
        (*_DIAMOND_SOURCE, *_ARROW_DOWN),
        description="Current-controlled current source; the value is '<V source> <gain>'",
        category="Sources",
        default_value="V1 1",
    ),
    SymbolDef(
        "ccvs",
        "H",
        _POLAR_PINS,
        (*_DIAMOND_SOURCE, *_POLARITY),
        description="Current-controlled voltage source; the value is '<V source> <ohms>'",
        category="Sources",
        default_value="V1 1k",
    ),
    SymbolDef(
        "opamp",
        "X",
        _pins(("+", -40, -10), ("-", -40, 10), ("V+", 0, -30), ("V-", 0, 30), ("OUT", 40, 0)),
        (
            _line(-20, -26, 28, 0, -20, 26, -20, -26),
            _line(-40, -10, -20, -10), _line(-40, 10, -20, 10), _line(28, 0, 40, 0),
            _line(0, -30, 0, -15), _line(0, 15, 0, 30),
            _line(-16, -10, -10, -10), _line(-13, -13, -13, -7), _line(-16, 10, -10, 10),
        ),
        description="Operational amplifier, 1 MHz",
        category="Amplifiers",
        default_value="OPAMP_DEFAULT",
        reference_prefix="U",
        models={"OPAMP_DEFAULT": _OPAMP_MODEL},
    ),
    *(_custom(count) for count in range(2, 7)),
    _gate("buffer", "d_buffer", "Buffer", _TRIANGLE, 1, False),
    _gate("inverter", "d_inverter", "Inverter", _TRIANGLE, 1, True),
    _gate("and", "d_and", "AND gate", _AND_BODY, 2, False),
    _gate("nand", "d_nand", "NAND gate", _AND_BODY, 2, True),
    _gate("or", "d_or", "OR gate", _OR_BODY, 2, False),
    _gate("nor", "d_nor", "NOR gate", _OR_BODY, 2, True),
    _gate("xor", "d_xor", "XOR gate", _XOR_BODY, 2, False),
    _gate("xnor", "d_xnor", "XNOR gate", _XOR_BODY, 2, True),
    _flip_flop("dff", "D flip-flop", False),
    _flip_flop("dff_sr", "D flip-flop with set and reset, active high", True),
    _bridge("adc_bridge", "A/D", "Analog to digital bridge; sets the logic thresholds", "ADC_DEFAULT",
            "adc_bridge(in_low=1.5 in_high=3.5)"),
    _bridge("dac_bridge", "D/A", "Digital to analog bridge; sets the output levels", "DAC_DEFAULT",
            "dac_bridge(out_low=0 out_high=5 t_rise=1n t_fall=1n)"),
)

_HYSTERESIS = _line(-14, 4, -6, 4, -6, -4, 2, -4, -6, -4, -6, 4)
_LOGIC = tuple(_powered(symbol) for symbol in _SYMBOLS if symbol.name in ("buffer", "inverter", "and", "nand", "or", "nor", "xor"))
LOGIC_SYMBOLS: Mapping[str, SymbolDef] = {
    symbol.name: symbol
    for symbol in (
        *_LOGIC,
        *(
            replace(symbol, name=f"{symbol.name}_schmitt", graphics=(*symbol.graphics, _HYSTERESIS))
            for symbol in _LOGIC
            if symbol.name in ("logic_inverter", "logic_nand")
        ),
    )
}
"""Gates with supply pins, used by parts of the library."""



def _heated_mosfet(plain: SymbolDef, channel: str) -> SymbolDef:
    """Give a power MOSFET pins for the temperature of the chip and the case, 1 V per degree Celsius."""
    model = f"{channel}MOS_HEATED"
    sign = "" if channel == "N" else "-"
    pins = (*plain.pins, Pin(4, "TJ", Point(40, -10), PinType.PASSIVE), Pin(5, "TC", Point(40, 10), PinType.PASSIVE))
    card = (f".model {model} VDMOS({channel.lower()}chan VTO={sign}3 KP=8 RD=22m RS=4m CGS=1.9n CGDMAX=4n CGDMIN=24p CJO=1n IS=10p"
            " BV=100 RTHJC=1 CTHJ=1m TEXP0=1.5 TEXP1=0.3 RTHCA=1e9)")  # fmt: skip
    return SymbolDef(
        f"{plain.name}_heated", "M", pins, (*plain.graphics, _line(24, -10, 40, -10), _line(24, 10, 40, 10)),
        description=f"{channel}-channel power MOSFET that heats up; TC goes to the heat sink", category="Thermal",
        default_value=model, default_params={"thermal": ""}, models={model: card},
    )  # fmt: skip


_HEATED_OHMS = "(($value)*(1+($p_tc1)*(V($n3)-25)))"
_THERMAL: tuple[SymbolDef, ...] = (
    _heated_mosfet(next(symbol for symbol in _SYMBOLS if symbol.name == "nmos"), "N"),
    _heated_mosfet(next(symbol for symbol in _SYMBOLS if symbol.name == "pmos"), "P"),
    replace(
        next(symbol for symbol in _SYMBOLS if symbol.name == "resistor"),
        name="resistor_heated", prefix="", reference_prefix="R", category="Thermal",
        description="Resistor that heats up; T is its temperature, 1 V per degree",
        pins=_pins(("1", 0, -30), ("2", 0, 30), ("T", 30, 0)),
        graphics=(*next(symbol for symbol in _SYMBOLS if symbol.name == "resistor").graphics, _line(12, 0, 30, 0)),
        default_params={"tc1": "4m", "rth": "50", "cth": "10m"},
        spice_template=(
            f"B_${{ref}} $n1 $n2 I=V($n1,$n2)/{_HEATED_OHMS}\nB_${{ref}}_P 0 $n3 I=V($n1,$n2)*V($n1,$n2)/{_HEATED_OHMS}\n"
            "R_${ref}_T $n3 ${ref}_air $p_rth\nC_${ref}_T $n3 ${ref}_air $p_cth\nV_${ref}_A ${ref}_air 0 25"
        ),
    ),
    SymbolDef(
        "heat_sink", pins=_pins(("T", 0, -30)), category="Thermal", default_value="5", reference_prefix="HS",
        description="Heat sink; the value is in degrees per watt",
        graphics=(_line(0, -30, 0, -10), _line(-20, -10, 20, -10), *(_line(x, -10, x, 10) for x in (-20, -10, 0, 10, 20))),
        default_params={"cth": "10", "ambient": "25"},
        spice_template="R_${ref} $n1 ${ref}_air $value\nC_${ref} $n1 ${ref}_air $p_cth\nV_${ref}_A ${ref}_air 0 $p_ambient",
    ),
)

BUILTIN_SYMBOLS: Mapping[str, SymbolDef] = {symbol.name: symbol for symbol in (*_SYMBOLS, *_INTERACTIVE_SYMBOLS, *_THERMAL)}
"""The built-in symbols by name."""
