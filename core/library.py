"""Ready-made parts: models with a symbol, a category and a place to be found.

A :class:`Library` reads the ``.lib`` files of some folders. A comment with JSON
in front of a definition says what it is::

    *# {"name": "BC547B", "category": "NPN small signal", "symbol": "npn"}
    .model BC547B NPN(...)

Files without such comments can be used too; then it is guessed. The text of a
model goes into the symbol, so that a project needs none of these files.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from core.models import Component, GraphicKind, ModelError, Pin, SymbolDef, new_id, symbol_from_dict, symbol_to_dict
from core.spice_text import decode_text, renamed_model, split_parameters, split_tokens
from core.symbols import BUILTIN_SYMBOLS, LOGIC_SYMBOLS, make_box_symbol

_HEADER = "*# "
USER_FILE = "my parts.lib"
VDMOS_TEMPLATE = "$ref $n1 $n2 $n3 $value $params"
_FAMILY = {"NPN": "npn", "PNP": "pnp", "LPNP": "pnp", "NJF": "njf", "PJF": "pjf", "NMOS": "nmos", "PMOS": "pmos",
           "D": "diode"}  # fmt: skip
_LETTERS = {"npn": "Q", "pnp": "Q", "njf": "J", "pjf": "J", "nmos": "M", "pmos": "M", "diode": "D"}
_OTHER_MODELS = {"R": "R", "C": "C", "L": "L", "SW": "S", "CSW": "W", "VSWITCH": "S", "URC": "U", "LTRA": "O"}
# What makers call the pins of a part, in lower case.
_PIN_NAMES: Mapping[str, tuple[str, ...]] = {
    "C": ("c", "col", "collector", "nc"), "B": ("b", "base", "nb"), "E": ("e", "em", "emitter", "ne"),
    "D": ("d", "drain", "nd"), "G": ("g", "gate", "ng"), "S": ("s", "source", "ns"),
    "A": ("a", "anode", "p", "+"), "K": ("k", "c", "cathode", "n", "-"),
    "+": ("in+", "inp", "+in", "vin+", "non", "noninv", "p", "plus", "vp", "ip", "inplus", "+", "in_p", "1"),
    "-": ("in-", "inn", "-in", "vin-", "inv", "n", "minus", "vn", "im", "inminus", "-", "in_n", "2"),
    "V+": ("v+", "vcc", "vdd", "vs+", "+vs", "vpos", "vccp", "avdd", "99", "vplus", "3"),
    "V-": ("v-", "vee", "vss", "vs-", "-vs", "vneg", "gnd", "50", "vminus", "4"),
    "OUT": ("out", "o", "output", "vout", "vo", "5"),
}  # fmt: skip


class LibraryError(ModelError):
    """A model that cannot be used."""


# --------------------------------------------------------------------------- #
# Definitions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Definition:
    """A ``.model`` or ``.subckt`` that is not inside another."""

    name: str
    kind: str  # such as NPN, or SUBCKT
    ports: tuple[str, ...]
    text: str
    is_p_channel: bool = False

    @property
    def is_subcircuit(self) -> bool:
        return self.kind == "SUBCKT"

    @property
    def family(self) -> str:
        """The built-in symbol for a simple model, or an empty string."""
        if self.kind == "VDMOS":
            return "pmos" if self.is_p_channel else "nmos"
        return _FAMILY.get(self.kind, "")


def definitions(text: str, is_strict: bool = True) -> list[Definition]:
    """Find the outer definitions in SPICE text.

    Args:
        text: Any SPICE text; everything else in it is skipped.
        is_strict: Whether damaged definitions are errors. Else they are left out.

    Raises:
        LibraryError: if a subcircuit is not closed, or a name is missing.
    """
    found: list[Definition] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    index = 0
    while index < len(lines):
        start, card = index, lines[index].strip().lower()
        index += 1
        if not card.startswith((".model", ".subckt")):
            continue
        end = index
        while index < len(lines) and (not (line := lines[index].strip()) or line[0] in "+*"):
            index += 1
            end = index if line[:1] == "+" else end
        header = " ".join(line.strip().lstrip("+").partition(";")[0].strip() for line in lines[start:end] if line.strip()[:1] != "*")
        words = [word for word in split_tokens(header) if word.lower() != "params:"]
        if len(words) < 2:
            if not is_strict:
                continue
            raise LibraryError(f"line {start + 1}: {words[0]} needs a name")
        if card.startswith(".model"):
            match = re.match(r"\.model\s+([^\s(]+)\s+([^\s(]+)(.*)$", header, re.IGNORECASE)
            if match is None:
                if not is_strict:
                    continue
                raise LibraryError(f"line {start + 1}: .model needs a name and a type, such as .model {words[1]} NPN(...)")
            is_p = re.search(r"\bpchan\b", match.group(3), re.IGNORECASE) is not None
            body = "\n".join(line.rstrip() for line in lines[start:end])
            found.append(Definition(match.group(1), match.group(2).upper(), (), body, is_p))
            index = end
            continue
        depth, index = 1, end
        while depth and index < len(lines):
            inner = lines[index].strip().lower()
            depth += inner.startswith(".subckt") - inner.startswith(".ends")
            index += 1
        if depth:
            if not is_strict:
                index = end
                continue
            raise LibraryError(f"the subcircuit {words[1]} has no .ends")
        ports = [word for word in split_parameters(words)[0][2:] if word.lower() != "optional:"]
        ports = [word for word in ports if "=" not in word]
        found.append(Definition(words[1], "SUBCKT", tuple(ports), "\n".join(line.rstrip() for line in lines[start:index])))
    return found


def match_pins(symbol: SymbolDef, ports: Sequence[str]) -> tuple[int, ...] | None:
    """Return the number of the symbol's pin for each port, or None if they do not fit.

    Known names are used if all are known. Else the order is the usual one.
    """
    pins = symbol.ordered_pins
    if len(pins) != len(ports):
        return None
    known: list[int] = []
    for port in ports:
        name = port.casefold()
        fits = [p.number for p in pins if name == p.name.casefold() or name in _PIN_NAMES.get(p.name.upper(), ())]
        if len(fits) != 1:
            break
        known += fits
    if len(set(known)) == len(ports):
        return tuple(known)
    return tuple(pin.number for pin in pins)


def renumbered(symbol: SymbolDef, order: Sequence[int]) -> SymbolDef:
    """Give the pins the numbers of the ports they belong to."""
    if sorted(order) != sorted(pin.number for pin in symbol.pins):
        raise LibraryError(f"{symbol.name}: every pin must be used once")
    places = {number: place for place, number in enumerate(order, start=1)}
    pins = tuple(Pin(places[pin.number], pin.name, pin.position, pin.type) for pin in symbol.pins)
    return replace(symbol, pins=pins)


def symbol_for(
    definition: Definition, text: str, base: SymbolDef | None = None, order: Sequence[int] | None = None
) -> SymbolDef:
    """Return a symbol that carries a model.

    Args:
        definition: What the symbol stands for.
        text: All of the SPICE text, with what the definition needs.
        base: How it looks; chosen by the kind of model if omitted.
        order: The pin number of ``base`` for each port of a subcircuit.
    """
    if base is None:
        if definition.is_subcircuit:
            half = (len(definition.ports) + 1) // 2
            names = _unique(definition.ports)
            base = make_box_symbol(definition.name, names[:half], names[half:])
        elif definition.family:
            base = BUILTIN_SYMBOLS[definition.family]
        else:
            raise LibraryError(f"{definition.name}: models of type {definition.kind} have no symbol of their own")
    prefix = base.reference_prefix or base.prefix
    template = base.spice_template
    if definition.is_subcircuit:
        fitting = match_pins(base, definition.ports) if order is None else tuple(order)
        if fitting is None:
            raise LibraryError(
                f"{definition.name} has {len(definition.ports)} nodes, but the symbol has {len(base.pins)} pins"
            )
        base, letter, template = renumbered(base, fitting), "X", ""
    else:
        letter = _LETTERS.get(definition.family) or _OTHER_MODELS.get(definition.kind, "")
        if letter != (prefix if base.prefix == "X" else base.prefix):
            raise LibraryError(f"{definition.name} is a model of type {definition.kind}, which does not fit this symbol")
        _check_polarity(base, definition.name, definition.family)
        if definition.family in ("nmos", "pmos"):
            is_plain = len(base.pins) == 4
            template = "" if is_plain else BUILTIN_SYMBOLS["nmos"].spice_template
            template = VDMOS_TEMPLATE if definition.kind == "VDMOS" else template
    return replace(
        base, prefix=letter, reference_prefix=prefix, spice_template=template, default_value=definition.name,
        models={definition.name: text}, behavior="",
    )  # fmt: skip


def polarity(symbol: SymbolDef) -> str:
    """Return the family that a symbol is drawn as, such as ``pnp``; empty if that is unknown."""
    for family in ("npn", "pnp", "njf", "pjf", "nmos", "pmos"):
        if any(name in BUILTIN_SYMBOLS and BUILTIN_SYMBOLS[name].graphics == symbol.graphics for name in (family, f"{family}4")):
            return family
    return ""


def _check_polarity(symbol: SymbolDef, name: str, family: str) -> None:
    drawn = polarity(symbol)
    if drawn and family and drawn != family:
        raise LibraryError(f"{name} is a model of type {family.upper()}, which does not fit this {drawn.upper()} symbol")


def _unique(names: Iterable[str]) -> list[str]:
    result: list[str] = []
    for name in names:
        result.append(name if name not in result else f"{name}_{len(result) + 1}")
    return result


def accepts_model(symbol: SymbolDef) -> bool:
    """Tell if a user can give the part a model of its own."""
    return not symbol.behavior and symbol.prefix in tuple("QJMDXSZ")


def set_model(component: Component, text: str) -> None:
    """Give a placed part its own SPICE text, or take it away if the text is empty.

    For a part that is a subcircuit, the lines inside are enough; the first and
    last line are then added.

    Raises:
        LibraryError: if the text does not fit the part.
    """
    symbol, text = component.symbol, text.strip()
    if not text:
        component.symbol = replace(symbol, models={})
        return
    code = "\n".join(line.partition(";")[0] for line in text.splitlines() if not line.lstrip().startswith("*"))
    if code.count("(") != code.count(")"):
        raise LibraryError(f"the text has {code.count('(')} opening but {code.count(')')} closing parentheses")
    found = definitions(text)
    if not found:
        if symbol.prefix != "X":
            raise LibraryError("a model starts with .model or .subckt")
        name = component.value.split()[0] if component.value.split() else "CUSTOM"
        ports = " ".join(re.sub(r"[^\w+-]", "_", pin.name) for pin in symbol.ordered_pins)
        text = f".subckt {name} {ports}\n{text}\n.ends"
        found = definitions(text)
    wanted = (component.value.split() or [""])[0].casefold()
    chosen = next((item for item in found if item.name.casefold() == wanted), None)
    if chosen is None:  # the last one mostly uses those before it, if it is a subcircuit
        chosen = next((item for item in found if item.is_subcircuit), found[0])
    base, order = symbol, None
    family = chosen.family
    if family in _LETTERS and family != "diode" and len(symbol.pins) == 3:
        _check_polarity(symbol, chosen.name, family)
        base = BUILTIN_SYMBOLS[family]
        if (symbol.reference_prefix or symbol.prefix) != base.prefix:
            raise LibraryError(f"{chosen.name} is a model of type {chosen.kind}, which does not fit this symbol")
        numbers = {pin.name: pin.number for pin in base.pins}
        pins: tuple[Pin, ...] = symbol.pins
        if numbers.keys() == {pin.name for pin in pins}:  # else they are in order already
            pins = tuple(Pin(numbers[pin.name], pin.name, pin.position, pin.type) for pin in pins)
        base = replace(base, name=symbol.name, graphics=symbol.graphics, pins=pins, description=symbol.description, category=symbol.category)
    elif chosen.is_subcircuit and symbol.prefix == "X" and len(symbol.pins) == len(chosen.ports):
        order = [pin.number for pin in symbol.ordered_pins]  # as it is
    result = symbol_for(chosen, text, base, order)
    if result.prefix != symbol.prefix or chosen.is_subcircuit:
        component.params = {} if result.prefix != symbol.prefix else component.params
    component.symbol = result
    component.value = chosen.name


def apply_part(component: Component, part: Part) -> bool:
    """Give a placed component the model of a part, if both have the same pins.

    The drawing stays as it is. Returns False if the pins differ.

    Raises:
        LibraryError: if one is, for example, a PNP and the other an NPN transistor.
    """
    new = part.symbol_def()
    if {pin.name: pin.position for pin in new.pins} != {pin.name: pin.position for pin in component.symbol.pins}:
        return False
    if new.auto_reference_prefix != component.symbol.auto_reference_prefix:
        return False
    _check_polarity(component.symbol, part.name, polarity(new))
    component.symbol = replace(new, graphics=component.symbol.graphics)
    component.value = new.default_value
    return True


def rename_own_model(component: Component, value: str) -> None:
    """Change the value of a subcircuit part, and with it the name of its own model."""
    old, new = (component.value.split() or [""])[0], (value.split() or [""])[0]
    models = component.symbol.models
    if component.symbol.prefix == "X" and new and new not in models and old in models:
        renamed = {new if name == old else name: renamed_model(card, old, new) for name, card in models.items()}
        component.symbol = replace(component.symbol, models=renamed)
    component.value = value


def part_of(component: Component, name: str, category: str) -> Part:
    """Make a library entry of a placed component with its own model.

    Raises:
        LibraryError: if it has no model.
    """
    text, pins = model_text(component), component.symbol.ordered_pins
    if not text:
        raise LibraryError(f"{component.reference} has no model of its own")
    model = next(key for key, card in component.symbol.models.items() if card == text)
    places = {pin.name: pin.position for pin in pins}
    for symbol in (*BUILTIN_SYMBOLS.values(), *LOGIC_SYMBOLS.values()):
        if {pin.name: pin.position for pin in symbol.pins} == places and symbol.auto_reference_prefix == component.symbol.auto_reference_prefix:
            numbers = {pin.name: pin.number for pin in symbol.pins}
            order = tuple(numbers[pin.name] for pin in pins) if component.symbol.prefix == "X" else ()
            # Zener diodes and others have the same pins as plain ones; they differ in their lines.
            if symbol.graphics == component.symbol.graphics or symbol.prefix == "X":
                return Part(name, category, text, symbol.name, model, order=order)
    drawn = replace(component.symbol, name=name, models={})
    left = tuple(pin.name for pin in pins if pin.position.x < 0)
    right = tuple(pin.name for pin in pins if pin.position.x >= 0)
    order = tuple((*left, *right).index(pin.name) + 1 for pin in pins)
    box = Part(name, category, text, "", model, order=order, left=left, right=right)
    shape = {(item.kind, item.points) for item in component.symbol.graphics if item.kind is not GraphicKind.TEXT}
    if {(item.kind, item.points) for item in box.symbol_def().graphics if item.kind is not GraphicKind.TEXT} == shape:
        return box
    return Part(name, category, text, "", model, drawing=symbol_to_dict(drawn))


def model_text(component: Component) -> str:
    """Return the SPICE text that a part carries for its present value."""
    words = component.value.casefold().split()
    return next((card for name, card in component.symbol.models.items() if name.casefold() in words), "")


# --------------------------------------------------------------------------- #
# Parts
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Part:
    """An entry of the library.

    Attributes:
        name: What it is called, such as ``BC547B``.
        symbol: The name of a built-in symbol, or empty for a box.
        text: The SPICE text; its last or only definition may have another name.
        model: The name of the definition.
        order: The pin number of the symbol for each port of a subcircuit.
        left, right: The pins of a box; ``order`` counts them, left side first.
        note: Something the user should know, such as where the model is from.
        words: More to be found by, such as ``opamp dual``.
        drawing: A symbol of the user, as from :func:`symbol_to_dict`. Its pins
            are numbered as the nodes of the model, and it may do without one.
    """

    name: str
    category: str
    text: str
    symbol: str = ""
    model: str = ""
    description: str = ""
    order: tuple[int, ...] = ()
    left: tuple[str, ...] = ()
    right: tuple[str, ...] = ()
    note: str = ""
    words: str = ""
    drawing: Mapping[str, Any] = field(default_factory=dict)
    path: Path | None = field(default=None, compare=False)

    @property
    def key(self) -> str:
        """The name in the form it is searched by."""
        return plain_name(self.name)

    def symbol_def(self) -> SymbolDef:
        """Return the symbol to place. Raises :class:`LibraryError` if the model is unusable."""
        drawn = self._drawn()
        if drawn is not None and not self.text:
            return replace(drawn, name=self.name, description=self.description or self.name, category=self.category)
        found = definitions(self.text)
        wanted = (self.model or self.name).casefold()
        chosen = next((item for item in found if item.name.casefold() == wanted), found[0] if found else None)
        if chosen is None:
            raise LibraryError(f"{self.name} has no model")
        base = BUILTIN_SYMBOLS.get(self.symbol) or LOGIC_SYMBOLS.get(self.symbol)
        if self.left or self.right:
            base = make_box_symbol(self.name, self.left, self.right)
        if self.symbol and base is None:
            raise LibraryError(f"{self.name}: there is no symbol called {self.symbol}")
        order: Sequence[int] | None = self.order or None
        if drawn is not None:
            base, order = drawn, [pin.number for pin in drawn.ordered_pins]
        result = symbol_for(chosen, self.text, base, order)
        description = " \u2013 ".join(part for part in (self.name, self.description or self.category) if part)
        return replace(result, name=self.name, description=description, category=self.category)

    def _drawn(self) -> SymbolDef | None:
        if not self.drawing:
            return None
        try:
            return symbol_from_dict(self.drawing)
        except (KeyError, TypeError, ValueError) as exc:
            raise LibraryError(f"{self.name}: the drawing is damaged") from exc

    def header(self) -> str:
        """Return the comment that goes in front of the model."""
        values = {name: getattr(self, name) for name in _FIELDS}
        text: str = json.dumps({name: value for name, value in values.items() if value}, ensure_ascii=False)
        return _HEADER + text


_FIELDS = ("name", "category", "symbol", "model", "description", "order", "left", "right", "note", "words", "drawing")


def plain_name(text: str) -> str:
    """Return a name as it is searched: small letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def read_parts(path: Path) -> list[Part]:
    """Read a library file. Raises :class:`LibraryError` if it is damaged."""
    try:
        text = decode_text(path.read_bytes())
    except OSError as exc:
        raise LibraryError(f"cannot read {path.name}: {exc.strerror}") from exc
    pieces = re.split(rf"(?m)^{re.escape(_HEADER)}", text)
    parts = []
    for piece in pieces[1:]:
        first, _, body = piece.partition("\n")
        try:
            data = json.loads(first)
            for name in ("order", "left", "right"):
                data[name] = tuple(data.get(name, ()))
            part = Part(text=body.strip(), path=path, **{name: value for name, value in data.items() if name in _FIELDS})
        except (ValueError, TypeError) as exc:
            raise LibraryError(f"{path.name}: damaged entry: {first[:60]}") from exc
        parts.append(part)
    if len(pieces) == 1:
        parts = [part_from(item, text, path.stem, path) for item in definitions(text)]
    return parts


def part_from(definition: Definition, text: str, category: str, path: Path | None = None) -> Part:
    """Make an entry of a definition in someone's file, with a guess at its symbol."""
    return Part(
        definition.name, category, extract(text, definition.name), suggest_symbol(definition), definition.name, path=path
    )


def suggest_symbol(definition: Definition) -> str:
    """Guess a built-in symbol; empty means a box."""
    if not definition.is_subcircuit:
        return definition.family
    ports = [port.casefold() for port in definition.ports]
    body = definition.text.casefold()
    if len(ports) == 2 and {"a", "k"} == set(ports) or set(ports) == {"anode", "cathode"}:
        return "diode"
    if len(ports) == 3:
        for family in ("nmos", "npn"):
            pins = BUILTIN_SYMBOLS[family].ordered_pins
            if all(any(port in _PIN_NAMES[pin.name] for port in ports) for pin in pins):
                kind = {"nmos": r"\bpmos\b|\bpchan\b", "npn": r"\bpnp\b"}[family]
                other = {"nmos": "pmos", "npn": "pnp"}[family]
                return other if re.search(kind, body) else family
        types: list[str] = re.findall(r"^\s*\.model\s+\S+\s+(\w+)", body, re.MULTILINE)
        for kind in types:  # the first transistor is mostly the main one
            if kind in ("nmos", "pmos", "npn", "pnp", "njf", "pjf"):
                return kind
        return "nmos" if "vdmos" in types else ""
    if len(ports) == 5 and re.search(r"op-?amp|operational|\bgbw\b|slew|poly\(5\)|poly\(2\)", body):
        return "opamp"
    named = BUILTIN_SYMBOLS["opamp"]
    if len(ports) == 5 and all(any(port in _PIN_NAMES[pin.name] for port in ports) for pin in named.pins):
        return "opamp"
    return ""


def extract(text: str, name: str) -> str:
    """Return one definition and all others in the text that it uses.

    Global parameters and functions are included if there are any.
    """
    found = {item.name.casefold(): item for item in definitions(text, is_strict=False)}
    wanted, chosen = [name.casefold()], dict[str, Definition]()
    while wanted:
        key = wanted.pop()
        if key in chosen or key not in found:
            continue
        chosen[key] = found[key]
        if found[key].is_subcircuit:
            words = set(re.split(r"[\s=(){},]+", found[key].text.casefold()))
            wanted += [word for word in found if word in words]
    first = [item.text for key, item in chosen.items() if key == name.casefold()]
    rest = [item.text for key, item in chosen.items() if key != name.casefold()]
    return "\n".join([*first, *_globals(text), *rest])


def _globals(text: str) -> list[str]:
    """Return the ``.param`` and ``.func`` lines outside subcircuits, with their continuations."""
    kept, depth, is_kept = [], 0, False
    for line in text.splitlines():
        card = (line.split(None, 1) or [""])[0].lower()
        depth += (card == ".subckt") - (card == ".ends")
        if line.lstrip().startswith("+"):
            kept += [line.rstrip()] if is_kept else []
            continue
        is_kept = depth == 0 and card in (".param", ".params", ".func")
        kept += [line.rstrip()] if is_kept else []
    return kept


# --------------------------------------------------------------------------- #
# The library
# --------------------------------------------------------------------------- #


def standard_folder() -> Path:
    """The folder with the parts that come with the program."""
    return Path(__file__).resolve().parent.parent / "library"


def user_folder() -> Path:
    """The folder for the user's own parts, which updates of the program leave alone."""
    chosen = os.environ.get("OPENSIMEDA_LIBRARY")
    if chosen:
        return Path(chosen)
    portable = portable_folder()
    return (portable if portable is not None else Path.home() / "OpenSimEDA") / "library"


def portable_folder() -> Path | None:
    """The folder for everything that is saved, if the program is on a stick; None if it is installed.

    A file called ``portable`` next to ``main.py`` tells that it is.
    """
    root = Path(__file__).resolve().parent.parent
    return root / "user" if (root / "portable").exists() else None


class Library:
    """All parts that can be placed, by name.

    Args:
        standard: The folder of the program.
        own: The folder of the user, which is made when something is saved.
    """

    def __init__(self, standard: Path | None = None, own: Path | None = None) -> None:
        self.standard = standard_folder() if standard is None else standard
        self.own = user_folder() if own is None else own
        self.errors: list[str] = []
        self._parts: dict[str, Part] = {}
        self._searched: list[tuple[Part, str, str]] = []
        self.reload()

    def reload(self) -> None:
        """Read all files again. Those that are damaged end up in ``errors``."""
        self.errors, self._parts = [], {}
        for folder in (self.standard, self.own):
            for path in sorted(folder.glob("*.lib")) if folder.is_dir() else ():
                try:
                    self._parts.update({part.name.casefold(): part for part in read_parts(path)})
                except LibraryError as exc:
                    self.errors.append(str(exc))
        self._prepare()

    def _prepare(self) -> None:
        self._searched = [
            (part, part.key, f"{about} {about.replace('-', '')}")
            for part in self._parts.values()
            for about in [f"{part.name} {part.category} {part.description} {part.words} {part.symbol}".casefold()]
        ]

    def __len__(self) -> int:
        return len(self._parts)

    def __iter__(self) -> Iterator[Part]:
        return iter(self._parts.values())

    def __contains__(self, name: str) -> bool:
        return name.casefold() in self._parts

    def __getitem__(self, name: str) -> Part:
        return self._parts[name.casefold()]

    def is_own(self, part: Part) -> bool:
        """Tell if a part belongs to the user, and can be removed."""
        return part.path is not None and part.path.parent == self.own

    def categories(self) -> list[str]:
        """Return the categories in the order of the files."""
        return list(dict.fromkeys(part.category for part in self))

    def search(self, text: str) -> list[Part]:
        """Return the parts that match, the best first.

        ``lm 358n`` finds LM358, and so does ``ml358`` with its slip of the pen.
        """
        words = text.casefold().split()
        if not words:
            return list(self)
        plain = plain_name(text)
        ranked: list[tuple[int, int, str, Part]] = []
        for part, key, about in self._searched:
            if key == plain:
                rank = 0
            elif plain and key.startswith(plain):
                rank = 1
            elif plain and plain in key or all(word in about for word in words):
                rank = 2
            elif len(key) >= 4 and plain.startswith(key) and len(plain) - len(key) <= 3:
                rank = 3  # with the letters of a package, as in LM358N
            else:
                continue
            ranked.append((rank, len(key), key, part))
        if not ranked and len(plain) >= 4:
            for part, key, _ in self._searched:
                if abs(len(key) - len(plain)) <= 2 and key[:1] in plain[:2]:
                    likeness = SequenceMatcher(None, plain, key).ratio()
                    if likeness >= 0.7:
                        ranked.append((100 - int(likeness * 100), len(key), key, part))
        return [part for *_, part in sorted(ranked, key=lambda item: item[:3])]

    def save(self, part: Part) -> Part:
        """Add a part to the user's own, or replace the one with that name.

        Raises:
            LibraryError: if the part cannot be used or the file not written.
        """
        part.symbol_def()  # finds what is wrong with it
        path = self.own / USER_FILE
        stored = replace(part, path=path)
        kept = [item for item in self if item.path == path and item.name.casefold() != part.name.casefold()]
        self._write(path, [*kept, stored])
        self.reload()
        return self[part.name]

    def remove(self, part: Part) -> None:
        """Delete one of the user's own parts."""
        if part.path is None or not self.is_own(part):
            raise LibraryError(f"{part.name} belongs to the program and cannot be removed")
        self._write(part.path, [item for item in self if item.path == part.path and item.name != part.name])
        self.reload()

    @staticmethod
    def _write(path: Path, parts: Sequence[Part]) -> None:
        text = "\n".join(f"{part.header()}\n{part.text}\n" for part in parts)
        spare = path.with_name(f"{path.name}.{new_id()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            spare.write_text(text, "utf-8")
            os.replace(spare, path)
        except OSError as exc:
            spare.unlink(missing_ok=True)
            raise LibraryError(f"cannot write {path}: {exc.strerror}") from exc