"""Standard SPICE netlists and libraries: ``.cir``, ``.sp``, ``.net`` and ``.lib``.

:func:`parse_spice` turns text into statements without losing anything, and
:meth:`SpiceFile.text` turns them back. :func:`to_project` draws a netlist as a
schematic, and :func:`from_project` is the way back.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from core.models import (
    Component,
    NetlistGenerator,
    Point,
    Project,
    Schematic,
    Severity,
    SymbolDef,
    TextKind,
    parse_spice_value,
)
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol
from io_parsers.common import (
    ExportResult,
    ImportResult,
    ParseError,
    PartList,
    read_text,
    split_parameters,
    split_tokens,
)
from io_parsers.layout import arrange

_LINE_WIDTH = 110


@dataclass
class Statement:
    """One logical line: an element, a directive or a comment."""

    text: str

    @property
    def is_comment(self) -> bool:
        return not self.text.strip() or self.text.lstrip()[0] == "*"

    @property
    def card(self) -> str:
        """The first word in lower case, such as ``.tran`` or ``r1``."""
        return (self.text.split(maxsplit=1) or [""])[0].lower()

    @property
    def is_element(self) -> bool:
        return not self.is_comment and self.text.lstrip()[0] != "."

    @property
    def tokens(self) -> list[str]:
        """The words without a trailing comment; ``a = b`` is one word."""
        return split_tokens(_without_comment(self.text))

    def lines(self) -> list[str]:
        """Return the text as physical lines of moderate length."""
        # The name of a file stays on the line of its directive, where every program looks for it.
        return [self.text] if self.is_comment or self.card in (".include", ".inc", ".lib") else _wrap(self.text)


@dataclass
class ModelCard(Statement):
    """A ``.model`` line."""

    @classmethod
    def create(cls, name: str, kind: str, params: dict[str, str]) -> ModelCard:
        """Build a card from its parts."""
        inside = " ".join(f"{key}={value}" if value else key for key, value in params.items())
        return cls(f".model {name} {kind}({inside})")

    def _parts(self) -> tuple[str, str, str]:
        body = _without_comment(self.text).split(maxsplit=1)
        match = re.match(r"([^\s(]+)\s*([^\s(]*)\s*\(?(.*)$", body[1] if len(body) > 1 else "", re.DOTALL)
        if match is None:
            return "", "", ""
        rest = match.group(3).strip()
        return match.group(1), match.group(2), rest[:-1] if rest.count(")") > rest.count("(") else rest

    @property
    def name(self) -> str:
        return self._parts()[0]

    @property
    def kind(self) -> str:
        """The type in upper case, such as ``NPN``."""
        return self._parts()[1].upper()

    @property
    def params(self) -> dict[str, str]:
        """Parameters by lower-case name; flags such as ``pchan`` are empty."""
        found = {}
        for token in split_tokens(self._parts()[2].replace(",", " ")):
            name, _, value = token.partition("=")
            found[name.lower()] = value
        return found


@dataclass
class Subcircuit:
    """A ``.subckt`` definition with everything inside it."""

    header: str
    body: list[Item] = field(default_factory=list)
    footer: str = ".ends"

    @classmethod
    def create(cls, name: str, ports: Sequence[str], params: dict[str, str] | None = None) -> Subcircuit:
        """Build an empty subcircuit."""
        settings = [f"{key}={value}" for key, value in (params or {}).items()]
        return cls(" ".join([".subckt", name, *ports, *(["PARAMS:"] if settings else []), *settings]), [], f".ends {name}")

    def _tokens(self) -> tuple[list[str], dict[str, str]]:
        return split_parameters([word for word in split_tokens(_without_comment(self.header)) if word.lower() != "params:"])

    @property
    def name(self) -> str:
        words = self._tokens()[0]
        return words[1] if len(words) > 1 else ""

    @property
    def ports(self) -> list[str]:
        words = self._tokens()[0][2:]
        # PSpice lists nodes that may be left out after "optional:".
        return [word for word in words if word.lower() != "optional:"]

    @property
    def params(self) -> dict[str, str]:
        return self._tokens()[1]

    def lines(self) -> list[str]:
        """Return the definition as physical lines."""
        return [*_wrap(self.header), *(line for item in self.body for line in item.lines()), self.footer]


@dataclass
class Block:
    """Lines kept as they are: ``.control``, or a ``.lib`` section with items."""

    header: str
    body: list[Item] = field(default_factory=list)
    footer: str = ""

    @property
    def section(self) -> str:
        """The name of a library section, or an empty string."""
        words = self.header.split()
        return words[1] if words[0].lower() == ".lib" else ""

    def lines(self) -> list[str]:
        """Return the block as physical lines."""
        return [self.header, *(line for item in self.body for line in item.lines()), self.footer]


Item = Statement | Subcircuit | Block


@dataclass
class SpiceFile:
    """A netlist or library. ``title`` is None for libraries, which have none."""

    title: str | None = None
    items: list[Item] = field(default_factory=list)
    has_end: bool = False
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        """Return the file as text."""
        lines = [] if self.title is None else [self.title]
        lines += [line for item in self.items for line in item.lines()]
        return "\n".join([*lines, *([".end"] if self.has_end else [])]) + "\n"

    def models(self) -> dict[str, ModelCard]:
        """Return the models outside subcircuits by case-folded name."""
        found: dict[str, ModelCard] = {}
        for item in _flat(self.items):
            if isinstance(item, ModelCard):
                found.setdefault(item.name.casefold(), item)
        return found

    def subcircuits(self) -> dict[str, Subcircuit]:
        """Return the outer subcircuits by case-folded name."""
        found: dict[str, Subcircuit] = {}
        for item in _flat(self.items):
            if isinstance(item, Subcircuit):
                found.setdefault(item.name.casefold(), item)
        return found


def _flat(items: Iterable[Item]) -> Iterator[Item]:
    for item in items:
        if isinstance(item, Block) and item.section:
            yield from _flat(item.body)
        else:
            yield item


def _without_comment(text: str) -> str:
    """Remove a trailing ``; comment`` or ``$ comment``."""
    quote = ""
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char == '"':
            quote = char
        elif char == ";" or (char == "$" and text[index - 1 : index].isspace() and text[index + 1 : index + 2].isspace()):
            return text[:index].rstrip()
    return text.rstrip()


def _wrap(text: str) -> list[str]:
    """Break a long line at spaces outside quotes, with ``+`` in front of the rest."""
    lines = []
    while len(text) > _LINE_WIDTH and ";" not in text:
        spaces = [m.start() for m in re.finditer(r"(?<=\S) (?=\S)", text) if text.count('"', 0, m.start()) % 2 == 0]
        spaces = [at for at in spaces if at > 2 and text.count("'", 0, at) % 2 == 0]
        if not spaces:
            break
        cut = max([at for at in spaces if at <= _LINE_WIDTH] or [spaces[0]])
        lines.append(text[:cut])
        text = "+ " + text[cut + 1 :]
    return [*lines, text]


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def parse_spice(text: str, *, has_title: bool = True) -> SpiceFile:
    """Split a netlist into statements.

    Args:
        text: The contents of the file.
        has_title: Whether the first line is a title, as in every netlist
            that can be simulated. Libraries have none.

    Raises:
        ParseError: if a ``.subckt`` is not closed, or a ``.control`` not even
            by ``.end``.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    result = SpiceFile()
    start = 0
    if has_title:
        result.title, start = lines[0].rstrip(), 1
    stack: list[tuple[Subcircuit | Block, int]] = []

    def current() -> list[Item]:
        return stack[-1][0].body if stack else result.items

    for number, raw in enumerate(lines[start:], start=start + 1):
        line = raw.rstrip()
        stripped = line.lstrip()
        card = (stripped.split(maxsplit=1) or [""])[0].lower()
        inner = stack[-1][0] if stack else None
        if isinstance(inner, Block) and not inner.section:  # .control
            if card == ".endc":
                inner.footer = stripped
                stack.pop()
            elif card == ".end":  # ngspice accepts this too
                result.warnings.append(f"line {stack[-1][1]}: .control is closed by .end")
                inner.footer = ".endc"
                stack.pop()
                result.has_end = True
                break
            else:
                inner.body.append(Statement(line))
        elif stripped.startswith("+"):
            _continue(inner, current(), stripped[1:].strip(), number)
        elif not stripped or stripped[0] == "*":
            current().append(Statement(line))
        elif card == ".control":
            stack.append((_opened(current(), Block(stripped)), number))
        elif card == ".subckt":
            stack.append((_opened(current(), Subcircuit(stripped)), number))
        elif card == ".ends":
            if not isinstance(inner, Subcircuit):
                raise ParseError(".ends without .subckt", number)
            inner.footer = stripped
            stack.pop()
        elif card == ".lib" and not has_title and len(stripped.split()) == 2 and "." not in stripped[1:]:
            stack.append((_opened(current(), Block(stripped)), number))
        elif card == ".endl":
            if not isinstance(inner, Block):
                raise ParseError(".endl without .lib", number)
            inner.footer = stripped
            stack.pop()
        elif card == ".end":
            result.has_end = True
            if any(rest.strip() and rest.strip()[0] != "*" for rest in lines[number:]):
                result.warnings.append(f"line {number}: everything after .end is left out")
            break
        else:
            current().append(ModelCard(stripped) if card == ".model" else Statement(stripped))
    if stack:
        raise ParseError(f"{stack[-1][0].header.split()[0]} is never closed", stack[-1][1])
    while result.items and isinstance(last := result.items[-1], Statement) and not last.text.strip():
        result.items.pop()
    return result


_B = TypeVar("_B", Subcircuit, Block)


def _opened(items: list[Item], block: _B) -> _B:
    items.append(block)
    return block


def _continue(inner: Subcircuit | Block | None, items: list[Item], text: str, number: int) -> None:
    """Join a ``+`` line to the statement before it; comments may be in between."""
    for item in reversed(items):
        if isinstance(item, Statement):
            if item.is_comment:
                continue
            item.text = f"{_without_comment(item.text)} {text}".rstrip()
            return
        break
    if isinstance(inner, Subcircuit):
        inner.header = f"{_without_comment(inner.header)} {text}".rstrip()
        return
    raise ParseError("a + line has nothing to continue", number)


def read_spice(path: Path) -> SpiceFile:
    """Read a netlist or, by its suffix, a library."""
    return parse_spice(read_text(path), has_title=path.suffix.lower() in NETLIST_SUFFIXES)


NETLIST_SUFFIXES = (".cir", ".sp", ".net", ".ckt", ".spice")
LIBRARY_SUFFIXES = (".lib", ".sub", ".mod", ".model", ".inc", ".txt", ".ckt", ".bjt", ".dio", ".mos", ".jft")


# --------------------------------------------------------------------------- #
# Libraries
# --------------------------------------------------------------------------- #

# Notes for people. ngspice stops at those that are text.
_RON_RE = re.compile(r"\s*\bron\s*=\s*[^\s)]+", re.IGNORECASE)
_NOTES_RE = re.compile(
    r"\s*\b(?:mfg|type|pn|icrating|vceo|vds|qg|iave|vpk|irms|ipk)\s*=\s*(?:\"[^\"]*\"|[^\s)]+)", re.IGNORECASE
)


@lru_cache(maxsize=64)
def _load_library(path: Path, _stamp: float) -> SpiceFile:
    return parse_spice(read_text(path), has_title=False)


def load_library(path: Path) -> SpiceFile | None:
    """Read a library file, or return None if it cannot be used.

    Unchanged files are kept in memory. Encrypted libraries give None.
    """
    try:
        return _load_library(path, path.stat().st_mtime)
    except (OSError, ParseError):
        return None


def find_definition(library: SpiceFile, name: str) -> str | None:
    """Return a model or subcircuit as text, with all it needs from the file."""
    models, subcircuits = library.models(), library.subcircuits()
    wanted, done, lines = [name.casefold()], set[str](), list[str]()
    while wanted:
        key = wanted.pop()
        item = subcircuits.get(key) or models.get(key)
        if item is None or key in done:
            continue
        done.add(key)
        found = [line for line in item.lines() if not line.lstrip().startswith("*")]
        if isinstance(item, ModelCard):
            found = [_NOTES_RE.sub("", line) for line in found]
            if item.kind == "VDMOS":  # for a diode or a switch, it is the resistance
                found = [_RON_RE.sub("", line) for line in found]
        lines += found
        if isinstance(item, Subcircuit):
            wanted += {word.casefold() for line in found for word in re.split(r"[\s=(){},]+", line)} - done
    return "\n".join(lines) if name.casefold() in done else None


# --------------------------------------------------------------------------- #
# Netlist to schematic
# --------------------------------------------------------------------------- #

_NODE_COUNT = {"R": 2, "C": 2, "L": 2, "V": 2, "I": 2, "B": 2, "D": 2, "F": 2, "H": 2, "W": 2, "S": 4, "J": 3, "Z": 3,
               "T": 4, "O": 4, "U": 3}  # fmt: skip
_CONTROLLED_BY_EXPRESSION = re.compile(r"(?:poly|value|vol|cur|table|laplace|freq|chebyshev)\b", re.IGNORECASE)
_PIN_NAMES = {"D": ("A", "K"), "Q": ("C", "B", "E", "S", "TJ"), "M": ("D", "G", "S", "B"), "J": ("D", "G", "S"),
              "Z": ("D", "G", "S"), "S": ("1", "2", "C+", "C-"), "T": ("1+", "1-", "2+", "2-")}  # fmt: skip


@dataclass
class _Scope:
    """The definitions an element can refer to."""

    models: dict[str, ModelCard]
    subcircuits: dict[str, Subcircuit]


@dataclass
class Element:
    """An element line taken apart."""

    name: str
    nodes: list[str]
    value: str
    params: dict[str, str]


def split_element(statement: Statement, models: dict[str, ModelCard] | None = None) -> Element | None:
    """Tell the nodes of an element from the rest, or return None if there are none.

    ``models`` helps with elements that have a varying number of nodes.
    """
    words = [word for word in statement.tokens if word.lower() != "params:"]
    if not words:
        return None
    letter = words[0][0].upper()
    known = models or {}
    if letter == "X":
        words, params = split_parameters(words)
        return Element(words[0], words[1:-1], words[-1], params) if len(words) > 1 else None
    count = _NODE_COUNT.get(letter)
    if letter in "EG":
        fifth = words[3] if len(words) > 3 else ""
        count = 2 if "=" in fifth or _CONTROLLED_BY_EXPRESSION.match(fifth) else 4
    elif letter in "MQ":
        count = next((i - 1 for i in range(4, len(words)) if words[i].casefold() in known), None)
        if count is None:
            count = 4 if letter == "M" else _guess_bjt_nodes(words)
    if count is None or len(words) <= count:
        return None
    if letter in "VIB":
        rest, params = words[count + 1 :], dict[str, str]()
    else:
        rest, params = split_parameters(words[count + 1 :])
        if not rest and letter in "EG":  # VALUE={...}
            rest, params = words[count + 1 :], {}
    return Element(words[0], words[1 : count + 1], " ".join(rest), params)


def _guess_bjt_nodes(words: list[str]) -> int:
    """Return 4 if there seems to be a substrate node before the model name."""
    if len(words) < 6 or "=" in words[5] or words[5].lower() in ("off", "ic"):
        return 3
    try:
        parse_spice_value(words[5])  # an area
    except ValueError:
        return 4
    return 3


def _symbol_for(element: Element, scope: _Scope) -> SymbolDef:
    letter, count = element.name[0].upper(), len(element.nodes)
    model = scope.models.get((element.value.split() or [""])[0].casefold())
    kind = model.kind if model else ""
    has_p_channel = kind.startswith("P") or (model is not None and "pchan" in model.params)
    simple = {"R": "resistor", "C": "capacitor", "L": "inductor", "V": "voltage", "I": "current", "F": "cccs", "H": "ccvs"}
    if letter in simple:
        return BUILTIN_SYMBOLS[simple[letter]]
    if letter == "D":
        return BUILTIN_SYMBOLS["zener" if model and "bv" in model.params else "diode"]
    if letter == "B":
        return BUILTIN_SYMBOLS["bcurrent" if element.value.lower().startswith("i") else "bvoltage"]
    if letter in "EG":
        if count == 4:
            return BUILTIN_SYMBOLS["vcvs" if letter == "E" else "vccs"]
        base = BUILTIN_SYMBOLS["bvoltage" if letter == "E" else "bcurrent"]
        return replace(base, name=f"{letter.lower()}_expression", prefix=letter, default_value="VALUE={0}")
    if letter == "Q" and count == 3:
        return BUILTIN_SYMBOLS["pnp" if has_p_channel else "npn"]
    if letter == "J":
        return BUILTIN_SYMBOLS["pjf" if has_p_channel else "njf"]
    if letter == "M" and count in (3, 4):
        if count == 3:
            base = BUILTIN_SYMBOLS["pmos" if has_p_channel else "nmos"]
            return replace(base, name=f"{base.name}3", spice_template="")
        tied = element.nodes[2].casefold() == element.nodes[3].casefold()
        return BUILTIN_SYMBOLS[("pmos" if has_p_channel else "nmos") + ("" if tied else "4")]
    if letter == "X":
        definition = scope.subcircuits.get(element.value.casefold())
        names = definition.ports if definition and len(definition.ports) == count else []
        return _box(element.value, names or [str(i + 1) for i in range(count)], "X")
    known = _PIN_NAMES.get(letter, ())
    return _box(f"{letter}{count}", [known[i] if i < len(known) else str(i + 1) for i in range(count)], letter)


@lru_cache(maxsize=512)
def _box_symbol(name: str, pins: tuple[str, ...], prefix: str) -> SymbolDef:
    half = (len(pins) + 1) // 2
    box = make_box_symbol(name or "?", pins[:half], pins[half:])
    if prefix == "X":
        return box
    return replace(box, prefix=prefix, reference_prefix="", default_value="", category="Imported")


def _box(name: str, pins: list[str], prefix: str) -> SymbolDef:
    unique = [pin if pins.count(pin) == 1 else f"{pin}.{index + 1}" for index, pin in enumerate(pins)]
    return _box_symbol(name, tuple(unique), prefix)


def to_project(
    source: SpiceFile, name: str, folder: Path | None = None, extra: Sequence[tuple[Component, list[str]]] = ()
) -> ImportResult:
    """Draw a netlist as a schematic that simulates the same.

    Subcircuit definitions, models and directives become texts on the sheet.

    Args:
        source: The netlist.
        name: Name of the sheet.
        folder: Where the files that the netlist includes are.
        extra: More parts with their nodes, such as instruments, which netlists do not have.
    """
    sheet = Schematic(name)
    result = ImportResult(Project.single(sheet))
    for message in source.warnings:
        result.warn(message)
    if folder is not None:
        result.project.library_paths.append(str(folder))
    scope = _Scope(source.models(), source.subcircuits())
    for item in source.items:
        if isinstance(item, Statement) and item.card in (".include", ".inc", ".lib") and folder is not None:
            words = item.tokens
            library = load_library(folder / words[1].strip("\"'").replace("\\", "/")) if len(words) > 1 else None
            if library is not None:
                scope.models = {**library.models(), **scope.models}
                scope.subcircuits = {**library.subcircuits(), **scope.subcircuits}

    parts = PartList(result, sheet)
    drawn: list[tuple[Component, list[str]]] = []
    directives: list[str] = []
    definitions: list[str] = []
    comments: list[str] = []
    for item in source.items:
        if isinstance(item, Subcircuit):
            definitions.append("\n".join(item.lines()))
        elif isinstance(item, Block):
            directives += item.lines()
        elif item.is_comment:
            comments.append(item.text.strip().removeprefix("*").strip())
        elif item.is_element and (element := split_element(item, scope.models)) is not None:
            symbol = _symbol_for(element, scope)
            part = Component(symbol, element.name, value=element.value, params=element.params)
            drawn.append((parts.add(part), element.nodes))
        else:
            directives += item.lines()
    drawn += [(parts.add(part), nodes) for part, nodes in extra]
    y = arrange(sheet, parts, drawn) + 80
    title = (source.title or "").lstrip("* ").strip()
    note = "\n".join([title, *comments] if title else comments).strip()
    x = 0
    for text, kind in ((note, TextKind.COMMENT), ("\n".join(directives), TextKind.DIRECTIVE),
                       *((definition, TextKind.DIRECTIVE) for definition in definitions)):  # fmt: skip
        if text:
            sheet.add_text(text, Point(x, y), kind)
            x += (max(map(len, text.splitlines())) * 8 + 60) // 10 * 10
    return result


def read_project(path: Path) -> ImportResult:
    """Read a netlist file as a schematic."""
    return to_project(read_spice(path), path.stem, path.parent)


# --------------------------------------------------------------------------- #
# Schematic to netlist
# --------------------------------------------------------------------------- #


def from_project(project: Project) -> tuple[SpiceFile, ExportResult]:
    """Return the netlist of a project; the comments on the sheet follow last.

    Raises:
        NetlistError: if the drawing has no netlist.
    """
    netlist = NetlistGenerator(project).generate()
    result = ExportResult()
    result.diagnostics = [item for item in netlist.diagnostics if item.severity is not Severity.INFO]
    source = parse_spice(netlist.text)
    for text in project.root_sheet.texts.values():
        if text.kind is TextKind.COMMENT:
            source.items += [Statement(f"* {line}".rstrip()) for line in text.text.splitlines()]
    return source, result


def export_project(project: Project, name: str) -> ExportResult:
    """Return a netlist file with the given name, which gets ``.cir`` if it has no suffix."""
    source, result = from_project(project)
    if not name.lower().endswith(tuple(NETLIST_SUFFIXES)):
        name += ".cir"
    result.files[name] = source.text().encode("utf-8")
    return result
