"""Parts that the user operates and instruments, as seen by the netlist.

A symbol with a ``behavior`` has settings in its ``params``, such as whether a
switch is closed. This module turns them into numbers for the symbol's SPICE
template, carries out operations on them, and says how the part looks. As only
numbers change, every operation can be sent to a simulation in progress.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace

from core.models import Component, Graphic, GraphicKind, Point, SymbolDef, parse_spice_value

SHAPES = ("sine", "square", "triangle", "sawtooth")
METER_MODES = ("V", "A", "Ohm", "dB")
LED_COLORS = {"LED_RED": "#ff3b30", "LED_YELLOW": "#ffc400", "LED_GREEN": "#2fd158", "LED_BLUE": "#3d8bff", "LED_WHITE": "#f4f7ff"}
"""Colour of the light by model name."""

FULL_BRIGHTNESS = 0.02
"""Current in amperes at which a LED is fully lit."""

SEGMENTS = ("a", "b", "c", "d", "e", "f", "g", "dp")
WORD_BITS = 8
_ESCAPES = {r"\n": "\n", r"\r": "\r", r"\t": "\t", r"\0": "\0", r"\\": "\\"}

_CLOSED = 0.01
_OPEN = 1e9
METER_CURRENT = 1e-6
"""Test current of the multimeter's ohm range, in amperes."""
METER_OPEN = 1e9
_VOLTMETER, _AMMETER = 1e7, 1e-3

_Fields = dict[str, str]
_OPERABLE = frozenset({"switch", "button", "changeover", "potentiometer"})


# --------------------------------------------------------------------------- #
# Netlist
# --------------------------------------------------------------------------- #


def template_fields(behavior: str, value: str, params: Mapping[str, str]) -> _Fields:
    """Return extra placeholders for the SPICE template of a part.

    Raises:
        ValueError: if a setting is missing or makes no sense.
    """
    make = _FIELDS.get(behavior)
    try:
        return make(value, params) if make is not None else {}
    except KeyError as exc:
        raise ValueError(f"the parameter {exc.args[0]!r} is missing") from exc


def _text(value: float) -> str:
    return f"{value:.12g}"


def _fraction(params: Mapping[str, str], name: str) -> float:
    return min(max(parse_spice_value(params[name]), 0.0), 1.0)


def _positive(text: str, what: str) -> float:
    value = parse_spice_value(text)
    if not value > 0:
        raise ValueError(f"the {what} must be positive")
    return value


def is_closed(params: Mapping[str, str]) -> bool:
    """Return the state of a switch or button."""
    return _fraction(params, "closed") > 0.5


def _contact(_value: str, params: Mapping[str, str]) -> _Fields:
    return {"contact": _text(_CLOSED if is_closed(params) else _OPEN)}


def _changeover(_value: str, params: Mapping[str, str]) -> _Fields:
    first, second = (_OPEN, _CLOSED) if is_closed(params) else (_CLOSED, _OPEN)
    return {"contact_a": _text(first), "contact_b": _text(second)}


def _potentiometer(value: str, params: Mapping[str, str]) -> _Fields:
    total, position = _positive(value, "resistance"), _fraction(params, "position")
    return {"upper": _text(max(total * (1 - position), 1e-3)), "lower": _text(max(total * position, 1e-3))}


def _fuse(value: str, params: Mapping[str, str]) -> _Fields:
    return {"rating": _text(_positive(value, "rated current")), "melt": _text(_positive(params["melt"], "melting time"))}


def _function_generator(_value: str, params: Mapping[str, str]) -> _Fields:
    """Return both sources of the generator; the unused one has no amplitude.

    That way even the shape can be changed while the simulation runs.
    """
    shape = params["shape"].casefold()
    if shape not in SHAPES:
        raise ValueError(f"the shape must be one of {', '.join(SHAPES)}")
    frequency = _positive(params["frequency"], "frequency")
    amplitude, offset = parse_spice_value(params["amplitude"]), parse_spice_value(params["offset"])
    duty = min(max(parse_spice_value(params["duty"]) / 100, 0.01), 0.99)
    period = 1 / frequency
    top = period * 1e-6  # zero would mean "the whole simulation"
    if shape == "triangle":
        rise, width, fall = duty * (period - top), top, (1 - duty) * (period - top)
    elif shape == "sawtooth":
        rise, width, fall = period * (0.999 - 1e-6), top, period * 0.001
    else:
        rise = fall = period * 1e-3
        width = duty * period - rise
    sine, pulse = (amplitude, 0.0) if shape == "sine" else (0.0, amplitude)
    return {
        "offset": _text(offset),
        "sine": " ".join(map(_text, (offset, sine, frequency, 0, 0, 0))),
        "pulse": " ".join(map(_text, (-pulse, pulse, 0, rise, fall, width, period))),
    }


def _multimeter(_value: str, params: Mapping[str, str]) -> _Fields:
    mode = params["mode"]
    if mode not in METER_MODES:
        raise ValueError(f"the mode must be one of {', '.join(METER_MODES)}")
    shunt = {"A": _AMMETER, "Ohm": METER_OPEN}.get(mode, _VOLTMETER)
    return {"shunt": _text(shunt), "test": _text(METER_CURRENT if mode == "Ohm" else 0.0)}


def meter_reading(mode: str, voltage: float) -> float:
    """Return what the multimeter measures from the voltage across it."""
    if mode == "A":
        return voltage / _AMMETER
    if mode == "Ohm":
        conductance = METER_CURRENT / voltage - 1 / METER_OPEN if voltage > 0 else 0.0
        return 1 / conductance if conductance > 1 / METER_OPEN else float("inf")
    return voltage


WORD_FORMATS = ("Hexadecimal", "Binary", "ASCII")
"""How the words of the word generator can be written. In the circuit they are hexadecimal."""


def parse_words(text: str, bits: int = WORD_BITS, form: str = "Hexadecimal") -> tuple[int, ...]:
    """Return the words of the word generator.

    In ASCII every character is a word; ``\\n``, ``\\r``, ``\\t``, ``\\0`` and ``\\\\`` stand for the special ones.

    Raises:
        ValueError: if they cannot be read, or do not fit into ``bits``.
    """
    if form == "ASCII":
        pieces = re.findall(r"\\[nrt0\\]|.", text, re.DOTALL)
        words = tuple(ord(_ESCAPES.get(piece, piece[-1])) for piece in pieces)
    else:
        try:
            words = tuple(int(item, 16 if form == "Hexadecimal" else 2) for item in text.split())
        except ValueError as exc:
            raise ValueError(f"the words must be {form.lower()} numbers separated by spaces") from exc
    if not words or not all(0 <= word < 1 << bits for word in words):
        raise ValueError(f"at least one word is needed, and each must be between 0 and {(1 << bits) - 1:X}")
    return words


def format_words(words: Sequence[int], bits: int = WORD_BITS, form: str = "Hexadecimal") -> str:
    """Write words so that :func:`parse_words` can read them. Characters that cannot be shown become dots."""
    if form == "ASCII":
        marks = {ord(character): text for text, character in _ESCAPES.items()}
        return "".join(marks.get(word, chr(word) if 32 <= word < 127 or 160 <= word < 256 else ".") for word in words)
    return " ".join(f"{word:0{(bits + 3) // 4}X}" if form == "Hexadecimal" else f"{word:0{bits}b}" for word in words)


def word_bits(params: Mapping[str, str]) -> int:
    """Return how many bits the words of a generator have."""
    return 16 if params.get("bits", "").strip() == "16" else WORD_BITS


def _word_generator(_value: str, params: Mapping[str, str]) -> _Fields:
    bits = word_bits(params)
    words = parse_words(params["words"], bits)
    slot = 1 / _positive(params["rate"], "rate")
    level = parse_spice_value(params["level"])
    fields = {
        f"bit{bit}": _waveform([bool(word >> bit & 1) for word in words], slot, level) for bit in range(bits)
    }
    # The clock rises in the middle of each word, when the data is steady.
    fields["clock"] = _waveform([False, True] * len(words), slot / 2, level)
    return fields


def _waveform(levels: list[bool], slot: float, high: float) -> str:
    """Return a repeating source with one level per time slot."""
    if len(set(levels)) == 1:
        return f"DC {_text(high if levels[0] else 0.0)}"
    edge = slot * 1e-3
    points = [(0.0, levels[0])]
    for index in range(1, len(levels)):
        if levels[index] != levels[index - 1]:
            points += [(index * slot, levels[index - 1]), (index * slot + edge, levels[index])]
    end = len(levels) * slot
    if levels[-1] != levels[0]:
        points += [(end - edge, levels[-1]), (end, levels[0])]
    else:
        points.append((end, levels[0]))
    listed = " ".join(f"{_text(time)} {_text(high if level else 0.0)}" for time, level in points)
    return f"PWL({listed}) r=0"


def _frequency_response(_value: str, params: Mapping[str, str]) -> _Fields:
    """Return the settings of the analyser that are filled in."""
    return {"settings": " ".join(f"{name}={text.strip()}" for name, text in params.items() if text.strip())}


_FIELDS: dict[str, Callable[[str, Mapping[str, str]], _Fields]] = {
    "switch": _contact,
    "button": _contact,
    "changeover": _changeover,
    "potentiometer": _potentiometer,
    "fuse": _fuse,
    "function_generator": _function_generator,
    "multimeter": _multimeter,
    "frequency_response": _frequency_response,
    "word_generator": _word_generator,
}


# --------------------------------------------------------------------------- #
# Operation
# --------------------------------------------------------------------------- #


def is_operable(component: Component) -> bool:
    """Return whether the user can operate the part on the sheet."""
    return component.symbol.behavior in _OPERABLE


def toggled(component: Component) -> dict[str, str]:
    """Return the parameters after a switch or button is operated."""
    return {**component.params, "closed": "0" if is_closed(component.params) else "1"}


def turned(component: Component, position: float) -> dict[str, str]:
    """Return the parameters after a potentiometer is set to ``position``."""
    return {**component.params, "position": f"{min(max(position, 0.0), 1.0):.4g}"}


def wiper_position(component: Component) -> float:
    """Return the setting of a potentiometer, from 0 to 1."""
    try:
        return _fraction(component.params, "position")
    except (KeyError, ValueError):
        return 0.5


# --------------------------------------------------------------------------- #
# Appearance
# --------------------------------------------------------------------------- #


def _line(*coords: int) -> Graphic:
    return Graphic(GraphicKind.POLYLINE, tuple(Point(x, y) for x, y in zip(coords[::2], coords[1::2])))


def moving_parts(behavior: str, params: Mapping[str, str]) -> tuple[Graphic, ...]:
    """Return the graphics that depend on the setting of a part."""
    try:
        if behavior == "switch":
            return (_line(0, 14, 0, -14),) if is_closed(params) else (_line(0, 14, 14, -12),)
        if behavior == "button":
            x = 3 if is_closed(params) else 9
            return _line(x, -14, x, 14), _line(x, 0, 16, 0), _line(16, -6, 16, 6)
        if behavior == "changeover":
            return (_line(0, 14, 10 if is_closed(params) else -10, -14),)
        if behavior == "potentiometer":
            y = round(17 - 34 * _fraction(params, "position"))
            head = (Point(8, y), Point(14, y - 4), Point(14, y + 4), Point(8, y))
            return _line(30, 0, 22, 0, 22, y, 14, y), Graphic(GraphicKind.POLYLINE, head, filled=True)
    except (KeyError, ValueError):
        pass  # an invalid setting is reported when the netlist is made
    return ()


_variants: dict[tuple[int, tuple[Graphic, ...]], tuple[SymbolDef, SymbolDef]] = {}


def appearance(component: Component) -> SymbolDef:
    """Return the symbol as it looks with the settings of the component."""
    symbol = component.symbol
    present = moving_parts(symbol.behavior, component.params)
    initial = moving_parts(symbol.behavior, symbol.default_params)
    if not present or present == initial:
        return symbol
    key = (id(symbol), present)
    if key not in _variants:
        if len(_variants) > 1024:
            _variants.clear()
        fixed = tuple(graphic for graphic in symbol.graphics if graphic not in initial)
        _variants[key] = (symbol, replace(symbol, graphics=(*fixed, *present)))  # keeps the id in use
    return _variants[key][1]
