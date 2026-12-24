"""What the ``Sim.`` fields of KiCad mean: from a part to an element of SPICE."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from core.models import Component, parse_spice_value
from io_parsers.common import split_parameters, split_tokens
from io_parsers.spice import find_definition, load_library

_PINS = {
    "R": ("+", "-"), "C": ("+", "-"), "L": ("+", "-"), "V": ("+", "-"), "I": ("+", "-"), "B": ("+", "-"), "D": ("A", "K"),
    "Q": ("C", "B", "E", "S"), "M": ("D", "G", "S", "B"), "J": ("D", "G", "S"), "Z": ("D", "G", "S"),
    "S": ("no+", "no-", "ctrl+", "ctrl-"), "T": ("1+", "1-", "2+", "2-"),
}  # fmt: skip
_DEVICES = {"R": "R", "C": "C", "L": "L", "V": "V", "I": "I", "D": "D", "NPN": "Q", "PNP": "Q", "NJFET": "J", "PJFET": "J",
            "NMOS": "M", "PMOS": "M", "NMES": "Z", "PMES": "Z", "SW": "S", "TLINE": "T", "SUBCKT": "X"}  # fmt: skip
_CARD_KINDS = {"NJFET": "NJF", "PJFET": "PJF", "NMES": "NMF", "PMES": "PMF"}
_LEVELS = {"VBIC": 4, "HICUM2": 8, "HICUML2": 8, "MOS1": 1, "MOS2": 2, "MOS3": 3, "BSIM1": 4, "BSIM2": 5, "MOS6": 6, "BSIM3": 8,
           "MOS9": 9, "BSIM4": 14, "SHICHMANHODGES": 1, "PARKERSKELLERN": 2}  # fmt: skip
_WAVES = {
    "SIN": ("SIN", ("dc", "ampl", "f", "td", "theta", "phase")),
    "PULSE": ("PULSE", ("y1", "y2", "td", "tr", "tf", "tw", "per", "np")),
    "EXP": ("EXP", ("y1", "y2", "td1", "tau1", "td2", "tau2")),
    "AM": ("AM", ("vo", "vmo", "vma", "fm", "fc", "td", "phasem", "phasec")),
    "SFFM": ("SFFM", ("vo", "va", "fm", "mdi", "fc", "phasec", "phases")),
}
_NOT_PLAIN = ("LED", "RV", "CN", "VR", "IC", "RN", "LS")  # these are no resistors, and so on
_NUMBER_RE = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+))\s*M(?![a-df-zA-DF-Z]*[Ee][Gg])(?=$|[^\w])")


@dataclass
class Model:
    """How a part is simulated.

    Attributes:
        letter: The type of the element.
        order: For each of its nodes, the index of a pin.
        cards: Definitions by name, of those that it uses.
    """

    letter: str
    value: str
    order: list[int]
    params: dict[str, str] = field(default_factory=dict)
    cards: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def spice_number(text: str) -> str:
    """Return a value for SPICE; in KiCad, M is mega."""
    text = text.strip().replace("\u00b5", "u").replace("\u03bc", "u").replace("\u03a9", "")
    if match := re.fullmatch(r"(\d+)([RkKMGmunp])(\d+)", text):  # 4k7
        text = f"{match[1]}.{match[3]}{match[2].replace('R', '')}"
    return _NUMBER_RE.sub(r"\1Meg", text)


def field_text(text: str) -> str:
    """Return a text for a value in quotes in ``Sim.Params``."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def native_value(part: Component) -> str:
    """Return the value of a plain R, C or L as KiCad writes it, or an empty string."""
    letter = part.symbol.prefix
    if letter not in ("R", "C", "L") or part.symbol.spice_template or part.params or part.reference[:1].upper() != letter:
        return ""
    try:
        parse_spice_value(part.value)
    except ValueError:
        return ""
    match = re.fullmatch(r"([\d.]+(?:e[+-]?\d+)?)\s*(meg|[tgkmunpf])?[a-z]*", part.value.strip(), re.IGNORECASE)
    if match is None or (part.symbol.pins[0].number, len(part.symbol.pins)) != (1, 2):
        return ""
    unit = (match[2] or "").lower()
    return match[1] + {"meg": "M", "t": "T", "g": "G"}.get(unit, unit)


def _parameters(text: str) -> dict[str, str]:
    """Read ``name=value`` pairs; values may be in quotes."""
    found = {}
    for name, double, single, plain in re.findall(r"([\w.]+)\s*=\s*(?:\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|(\S*))", text):
        found[name.lower()] = re.sub(r"\\(.)", r"\1", double) if double else f"{{{single}}}" if single else plain
    return found


@lru_cache(maxsize=1)
def _installed() -> list[Path]:
    """Return the symbol folders of installed versions of KiCad, newest first."""
    root = Path(os.environ.get("PROGRAMFILES") or "C:/Program Files") / "KiCad"
    places = sorted(root.glob("*/share/kicad/symbols"), reverse=True) if root.is_dir() else []
    return [place for place in (*places, Path("/usr/share/kicad/symbols")) if place.is_dir()]


class Models:
    """Translates the fields of the parts on a sheet."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def of(self, fields: Mapping[str, str], numbers: Sequence[str]) -> Model | None:
        """Return how a part is simulated, or None if the fields do not say.

        Args:
            fields: The fields of the part.
            numbers: The numbers of its pins.
        """
        texts = {key.casefold(): text.strip() for key, text in fields.items()}
        value = texts.get("value", "")

        def fill(text: str) -> str:
            return re.sub(r"\$\{(\w+(?:\.\w+)?)\}", lambda m: texts.get(m[1].casefold(), m[0]) if m[1] != "SIM.PARAMS" else "", text)

        texts = {key: fill(text) for key, text in texts.items()}
        if texts.get("sim.enable", "1") == "0" or texts.get("spice_netlist_enabled", "Y").upper().startswith("N"):
            return None
        if "spice_primitive" in texts and "sim.device" not in texts:
            return self._old(texts, numbers)
        device, params = texts.get("sim.device", "").upper(), _parameters(texts.get("sim.params", ""))
        library, name = texts.get("sim.library", ""), texts.get("sim.name", "")
        if device == "SPICE":
            letter = params.get("type", "X")[:1].upper()
            return self._raw(letter, params.get("model", ""), params.get("lib", ""), texts.get("sim.pins", ""), numbers)
        if library or name:
            return self._from_library(device, library, name or value, texts, numbers)
        letter = _DEVICES.get(device, "")
        if not device:
            prefix = re.sub(r"[\d?]+$", "", texts.get("reference", "")).upper()
            letter = prefix[:1]
            if letter not in tuple("RCLVI") or prefix in _NOT_PLAIN or len(numbers) != 2:
                return None
            if not re.match(r"[\d.+-]|[RCL]\s*=" if letter in "RCL" else r"[\d.+-]|\w+\s*\(|dc\b|ac\b", value, re.IGNORECASE):
                return None
        if letter in ("", "X"):
            return None
        kind = texts.get("sim.type", "").upper()
        model = Model(letter, "", self._order(letter, texts.get("sim.pins", ""), numbers, ()))
        if letter in "RCL":
            text = params.get(letter.lower(), value)
            if formula := re.fullmatch(r"(?:[RCL]\s*=\s*)?['{](.*)['}]", text, re.IGNORECASE):
                model.value = f"{letter}='{formula[1]}'"
            else:
                model.value = spice_number(text.partition(";")[0])
        elif letter in "VI":
            model.value = _source(kind, params, value)
            if kind == "=":
                model.letter, model.value = "B", f"{letter}={params.get(letter.lower(), value)}"
        elif letter == "T":
            model.value, model.params = "", {key: spice_number(text) for key, text in params.items()}
        else:
            self._own_card(model, device, kind, params, texts.get("reference", "?"))
        return model

    @staticmethod
    def _own_card(model: Model, device: str, kind: str, params: dict[str, str], reference: str) -> None:
        """Make a model of the parameters."""
        name = re.sub(r"\W", "_", f"{reference}_model")
        inside = [f"{key}={spice_number(text)}" for key, text in params.items()]
        card = _CARD_KINDS.get(device, device)
        if kind == "VDMOS":
            card, inside = "VDMOS", ["NCHAN" if device == "NMOS" else "PCHAN", *inside]
        elif kind in _LEVELS:
            inside.insert(0, f"level={_LEVELS[kind]}")
        model.value = name
        model.cards = {name: f".model {name} {card}({' '.join(inside)})"}

    def _old(self, texts: Mapping[str, str], numbers: Sequence[str]) -> Model:
        """Read the fields of KiCad 5 and 6."""
        letter = texts["spice_primitive"][:1].upper()
        pins = " ".join(f"{number}={index}" for index, number in enumerate(texts.get("spice_node_sequence", "").replace(",", " ").split(), 1))
        return self._raw(letter, texts.get("spice_model") or texts.get("value", ""), texts.get("spice_lib_file", ""), pins, numbers)

    def _raw(self, letter: str, text: str, library: str, pins: str, numbers: Sequence[str]) -> Model:
        """Read an element that is written as in SPICE."""
        words, params = split_parameters(split_tokens(text))
        if letter in "VIB":
            words, params = [text], {}
        model = Model(letter, " ".join(words), self._order(letter, pins, numbers, ()), params)
        if library:
            self._embed(model, library, words[0] if words else "")
        return model

    def _from_library(
        self, device: str, library: str, name: str, texts: Mapping[str, str], numbers: Sequence[str]
    ) -> Model | None:
        if library.lower().endswith((".ibs", ".pkg")) or device in ("IBIS", "KIBIS", "XSPICE"):
            return None
        letter = _DEVICES.get(device, "X")
        model = Model(letter, name, [], {})
        definition = self._embed(model, library, name)
        ports: Sequence[str] = ()
        head = definition.split("\n", 1)[0].split() if definition else []
        if head and head[0].lower() == ".subckt":
            model.letter = "X"
            joined = re.sub(r"\n\+", " ", definition or "").split("\n", 1)[0]
            ports = [word for word in split_parameters(split_tokens(joined))[0][2:] if word.lower() not in ("params:", "optional:")]
        elif head and letter == "X":
            kind = head[2].split("(")[0].upper() if len(head) > 2 else ""
            model.letter = {"D": "D", "NPN": "Q", "PNP": "Q", "NJF": "J", "PJF": "J", "NMF": "Z", "PMF": "Z"}.get(kind, "M" if "MOS" in kind else "X")
        model.order = self._order(model.letter, texts.get("sim.pins", ""), numbers, ports)
        if model.letter == "X":
            model.params = _parameters(texts.get("sim.params", ""))
        return model

    def _embed(self, model: Model, library: str, name: str) -> str | None:
        """Put a definition from a library into the model."""
        relative = re.sub(r"\$\{\w+\}[/\\]?", "", library).replace("\\", "/")
        places = [self._folder / relative, *(place / relative for place in _installed() if "${" in library)]
        for path in places:
            if path.is_file() and (found := load_library(path)) is not None and (text := find_definition(found, name)) is not None:
                model.cards = {name: text}
                return text
        model.warnings.append(f"{name} was not found in {library}")
        return None

    @staticmethod
    def _order(letter: str, pins: str, numbers: Sequence[str], ports: Sequence[str]) -> list[int]:
        """Return the index of the pin for each node of the element."""
        names = [name.casefold() for name in (ports or _PINS.get(letter, ()))]
        nodes: dict[int, int] = {}
        for word in pins.split():
            number, _, target = word.partition("=")
            if number not in numbers or target == "~":
                continue
            wanted = target.casefold()
            if wanted in names:
                nodes[names.index(wanted)] = numbers.index(number)
            elif wanted.isdigit():
                nodes[int(wanted) - 1] = numbers.index(number)
        if nodes:
            return [nodes[index] for index in sorted(nodes)]
        order = sorted(range(len(numbers)), key=lambda index: (not numbers[index].isdigit(), int(numbers[index]) if numbers[index].isdigit() else 0))
        return order[: len(names)] if names and letter != "X" else order


def _source(kind: str, params: Mapping[str, str], value: str) -> str:
    """Return the value of a voltage or current source."""

    def number(name: str) -> str:
        return spice_number(params.get(name, "")) or "0"

    parts = []
    if kind in _WAVES:
        word, names = _WAVES[kind]
        last = max((index for index, name in enumerate(names) if name in params), default=0)
        if kind == "SIN" or "dc" in params:
            parts.append(f"DC {number('dc')}")
        parts.append(f"{word}({' '.join(number(name) for name in names[: last + 1])})")
    elif kind == "PWL":
        parts.append(f"PWL({' '.join(spice_number(word) for word in params.get('pwl', '').split())})")
    elif kind == "WHITENOISE":
        parts.append(f"TRNOISE({number('rms')} {number('dt')} 0 0)")
    elif kind == "PINKNOISE":
        parts.append(f"TRNOISE(0 {number('dt')} {number('slope')} {number('rms')})")
    elif kind.startswith("RAND"):
        types = {"RANDUNIFORM": (1, "range", "offset"), "RANDGAUSSIAN": (2, "stddev", "mean"), "RANDEXP": (3, "mean", "offset"),
                 "RANDPOISSON": (4, "lambda", "offset")}  # fmt: skip
        index, first, second = types.get(kind, (1, "range", "offset"))
        parts.append(f"TRRANDOM({index} {number('ts')} {number('td')} {number(first)} {number(second)})")
    elif not params and re.search(r"\(|\bac\b", value, re.IGNORECASE):
        return value  # as in SPICE
    else:
        parts.append(f"DC {spice_number(params.get('dc') or ('0' if params else value) or '0')}")
    if "ac" in params:
        parts.append(f"AC {number('ac')} {number('ph') if 'ph' in params else ''}".rstrip())
    return " ".join(parts)
