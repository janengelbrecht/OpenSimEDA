"""NI Multisim: design files (``.ms14`` and its predecessors), and the netlists it exports.

National Instruments does not document the design files. What is read here is
the electrical side: the parts, the nets at their pins, and the SPICE templates
and models inside. The circuit is then drawn anew. Virtual instruments become
ours; those that we lack are left out with a message.
"""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from core.models import Component, Project, SymbolDef
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import ImportResult, ParseError, read_text
from io_parsers.pkware import PackError, explode
from io_parsers.spice import SpiceFile, Statement, parse_spice, to_project

_PACKED = (b"MSMCompressedElectronicsWorkbenchXML", b"CompressedElectronicsWorkbenchXML")
_MOST = 128 * 1024 * 1024  # of text in a file; real ones have a few megabytes
_LARGEST_BLOCK = 4 * 1024 * 1024
SUFFIXES = (".ms14", ".ms13", ".ms12", ".ms11", ".ms10")


# --------------------------------------------------------------------------- #
# The file
# --------------------------------------------------------------------------- #


def unpack(data: bytes) -> str:
    """Return the XML text of a design file.

    Raises:
        ParseError: if it is not a design of Multisim 10 or later, or damaged.
    """
    head = next((mark for mark in _PACKED if data.startswith(mark)), None)
    if head is None:
        if b"ElectronicsWorkbench" not in data[:400]:
            raise ParseError("this is not a design of Multisim 10 or later")
        text = data
    else:
        pieces, position = [], len(head) + 8
        if len(data) < position:
            raise ParseError("the file ends too early")
        total = int(struct.unpack_from("<Q", data, len(head))[0])
        if total > _MOST:
            raise ParseError("the file is too large")
        size = 0
        while size < total:
            if position + 8 > len(data):
                raise ParseError("the file ends too early")
            full, packed = struct.unpack_from("<II", data, position)
            block = data[position + 8 : position + 8 + packed]
            if len(block) < packed or full > _LARGEST_BLOCK or full == 0:
                raise ParseError("the file is damaged")
            try:
                pieces.append(explode(block, full))
            except PackError as exc:
                raise ParseError(f"the file is damaged: {exc}") from exc
            position += 8 + packed
            size += full
        text = b"".join(pieces)
    return text.decode("utf-8-sig", "replace").replace("\0", "")


def decode(text: str | None) -> str:
    """Return a text without the marks that Multisim puts on it."""
    if not text:
        return ""
    if text.startswith("&ASC"):
        return text[4:]
    if text.startswith("&UNI"):
        text = re.sub(r"_uc1([0-9A-Fa-f]{4})", lambda match: chr(int(match[1], 16)), text[4:])
        return re.sub(r"_uc[0-9A-Fa-f]+$", "", text)
    return text


# --------------------------------------------------------------------------- #
# Parts and nets
# --------------------------------------------------------------------------- #


@dataclass
class _Part:
    """An electrical part of the design."""

    reference: str
    template: str = ""
    params: list[str] = field(default_factory=list)
    strings: list[str] = field(default_factory=list)
    model: str = ""
    texts: str = ""  # everything that is written in it
    pins: dict[str, str] = field(default_factory=dict)  # name and net


def _local(element: ElementTree.Element) -> str:
    return element.tag.rpartition("}")[2]


def _child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    return next((item for item in element.iter() if _local(item) == name), None)


class Design:
    """What a design file says about its circuit."""

    def __init__(self, text: str) -> None:
        if "<!DOCTYPE" in text[:2000] or "<!ENTITY" in text:
            raise ParseError("the file has definitions that designs of Multisim do not have")
        try:
            root = ElementTree.fromstring(re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f]", "", text))
        except ElementTree.ParseError as exc:
            raise ParseError(f"the file is damaged: {exc}") from exc
        self.models: dict[str, str] = {}
        self.parts: list[_Part] = []
        self._read(root)

    def _read(self, root: ElementTree.Element) -> None:
        items: dict[str, ElementTree.Element] = {}
        for item in root.iter():
            if _local(item) == "Item" and (key := item.get("CiID")) and len(item):
                items.setdefault(key, item[0])
        nets = {key: decode(item.get("LocalName")) for key, item in items.items() if _local(item) == "CiNode"}
        models: dict[str, str] = {}
        for key, item in items.items():
            if _local(item) == "CiModel":
                models[key] = decode(item.get("LocalName"))
                text = _child(item, "CiaCString")
                if text is not None and (body := decode(text.get("String")).strip()):
                    self.models.setdefault(models[key], body)
        parts = {key: self._part(item, models) for key, item in items.items() if _local(item) == "CiComponent"}
        for item in items.values():
            if _local(item) != "CiPort" or (part := parts.get(item.get("Component", ""))) is None:
                continue
            nodes = _child(item, "Nodes")
            net = next((nets[key] for node in (nodes if nodes is not None else ()) if (key := node.get("CiID", "")) in nets), "")
            part.pins[decode(item.get("LocalName"))] = net
        self.parts = [part for part in parts.values() if part.pins]

    @staticmethod
    def _part(item: ElementTree.Element, models: Mapping[str, str]) -> _Part:
        part = _Part(decode(item.get("LocalName")), model=models.get(item.get("Model", ""), ""))
        template = _child(item, "CiaSpiceTmpltExprt")
        if template is not None:
            part.template = decode(template.get("String")).strip()
        params = _child(item, "CiaParamList")
        values = _child(params, "parameters") if params is not None else None
        if values is not None:
            part.params = [decode(value.get("Value")) for value in values if value.get("Value") is not None]
        strings = _child(item, "CiaCollString")
        inside = _child(strings, "strings") if strings is not None else None
        if inside is not None:
            part.strings = [decode(next(iter(value.attrib.values()), value.text or "")) for value in inside]
        part.texts = "\n".join(decode(value) for element in item.iter() for value in element.attrib.values() if len(value) > 6)
        return part


# --------------------------------------------------------------------------- #
# From templates to SPICE
# --------------------------------------------------------------------------- #


def _node(net: str, part: _Part, pin: str) -> str:
    """Return a net as a word of SPICE; one that is not connected gets a name of its own."""
    return re.sub(r"[\s()=,;{}]", "_", net) or f"NC_{part.reference}_{pin}"


def expand(part: _Part) -> str | None:
    """Fill in the SPICE template of a part, or return None if it is not understood."""
    template = part.template
    numbers = [int(number) for number in re.findall(r"#(\d+)", template)]
    first = 1 if numbers and 0 not in numbers and max(numbers) >= len(part.params) else 0
    pins = sorted(part.pins, key=len, reverse=True)
    result, position = [], 0
    while position < len(template):
        rest = template[position:]
        if rest.startswith("%p"):
            result.append(part.reference)
            position += 2
        elif rest.startswith("%m"):
            result.append(part.model or (part.strings[3] if len(part.strings) > 3 else ""))
            position += 2
        elif rest.startswith("%t"):
            name = next((pin for pin in pins if rest[2:].startswith(pin)), None)
            if name is None:
                return None
            result.append(_node(part.pins[name], part, name))
            position += 2 + len(name)
        elif match := re.match(r"%S(\d+)", rest):
            if int(match[1]) >= len(part.strings):
                return None
            result.append(part.strings[int(match[1])])
            position += match.end()
        elif match := re.match(r"#(\d+)", rest):
            index = int(match[1]) - first
            if not 0 <= index < len(part.params):
                return None
            result.append(part.params[index])
            position += match.end()
        elif match := re.match(r"<([^<>\n]*)>", rest):  # arithmetic
            inner = expand(replace(part, template=match[1]))
            if inner is None:
                return None
            result.append(f"{{{inner}}}")
            position += match.end()
        elif rest[0] == "%":
            return None
        else:
            result.append(rest[0])
            position += 1
    text = "".join(result).replace("\r", "")
    return text if text.strip() else None


_PIN_ORDER = {"D": ("A", "K"), "Q": ("C", "B", "E", "S"), "M": ("D", "G", "S", "B"), "J": ("D", "G", "S")}


def guess(part: _Part) -> str | None:
    """Return the line of a simple part without a template, or None if it is not one."""
    letter = part.reference[:1].upper()
    value = part.params[0] if part.params else ""
    names = sorted(part.pins, key=lambda pin: (not pin.isdigit(), int(pin) if pin.isdigit() else 0, pin))
    nodes = [_node(part.pins[name], part, name) for name in names]
    if len(nodes) == 1 and re.match(r"(?:v(?:cc|dd|ee|ss)|digital_power)", part.reference, re.IGNORECASE):
        return f"V_{part.reference} {nodes[0]} 0 DC {value or '5'}"
    if letter in "RCLVI" and len(nodes) == 2 and value:
        return f"{part.reference} {' '.join(nodes)} {'DC ' if letter in 'VI' else ''}{value}"
    order = _PIN_ORDER.get(letter)
    model = part.model
    if order is None or not model:
        return None
    by_name = {name.upper()[:1]: node for name, node in zip(names, nodes)}
    found = [by_name[name] for name in order if name in by_name]
    if len(found) != len(nodes):
        return None
    if letter == "M" and len(found) == 3:
        found.append(found[2])
    return f"{part.reference} {' '.join(found)} {model}"


# --------------------------------------------------------------------------- #
# Instruments
# --------------------------------------------------------------------------- #

_INSTRUMENT_RE = re.compile(r"[xX]?(X(?:MM|SC|FG|WM|BP|FC|WG|LC|LA|IV|DA|SA|NA|CP))\d+$")
_NAMES = {"XMM": "multimeter", "XSC": "oscilloscope", "XFG": "function generator", "XWM": "wattmeter", "XBP": "Bode plotter",
          "XFC": "frequency counter", "XWG": "word generator", "XLC": "logic converter", "XLA": "logic analyzer", "XIV": "IV analyzer",
          "XDA": "distortion analyzer", "XSA": "spectrum analyzer", "XNA": "network analyzer", "XCP": "current probe"}  # fmt: skip
_LETTERS = {"A": "1", "B": "2", "C": "3", "D": "4", "+": "1", "-": "2"}


def instrument_kind(reference: str) -> str:
    """Return the kind of an instrument, such as ``XSC``, or nothing if it is another part."""
    match = _INSTRUMENT_RE.match(reference)
    return match[1].upper() if match else ""


class _Instruments:
    """Replaces the instruments of Multisim with ours."""

    def __init__(self, result: ImportResult) -> None:
        self._result = result
        self.parts: list[tuple[Component, list[str]]] = []
        self.lines: list[str] = []

    def _add(self, name: str, reference: str, nodes: Sequence[str], **params: str) -> None:
        symbol: SymbolDef = BUILTIN_SYMBOLS[name]
        count = len(symbol.pins)
        filled = [node or f"NC_{reference}_{index}" for index, node in enumerate([*nodes, *[""] * count][:count], start=1)]
        self.parts.append((Component(symbol, reference, value=symbol.default_value, params={**symbol.default_params, **params}), filled))

    def replace(self, reference: str, pins: Mapping[str, str], texts: str = "") -> None:
        """Add our instrument for one of Multisim, whose nets are given by pin number."""
        kind = instrument_kind(reference)
        reference = reference[reference.upper().index(kind) :]
        by_number = {_LETTERS.get(name, name): node for name, node in pins.items()}

        def at(*names: int) -> list[str]:
            return [by_number.get(str(name), "") for name in names]

        if kind == "XSC" and (len(by_number) > 6 or "SCOPE_4CH" in texts):
            self._add("oscilloscope4", reference, at(1, 2, 3, 4))
        elif kind == "XSC":
            self._add("oscilloscope2", reference, at(1, 2))
            if any(node not in ("", "0") for node in at(4, 5)):
                self._result.warn(f"{reference}: our oscilloscope measures to ground, not between two points")
        elif kind == "XMM":
            self._add("multimeter", reference, at(1, 2))
        elif kind == "XFG":
            self._add_generator(reference, at(1, 2, 3), texts)
        elif kind == "XBP":
            self._add("bode_plotter", reference, at(1, 3))
        elif kind == "XDA":
            self._add("distortion_analyzer", reference, at(1))
        elif kind == "XLA":
            is_long = any(at(*range(9, 17)))
            self._add("logic_analyzer16" if is_long else "logic_analyzer", reference, at(*range(1, 17 if is_long else 9)))
        elif kind == "XWG":
            is_long = any(at(*range(9, 17)))
            self._add("word_generator16" if is_long else "word_generator", reference, at(*range(1, 17 if is_long else 9)))
            if any(at(*range(17, 33))):
                self._result.warn(f"{reference}: only the first 16 of its bits are connected")
            self._result.warn(f"{reference}: enter its words again; they are not read from the file")
        elif kind == "XWM":
            self._add("wattmeter", reference, at(1, 2, 3, 4))
        elif kind == "XFC":
            self._add("frequency_counter", reference, at(1))
        elif kind == "XIV":
            self._add("iv_analyzer", reference, at(1, 2, 3))
        elif kind == "XNA":
            self._add("network_analyzer", reference, at(1, 2))
        elif kind == "XLC":
            self._add("logic_converter", reference, at(*range(1, 10)))
        else:
            self._result.warn(f"{reference}: there is no {_NAMES[kind]} here, so it is left out")

    def _add_generator(self, reference: str, nodes: Sequence[str], texts: str) -> None:
        plus, common, minus = nodes
        settings = {}
        wave = re.search(r"\b(sin|pulse)\w*\s*\(\s*(\S+)\s+(\S+)\s+([^\s)]+)", texts, re.IGNORECASE)
        if wave and wave[1].lower() == "sin" and all(re.fullmatch(r"[-+\d.eE]+", wave[index]) for index in (2, 3, 4)):
            settings = {"shape": "sine", "offset": wave[2], "amplitude": wave[3], "frequency": wave[4]}
        else:
            self._result.warn(f"{reference}: set its waveform again; it is not read from the file")
        common = common or ("" if plus and minus else "0")
        if plus or not minus:
            self._add("function_generator", reference, [plus, common or f"NC_{reference}_2"], **settings)
        if minus:  # the other output is the same upside down
            self._add("function_generator", f"{reference}_2", [common or f"NC_{reference}_2", minus], **settings)


# --------------------------------------------------------------------------- #
# Designs
# --------------------------------------------------------------------------- #


def tidy_name(name: str) -> str:
    """Return ``R1`` for ``rR1``: Multisim puts the letter of the element in front of each name."""
    if len(name) > 2 and name[0].islower() and name[1].isalpha() and name[0].upper() == name[1].upper():
        return name[1:]
    return name[:1].upper() + name[1:]


def _tidy_lines(text: str) -> Iterator[str]:
    for line in text.splitlines():
        words = line.split(None, 1)
        if words and words[0][0].isalpha() and len(words) > 1:
            yield f"{tidy_name(words[0])} {words[1]}"
        elif line.strip():
            yield line


def design_to_project(design: Design, name: str) -> ImportResult:
    """Draw the circuit of a design."""
    warnings = ImportResult(Project())
    instruments = _Instruments(warnings)
    lines: list[str] = []
    left_out: list[str] = []
    for part in design.parts:
        if instrument_kind(part.reference):
            nodes = {pin: _node(net, part, pin) if net else "" for pin, net in part.pins.items()}
            instruments.replace(part.reference, nodes, f"{part.texts}\n{' '.join(part.strings)}\n{design.models.get(part.model, '')}")
            continue
        text = expand(part) if part.template else None
        text = text if text is not None else guess(part)
        if text is not None:
            lines += _tidy_lines(text)
        elif any(net != "0" for net in part.pins.values()):  # what is only at ground is its symbol
            left_out.append(part.reference)
    models = [text for text in design.models.values() if re.match(r"\s*(?:\*.*\n\s*)*\.(?:model|subckt)\b", text, re.IGNORECASE)]
    netlist = "\n".join([name, *lines, *instruments.lines, *models])
    try:
        source = parse_spice(netlist)
    except ParseError as exc:
        raise ParseError(f"the models in {name} are not understood: {exc}") from exc
    result = to_project(source, name, extra=instruments.parts)
    result.diagnostics += warnings.diagnostics
    if left_out:
        result.warn(f"these parts are not understood, and are left out: {', '.join(left_out[:12])}")
    if not lines and not instruments.parts:
        raise ParseError(f"no parts were found in {name}")
    result.warn("the design was drawn anew from its netlist; compare it with the original before you rely on it")
    return result


def read_project(path: Path) -> ImportResult:
    """Read a design file, as far as its format is known.

    Raises:
        ParseError: if it is not a design of Multisim 10 or later, or damaged.
    """
    return design_to_project(Design(unpack(path.read_bytes())), path.stem)


# --------------------------------------------------------------------------- #
# Exported netlists
# --------------------------------------------------------------------------- #


def is_multisim_netlist(text: str) -> bool:
    """Tell whether Multisim has written a netlist."""
    return bool(re.search(r"^\*.*\bMultisim\b", text[:20000], re.IGNORECASE | re.MULTILINE))


def read_netlist(text: str, name: str, folder: Path | None = None) -> ImportResult:
    """Draw a netlist that Multisim has written, with its names as they are on the schematic."""
    source = parse_spice(text)
    warnings = ImportResult(Project())
    instruments = _Instruments(warnings)
    known = source.subcircuits()
    kept: SpiceFile = replace(source, items=[])
    taken = {item.tokens[0].casefold() for item in source.items if isinstance(item, Statement) and item.is_element}
    for item in source.items:
        if isinstance(item, Statement) and item.is_comment and re.match(r"\*+#+", item.text):
            continue  # marks between the parts
        if isinstance(item, Statement) and item.is_element:
            words = item.tokens
            if instrument_kind(words[0]) and words[-1].casefold() not in known:
                instruments.replace(words[0], {str(index): node for index, node in enumerate(words[1:-1], start=1)})
                continue
            tidy = tidy_name(words[0])
            if tidy.casefold() == words[0].casefold() or tidy.casefold() not in taken:
                item = Statement(re.sub(r"^\s*\S+", lambda _: tidy, item.text, count=1))
        kept.items.append(item)
    kept.items += [Statement(line) for line in instruments.lines]
    result = to_project(kept, name, folder, instruments.parts)
    result.diagnostics += warnings.diagnostics
    return result


def read_netlist_file(path: Path) -> ImportResult:
    """Read a netlist file that Multisim has written."""
    return read_netlist(read_text(path), path.stem, path.parent)
