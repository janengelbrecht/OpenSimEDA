"""QSPICE schematics and symbols: ``.qsch`` and ``.qsym``.

Both are trees of items in guillemets. :class:`QspiceItem` is that tree; reading
and writing it loses nothing. :func:`read_project` and :func:`export_project`
translate to and from the data model.

A placed part keeps its item in the attribute ``_qspice``, so that it is written
back unchanged unless it was edited.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

from core.code.blocks import BEHAVIOR, CodeError, interface, is_code, make_component, source_of
from core.models import (
    Component,
    Connectivity,
    Graphic,
    GraphicKind,
    NetLabel,
    Pin,
    PinType,
    Point,
    PortDirection,
    Project,
    Rect,
    Schematic,
    SymbolDef,
    SymbolKind,
    TextItem,
    TextKind,
)
from io_parsers.common import (
    FET_TEMPLATE,
    ExportResult,
    ImportResult,
    ParseError,
    PartList,
    SheetNames,
    add_missing_ports,
    bundle_includes,
    decode_text,
    exact_scale,
    expand_to_subcircuit,
    foreign_card,
    is_simulated,
    load_origin,
    mirrored_last,
    qspice_libraries,
    safe_file_name,
    save_origin,
    scaled,
    split_parameters,
    split_tokens,
    turns_before_mirror,
    used_model_cards,
    wire_pieces,
)
from io_parsers.spice import find_definition, load_library, parse_spice

ORIGIN = "_qspice"
"""The attribute that holds what the file said about an item."""

_SIGNATURE = b"\xff\xd8\xff\xdb"
_UTF8_MARK = "\u00ef\u00bb\u00bf"
_SCALES = (Fraction(1, 10), Fraction(1, 5), Fraction(1, 2), Fraction(1))
_POINT = re.compile(r"\((-?\d+),(-?\d+)\)")
_SPICE_TYPES = frozenset("BCDEFGHIJLMQRSTVWX")
_STYLE = "0 0 0x1000000 -1 -1"
_AREA_STYLE = "0 0 0 0x1000000 0x4000000 -1 {}-1"
_TEXT_STYLE = "0x1000000 -1 -1"


# --------------------------------------------------------------------------- #
# The files
# --------------------------------------------------------------------------- #


@dataclass
class QspiceItem:
    """An item and what is inside it.

    ``head`` is the text after ``\u00ab``, with every byte of the file as one
    character. ``children`` is None for an item on a single line.
    """

    head: str
    children: list[QspiceItem] | None = None

    @classmethod
    def parse(cls, data: bytes) -> QspiceItem:
        """Read a ``.qsch`` or ``.qsym`` file.

        Raises:
            ParseError: if it is not one, or is damaged.
        """
        text = data.removeprefix(_SIGNATURE).decode("latin-1").replace("\r\n", "\n")
        root: QspiceItem | None = None
        open_items: list[QspiceItem] = []
        for number, line in enumerate(text.split("\n"), start=1):
            line = line.strip(" \t\0")
            if not line:
                continue
            if line == "\u00bb":
                if not open_items:
                    raise ParseError("an item is closed that was never opened", number)
                open_items.pop()
                continue
            if not line.startswith("\u00ab") or (root is not None and not open_items):
                raise ParseError("this is not a QSPICE file" if root is None else f"cannot read {line[:60]!r}", number)
            is_single = line.endswith("\u00bb")
            item = cls(line[1:-1]) if is_single else cls(line[1:], [])
            if root is None:
                root = item
            else:
                inside = open_items[-1].children
                assert inside is not None  # only such items are kept open
                inside.append(item)
            if not is_single:
                open_items.append(item)
        if root is None or root.children is None:
            raise ParseError("this is not a QSPICE file")
        if open_items:
            raise ParseError("the file ends too early")
        return root

    def data(self) -> bytes:
        """Return the item as a file."""
        return _SIGNATURE + ("\n".join(self._lines(0)) + "\n").encode("latin-1", "replace")

    def _lines(self, depth: int) -> Iterable[str]:
        indent = "  " * depth
        if self.children is None:
            yield f"{indent}\u00ab{self.head}\u00bb"
            return
        yield f"{indent}\u00ab{self.head}"
        for child in self.children:
            yield from child._lines(depth + 1)
        yield f"{indent}\u00bb"

    @property
    def kind(self) -> str:
        """The first word."""
        return re.split(r"[ :]", self.head, maxsplit=1)[0]

    def all(self, *kinds: str) -> list[QspiceItem]:
        """Return the children of some kinds."""
        return [child for child in self.children or () if child.kind in kinds]

    def setting(self, name: str) -> str | None:
        """Return the value of a child such as ``type: R``."""
        for child in self.children or ():
            if child.head.startswith(f"{name}:"):
                return decode(child.head[len(name) + 1 :].removeprefix(" "))
        return None

    @property
    def _before_text(self) -> str:
        return self.head.partition('"')[0]

    @property
    def points(self) -> list[tuple[int, int]]:
        """The coordinates."""
        return [(int(x), int(y)) for x, y in _POINT.findall(self._before_text)]

    @property
    def words(self) -> list[str]:
        """What is between the coordinates and the text."""
        return _POINT.sub(" ", self._before_text).split()[1:]

    @property
    def content(self) -> str:
        """The quoted text at the end."""
        start, end = self.head.find('"'), self.head.rfind('"')
        return decode(self.head[start + 1 : end]) if 0 <= start < end else ""

    def with_content(self, text: str) -> QspiceItem:
        """Return a copy with another text."""
        return QspiceItem(f'{self._before_text}"{encode(text)}"')

    def moved(self, by: Point) -> QspiceItem:
        """Return a copy at another place."""
        before = self._before_text
        shifted = _POINT.sub(lambda m: f"({int(m[1]) + by.x},{int(m[2]) + by.y})", before)
        return QspiceItem(shifted + self.head[len(before) :])


def decode(raw: str) -> str:
    """Decode a text from a file; line breaks are written as ``\\n``."""
    data = raw.encode("latin-1", "replace")
    if raw.startswith(_UTF8_MARK):
        text = data[3:].decode("utf-8", "replace")
    else:
        try:
            text = data.decode("cp1252")
        except UnicodeDecodeError:
            text = raw
    return text.replace("\\n", "\n")


def encode(text: str) -> str:
    """Encode a text the way :func:`decode` reads it."""
    text = "\\n".join(text.split("\n"))
    try:
        data = text.encode("cp1252")
    except UnicodeEncodeError:
        data = b"\xef\xbb\xbf" + text.encode("utf-8")
    return data.decode("latin-1")


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Frame:
    """How the coordinates of a symbol are translated.

    QSPICE turns in steps of 45 degrees, and a part at an odd step grows by the
    square root of two so that it stays on the grid. That step is applied to the
    symbol itself.
    """

    scale: Fraction = _SCALES[0]
    is_diagonal: bool = False

    def place(self, x: int, y: int) -> Point:
        if self.is_diagonal:
            x, y = x - y, x + y
        return scaled(x, -y, self.scale)


def _outline(kind: str, x1: int, y1: int, x2: int, y2: int) -> list[tuple[int, int]]:
    """Return the corners of a rectangle, or the line of a resistor or coil."""
    if kind == "rect":
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    is_upright = abs(y2 - y1) >= abs(x2 - x1)
    along, across = ((y1, y2), (x1, x2)) if is_upright else ((x1, x2), (y1, y2))
    middle, count = (across[0] + across[1]) / 2, 6 if kind == "zigzag" else 4
    steps: list[tuple[float, float]] = [(0, middle)]
    for index in range(count):
        if kind == "zigzag":
            steps.append(((index + 0.5) / count, across[index % 2]))
        else:
            steps += [((index + 0.2) / count, across[1]), ((index + 0.8) / count, across[1]), ((index + 1) / count, middle)]
    if kind == "zigzag":
        steps.append((1, middle))
    line = [(round(along[0] + part * (along[1] - along[0])), round(side)) for part, side in steps]
    return [(side, at) for at, side in line] if is_upright else line


def _graphic(item: QspiceItem, frame: _Frame) -> Graphic | None:
    """Translate a line, circle and so on."""
    kind, raw = item.kind, item.points
    points = tuple(frame.place(x, y) for x, y in raw)
    count = {"line": 2, "triangle": 3, "ellipse": 2, "arc": 4, "arc3p": 3, "rect": 2, "zigzag": 2, "coil": 2, "text": 1}.get(kind)
    if count is None or len(points) < count:
        return None
    if kind == "line":
        return Graphic(GraphicKind.POLYLINE, points)
    if kind == "triangle":
        return Graphic(GraphicKind.POLYLINE, (*points, points[0]), filled=True)
    if kind == "text":
        return Graphic(GraphicKind.TEXT, points, item.content) if item.content.strip() else None
    if kind in ("zigzag", "coil") or (kind == "rect" and frame.is_diagonal):
        return Graphic(GraphicKind.POLYLINE, tuple(frame.place(x, y) for x, y in _outline(kind, *raw[0], *raw[1])))
    if kind == "arc3p":
        center, reach = points[2], round(((raw[0][0] - raw[2][0]) ** 2 + (raw[0][1] - raw[2][1]) ** 2) ** 0.5 * frame.scale)
        reach = round(reach * 2**0.5) if frame.is_diagonal else reach
        return Graphic(GraphicKind.ARC, (center - Point(reach, reach), center + Point(reach, reach), points[0], points[1]))
    box = Rect.around(points[:2])
    if frame.is_diagonal:
        (x1, y1), (x2, y2) = raw[:2]
        center = frame.place((x1 + x2) // 2, (y1 + y2) // 2)
        reach = round(max(abs(x2 - x1), abs(y2 - y1)) / 2 * 2**0.5 * frame.scale)
        box = Rect(center.x - reach, center.y - reach, center.x + reach, center.y + reach)
    if kind == "arc":
        return Graphic(GraphicKind.ARC, (*box.corners(), points[2], points[3]))
    shape = GraphicKind.ELLIPSE if kind == "ellipse" else GraphicKind.RECTANGLE
    return Graphic(shape, box.corners(), filled=kind == "rect" and min(box.width, box.height) <= 2)


def _name_of(item: QspiceItem) -> str:
    return decode(item.head.partition(" ")[2]).strip()


def symbol_from(item: QspiceItem, name: str = "", frame: _Frame = _Frame()) -> SymbolDef:
    """Translate a ``symbol`` item."""
    kind = (item.setting("type") or "").strip()
    letter = kind[:1].upper() if kind[:1].upper() in _SPICE_TYPES else ""
    graphics, pins = [], []
    own = {id(text) for text in _own_texts(item)}
    for child in item.children or ():
        if id(child) in own:
            continue
        if (graphic := _graphic(child, frame)) is not None:
            graphics.append(graphic)
    for number, pin in enumerate(item.all("pin"), start=1):
        title = pin.content or str(number)
        (x, y), (dx, dy) = pin.points[:2]
        pins.append(Pin(number, title, frame.place(x, y), PinType.PASSIVE))
        if pin.words[1:2] != ["0"]:
            at = frame.place(x + dx, y + dy)
            shift = {"7": 1, "11": -1}.get(pin.words[1], 0) * len(title) * 3
            graphics.append(Graphic(GraphicKind.TEXT, (Point(at.x + shift, at.y),), title))
    if kind:
        role = SymbolKind.DEVICE
    else:
        role = SymbolKind.BLOCK if pins else SymbolKind.GRAPHIC
    return SymbolDef(
        name or _name_of(item) or "symbol",
        letter,
        tuple(pins),
        tuple(graphics),
        kind=role,
        description=item.setting("description") or "",
        category="QSPICE",
        reference_prefix="" if letter and letter != "X" else "U",
    )


def read_symbol(path: Path) -> SymbolDef:
    """Read a ``.qsym`` file."""
    item = QspiceItem.parse(path.read_bytes())
    if item.kind != "symbol":
        raise ParseError("this is not a QSPICE symbol")
    symbol = symbol_from(item)
    texts = _own_texts(item)
    return replace(symbol, name=_name_of(item) or path.stem, default_value=" ".join(t.content for t in texts[1:2]))


def _own_texts(item: QspiceItem) -> list[QspiceItem]:
    """Return the texts that matter: the reference, the value and what follows it.

    The first text is always the reference. The flag of the others is 0, or 2 if
    they are hidden; that of decoration is 1.
    """
    return [text for index, text in enumerate(item.all("text")) if index == 0 or text.words[2:3] != ["1"]]


def _setting(name: str, value: str) -> QspiceItem:
    return QspiceItem(f"{name}: {encode(value)}")


def symbol_item(symbol: SymbolDef, kind: str, texts: Sequence[str], up: Fraction = Fraction(10)) -> QspiceItem:
    """Return a symbol of ours; ``texts`` are the reference, value and so on."""

    def place(point: Point) -> str:
        at = scaled(point.x, -point.y, up)
        return f"({at.x},{at.y})"

    children = [_setting("type", kind)]
    if symbol.description:
        children.append(_setting("description", " ".join(symbol.description.split())))
    children.append(QspiceItem("shorted pins: false"))
    box = symbol.bounds()  # QSPICE takes the first text as the reference, so these precede any others
    for index, text in enumerate(texts):
        at = place(Point(box.right + 5, box.top + 5 + 10 * index))
        children.append(QspiceItem(f'text {at} 1 7 0 {_TEXT_STYLE} "{encode(text)}"'))
    for graphic in symbol.graphics:
        points = [place(point) for point in graphic.points]
        if graphic.kind is GraphicKind.POLYLINE:
            children += [QspiceItem(f"line {a} {b} {_STYLE}") for a, b in zip(points, points[1:])]
        elif graphic.kind is GraphicKind.TEXT:
            if graphic.text.strip():
                children.append(QspiceItem(f'text {points[0]} 0.7 13 1 {_TEXT_STYLE} "{encode(graphic.text)}"'))
        elif graphic.kind is GraphicKind.ARC:
            children.append(QspiceItem(f"arc {' '.join(points)} 0 {_STYLE}"))
        else:
            word, extra = ("ellipse", "") if graphic.kind is GraphicKind.ELLIPSE else ("rect", "0 ")
            children.append(QspiceItem(f"{word} {' '.join(points)} {_AREA_STYLE.format(extra)}"))
    for pin in symbol.ordered_pins:
        children.append(QspiceItem(f'pin {place(pin.position)} (0,0) 1 0 0 0x0 -1 "{encode(pin.name)}"'))
    return QspiceItem(f"symbol {encode(safe_file_name(symbol.name))}", children)


def write_symbol(symbol: SymbolDef, path: Path) -> None:
    """Write a ``.qsym`` file."""
    kind = "" if symbol.kind is SymbolKind.BLOCK else _type_of(symbol, "")
    texts = [f"{symbol.auto_reference_prefix}1", symbol.default_value or symbol.name]
    ExportResult({path.name: symbol_item(symbol, kind, texts).data()}).write(path.parent)


def _type_of(symbol: SymbolDef, value: str) -> str:
    """Return the QSPICE type of one of our symbols."""
    letter = symbol.prefix.upper()
    if letter not in ("Q", "M", "J"):
        return letter
    cards = " ".join(card for name, card in symbol.models.items() if name.casefold() in value.casefold().split())
    is_p = re.search(r"\b(pnp|pmos|pjf|pchan)", f"{cards} {symbol.name} {value}", re.IGNORECASE)
    return letter + ("P" if is_p else "N")


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def _code_settings(params: Mapping[str, str]) -> dict[str, str]:
    """Return the parameters of a block with code, and what we call Rout."""
    return {
        "rout" if key.casefold() == "rout" else key: str(int(text, 16)) if re.fullmatch(r"0[xX][\da-fA-F]+", text) else text
        for key, text in params.items()
    }


def _translated(directive: str) -> str:
    """Return a directive with the comments of ngspice instead of ``//``."""
    return "\n".join(re.sub(r"^\s*//", "*", line) for line in directive.split("\n"))


class _Reader:
    """Reads a schematic, and the schematics of its blocks."""

    def __init__(self, libraries: Sequence[Path]) -> None:
        self.result = ImportResult(Project())
        self._libraries = [place for root in libraries for place in (root, *sorted(root.glob("*/lib")), *sorted(root.glob("*/")))]
        self._sheets: dict[Path, str] = {}
        self._embedded: dict[str, str] = {}

    def sheet(self, path: Path) -> str:
        """Read a schematic, unless it has been, and return the name of its sheet."""
        path = path.resolve()
        if path in self._sheets:
            return self._sheets[path]
        name, number = path.stem, 2
        while name in self.result.project.sheets:
            name, number = f"{path.stem}_{number}", number + 1
        self._sheets[path] = name
        root = QspiceItem.parse(path.read_bytes())
        if root.kind != "schematic":
            raise ParseError("this is not a QSPICE schematic")
        try:
            self._fill(self.result.project.add_sheet(Schematic(name)), root, path.parent)
        except (ValueError, IndexError) as exc:
            raise ParseError(f"{path.name} is damaged: {exc}") from exc
        return name

    def _fill(self, sheet: Schematic, root: QspiceItem, folder: Path) -> None:
        electrical = [number for item in root.all("wire", "net", "component") for point in item.points for number in point]
        electrical += [
            number
            for part in root.all("component")
            for symbol in part.all("symbol")
            for pin in symbol.all("pin")
            for number in pin.points[0]
        ]
        frame = _Frame(exact_scale(electrical, _SCALES))
        for wire in root.all("wire"):
            start, end = (frame.place(x, y) for x, y in wire.points[:2])
            if start != end:
                sheet.add_wire(start, end)
        parts = PartList(self.result, sheet)
        for net in root.all("net"):
            at, name = frame.place(*net.points[0]), net.content.strip()
            if name.casefold() in ("gnd", "0"):
                parts.add_ground(at)
            elif name:
                label = sheet.add_label(name, at, PortDirection.BIDIRECTIONAL if net.words[2:3] == ["1"] else None)
                save_origin(label.attributes, ORIGIN, {"scale": str(frame.scale), "style": net.words[:2]})
        for text in root.all("text"):
            is_directive = text.words[2:3] == ["0"]
            content = _translated(text.content) if is_directive else text.content
            kind = TextKind.DIRECTIVE if is_directive else TextKind.COMMENT
            item = sheet.add_text(content, frame.place(*text.points[0]), kind)
            origin = {"scale": str(frame.scale), "item": text.head, "text": content, "kind": kind.value}
            save_origin(item.attributes, ORIGIN, origin)
        for component in root.all("component"):
            parts.add(self._part(component, frame, folder))
        drawn = [item for item in root.all("line", "rect", "ellipse", "triangle", "arc", "arc3p", "zigzag", "coil")]
        graphics = [graphic for item in drawn if (graphic := _graphic(item, frame)) is not None]
        if graphics:
            symbol = SymbolDef("drawing", graphics=tuple(graphics), kind=SymbolKind.GRAPHIC, reference_prefix="DRAWING")
            drawing = parts.add(Component(symbol, ""))
            save_origin(
                drawing.attributes, ORIGIN, {"scale": str(frame.scale), "drawings": [item.head for item in drawn]}
            )

    def _part(self, item: QspiceItem, frame: _Frame, folder: Path) -> Component:
        source = item.all("symbol")[0]
        turn, state = (int(word) for word in item.words[:2])
        frame = _Frame(frame.scale, turn % 2 == 1)
        texts = [text.content.strip() for text in _own_texts(source)]
        fields = [text for text in texts[1:] if text]
        symbol = symbol_from(source, _name_of(source) or (fields[0] if fields else ""), frame)
        part = Component(
            symbol,
            texts[0] if texts else "",
            _Frame(frame.scale).place(*item.points[0]),
            mirrored_last(-(turn % 8 // 2), turn >= 8),
            enabled=state != 1,
        )
        words = split_tokens(re.sub(r"=\s*<([^<>]*)>", r"=\1", " ".join(fields).partition(";")[0]))  # Gm=<1m> is Gm=1m
        rest, part.params = split_parameters([word for word in words if word.lower() != "params:"])
        if symbol.prefix == "B" or not rest:  # V=..., R=... or only parameters
            rest = words if symbol.prefix == "B" else rest
            part.params = {} if symbol.prefix == "B" else part.params
        part.value = " ".join(rest)
        if symbol.kind is SymbolKind.BLOCK:
            self._make_block(part, rest, folder)
        elif symbol.kind is SymbolKind.DEVICE:
            self._make_device(part, source, rest, folder, state == 2 and len(symbol.pins) == 2)
        origin: dict[str, Any] = {
            "scale": str(frame.scale), "state": state, "is_diagonal": frame.is_diagonal, "symbol": source.data().decode("latin-1"),
            "reference": part.reference, "value": part.value, "params": dict(part.params), "enabled": part.enabled,
        }  # fmt: skip
        save_origin(part.attributes, ORIGIN, origin)
        return part

    def _make_block(self, part: Component, words: Sequence[str], folder: Path) -> None:
        """Connect a symbol without a type to the schematic that it names."""
        stem = words[0] if words else part.symbol.name
        path = folder / f"{stem}.qsch"
        if Path(stem).name != stem or not path.is_file():
            self.result.warn(f"{part.reference}: {stem}.qsch was not found, so the block is not simulated", part)
            part.enabled = False
            return
        part.sheet = self.sheet(path)
        for label in add_missing_ports(part, self.result.project.sheets[part.sheet], self.result):
            save_origin(label.attributes, ORIGIN, {"is_plain": True})

    def _make_device(self, part: Component, source: QspiceItem, rest: Sequence[str], folder: Path, is_shorted: bool) -> None:
        """Find the model, and point out what ngspice does not have."""
        symbol, template = part.symbol, ""
        if is_shorted:
            self.result.warn(f"{part.reference} is shorted in QSPICE; it acts as a wire", part)
            part.symbol = replace(symbol, spice_template="V_$ref $n1 $n2 0")
            return
        models: dict[str, str] = {}
        if not symbol.prefix:
            kind = source.setting("type") or ""
            if kind[:1] == "\xd8":
                self._make_code(part, rest, folder)
                return
            message = f"parts of type {kind} exist only in QSPICE and cannot be simulated yet"
            self.result.warn(message, part)
            template = "A_$ref $nodes $value $params"
        elif symbol.prefix == "M" and len(symbol.pins) == 3:
            template = FET_TEMPLATE
        library = source.setting("library file") or ""
        if symbol.prefix and rest and symbol.prefix in "DQMJX":
            model = rest[0]
            text = self._definition(model, library, folder)
            if text is not None:
                new = self._claim(model, text) if library.startswith("|") else model
                if new != model:
                    text = re.sub(rf"(?im)^(\s*\.(?:subckt|ends|model)\s+){re.escape(model)}(?=\s|\(|$)", rf"\g<1>{new}", text)
                    part.value = " ".join([new, *rest[1:]])
                models[new] = text
            elif library and not library.startswith("|"):
                self.result.warn(f"{part.reference}: {model} was not found in {library}", part)
        part.symbol = replace(symbol, spice_template=template, models=models)

    def _make_code(self, part: Component, rest: Sequence[str], folder: Path) -> None:
        """Take in the C++ or Verilog that belongs to a block, which is in a file of its own.

        It is only read here. The user is asked before any of it runs.
        """
        name = rest[0] if rest else ""
        files = {file.name.casefold(): file for file in folder.iterdir() if file.suffix.casefold() in (".cpp", ".v")} if name else {}
        problems: list[str] = []
        # Their type is in front of them, as in "float delay=1m".
        typed = dict(word.split("=", 1) for word in rest[1:] if re.match(r"[A-Za-z_]\w*=.", word))
        given = _code_settings({**typed, **part.params})
        for language, suffix in (("verilog", ".v"), ("cpp", ".cpp")):
            if (file := files.get(f"{name}{suffix}".casefold())) is None:
                continue
            try:
                text = decode_text(file.read_bytes())
                made = make_component(name, language, text, given)
                pins = {pin.name.casefold() for pin in part.symbol.pins}
                if missing := [port.name for port in interface(language, text).ports if port.name.casefold() not in pins]:
                    raise CodeError(f"the symbol has no pin {missing[0]}")
            except (OSError, CodeError) as exc:
                problems.append(f"{file.name}: {exc}")
                continue
            part.symbol = replace(part.symbol, behavior=BEHAVIOR, spice_template="$nodes", prefix="")
            part.value, part.params = name, made.params
            part.attributes |= made.attributes
            self.result.warn(f"{part.reference} runs the code in {file.name}. You are asked before it does", part)
            return
        problem = "; ".join(problems) or f"neither {name}.cpp nor {name}.v was found"
        self.result.warn(f"{part.reference}: {problem}, so the block is not simulated", part)
        part.enabled = False

    def _claim(self, name: str, text: str) -> str:
        """Return a name that no other embedded definition has."""
        new, number = name, 2
        while self._embedded.setdefault(new.casefold(), text) != text:
            new, number = f"{name}_{number}", number + 1
        return new

    def _definition(self, name: str, library: str, folder: Path) -> str | None:
        if library.startswith("|"):
            try:
                return find_definition(parse_spice(f"* embedded\n{library[1:]}"), name)
            except ParseError:
                return None
        for place in (folder, *self._libraries):
            if library and (found := load_library(place / library.replace("\\", "/"))) is not None:
                if (text := find_definition(found, name)) is not None:
                    return text
        return None


def read_project(path: Path, libraries: Sequence[Path] | None = None) -> ImportResult:
    """Read a schematic with its blocks and models.

    Args:
        path: The ``.qsch`` file.
        libraries: The folders of QSPICE; by default those found here.

    Raises:
        ParseError: if the file is not a valid schematic.
    """
    reader = _Reader(qspice_libraries() if libraries is None else libraries)
    reader.sheet(path)
    reader.result.project.library_paths = [str(path.resolve().parent)]
    return reader.result


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #


@dataclass
class _Sheet:
    """The parts of a file, in the order in which they are written."""

    up: Fraction
    components: list[QspiceItem] = field(default_factory=list)
    nets: list[QspiceItem] = field(default_factory=list)
    others: list[QspiceItem] = field(default_factory=list)

    def at(self, point: Point) -> str:
        place = scaled(point.x, -point.y, self.up)
        return f"({place.x},{place.y})"


class _Writer:
    """Writes a project: a schematic per sheet, with the symbols inside."""

    def __init__(self, project: Project, name: str) -> None:
        self.result = ExportResult()
        self._project = project
        self._names = SheetNames(project, name)

    def write(self) -> ExportResult:
        """Write the top level and all sheets below it."""
        for name, stem in self._names.used():
            self.result.files[f"{stem}.qsch"] = self._sheet(self._project.sheets[name]).data()
        bundle_includes(self._project, self.result)
        return self.result

    def _sheet(self, sheet: Schematic) -> QspiceItem:
        scale = next((Fraction(s) for s in _origin_scales(sheet)), _SCALES[0])
        out = _Sheet(1 / scale)
        ours: list[Component] = []
        for part in sheet.components.values():
            self._add_part(part, out, ours)
        for label in sheet.labels.values():
            self._add_label(label, out)
        connectivity = Connectivity(sheet)
        for start, end, wire_id in wire_pieces(sheet):
            name = connectivity.net_of_wire(wire_id).name
            name = "GND" if name == "0" else name
            out.others.append(QspiceItem(f'wire {out.at(start)} {out.at(end)} "{encode(name)}"'))
        out.others += [QspiceItem(f"junction {out.at(point)}") for point in sorted(sheet.junctions())]
        for item in sheet.texts.values():
            out.others.append(self._text(item, out))
        box = sheet.bounds() or Rect(0, 0, 0, 0)
        for index, card in enumerate(used_model_cards(self._project, ours)):
            at = out.at(Point(box.left, box.bottom + 40 + 20 * index))
            out.others.append(QspiceItem(f'text {at} 1 7 0 {_TEXT_STYLE} "{encode(card)}"'))
        return QspiceItem("schematic", [*out.components, *out.nets, *out.others])

    def _add_label(self, label: NetLabel, out: _Sheet) -> None:
        origin = load_origin(label.attributes, ORIGIN)
        size, placement = origin.get("style", ["1", "7"])
        port = 1 if label.port is not None and not origin.get("is_plain") else 0
        name = "GND" if label.is_ground else label.name
        out.nets.append(QspiceItem(f'net {out.at(label.position)} {size} {placement} {port} "{encode(name)}"'))

    def _text(self, item: TextItem, out: _Sheet) -> QspiceItem:
        origin = load_origin(item.attributes, ORIGIN)
        if origin.get("text") == item.text and origin.get("kind") == item.kind.value:
            original = QspiceItem(str(origin["item"]))
            was = scaled(*original.points[0], Fraction(1))
            now = scaled(item.position.x, -item.position.y, out.up)
            return original.moved(now - was)
        flag = 1 if item.kind is TextKind.COMMENT else 0
        if not flag and (card := foreign_card(item.text)):
            self.result.warn(f"QSPICE does not know {card}; it is written as a comment")
            flag = 1
        return QspiceItem(f'text {out.at(item.position)} 1 7 {flag} {_TEXT_STYLE} "{encode(item.text)}"')

    # -- parts ---------------------------------------------------------------- #

    def _add_part(self, part: Component, out: _Sheet, ours: list[Component]) -> None:
        origin = load_origin(part.attributes, ORIGIN)
        if "drawings" in origin:
            by = scaled(part.position.x, -part.position.y, out.up)
            out.others += [QspiceItem(str(head)).moved(by) for head in origin["drawings"]]
        elif part.symbol.kind is SymbolKind.GROUND:
            out.nets.append(QspiceItem(f'net {out.at(part.position)} 1 13 0 "GND"'))
        elif "symbol" in origin:
            self._add_original(part, origin, out)
        elif is_code(part):
            self.result.warn(f"{part.reference}: a code block of ours cannot be written for QSPICE, so it is left out")
        elif not is_simulated(part.symbol):
            self.result.warn(f"{part.reference}: QSPICE has nothing like it, so it is left out")
        else:
            ours.append(part)
            self._add_ours(part, out)

    def _place(self, part: Component, symbol: QspiceItem, out: _Sheet, extra: int = 0, state: int = 0) -> None:
        turns = -turns_before_mirror(part.orientation) % 4 * 2 + 8 * part.orientation.mirrored + extra
        out.components.append(QspiceItem(f"component {out.at(part.position)} {turns} {state}", [symbol]))

    def _add_original(self, part: Component, origin: Mapping[str, Any], out: _Sheet) -> None:
        """Write a part that came from QSPICE, with any changes made since."""
        symbol = QspiceItem.parse(str(origin["symbol"]).encode("latin-1"))
        before = (origin.get("reference"), origin.get("value"), origin.get("params"))
        if before != (part.reference, part.value, part.params):
            _edit(symbol, part)
        if part.symbol.kind is SymbolKind.BLOCK and part.sheet:
            texts = _own_texts(symbol)
            stem = self._names[part.sheet]
            if texts[1:] and not re.match(rf"\s*{re.escape(stem)}(\s|$)", texts[1].content):
                _replace(symbol, texts[1], texts[1].with_content(re.sub(r"\S+", lambda _: stem, texts[1].content, count=1)))
        library = symbol.setting("library file") or ""
        if library and not library.startswith("|"):
            self._add_library(library)
        if is_code(part):
            language, text = source_of(part)
            name = f"{safe_file_name(part.value.split()[0] if part.value.split() else part.symbol.name)}{'.v' if language == 'verilog' else '.cpp'}"
            if self.result.files.setdefault(name, text.encode()) != text.encode():
                self.result.warn(f"{part.reference}: another block has other code in {name}, so that of this one is left out")
        state = 0 if part.enabled else 1
        if part.enabled == origin.get("enabled"):
            state = int(origin.get("state", state))
        self._place(part, symbol, out, 1 if origin.get("is_diagonal") else 0, state)

    def _add_library(self, name: str) -> None:
        """Take along a model file that is next to the schematic."""
        relative = Path(name.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            return
        for folder in (self._project.folder, *map(Path, self._project.library_paths)):
            if folder is not None and (folder / relative).is_file():
                self.result.files.setdefault(relative.as_posix(), (folder / relative).read_bytes())
                return

    def _add_ours(self, part: Component, out: _Sheet) -> None:
        symbol = part.symbol
        params = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
        texts = [part.reference, " ".join(part.value.split()), params]
        library = ""
        if symbol.kind is SymbolKind.BLOCK:
            kind = ""
            texts[1] = self._names[part.sheet] if part.sheet else safe_file_name(symbol.name)
        elif symbol.spice_template and symbol.spice_template != FET_TEMPLATE:
            name, library = expand_to_subcircuit(part, self.result)
            kind, texts = "X", [part.reference, name]
        else:
            kind = _type_of(symbol, part.value)
        item = symbol_item(symbol, kind, [text for text in texts if text], out.up)
        if library and item.children is not None:
            item.children.insert(1, _setting("library file", f"|{library}"))
        self._place(part, item, out, state=0 if part.enabled else 1)


def _origin_scales(sheet: Schematic) -> Iterable[str]:
    items: list[Component | TextItem | NetLabel] = [*sheet.components.values(), *sheet.texts.values(), *sheet.labels.values()]
    for item in items:
        if (scale := load_origin(item.attributes, ORIGIN).get("scale")) is not None:
            yield str(scale)


def _replace(symbol: QspiceItem, old: QspiceItem, new: QspiceItem) -> None:
    symbol.children = [new if child is old else child for child in symbol.children or ()]


def _edit(symbol: QspiceItem, part: Component) -> None:
    """Put a changed reference, value and parameters into the texts of a symbol."""
    params = " ".join(f"{key}={text}" if text else key for key, text in part.params.items())
    if is_code(part):  # what comes from the source has a type; our own settings mean nothing to QSPICE
        own = interface(*source_of(part)).parameters
        given = [f"double {key}={text}" for key, text in part.params.items() if key in own]
        params = " ".join([*given, *(f"Rout={text}" for key, text in part.params.items() if key == "rout" and key not in own)])
    wanted = [text for text in (part.reference, " ".join(part.value.split()), params) if text]
    texts = _own_texts(symbol)
    children = list(symbol.children or ())
    for old, new in zip(texts, wanted):
        children = [child.with_content(new) if child is old else child for child in children]
    for old in texts[len(wanted) :]:
        children = [child for child in children if child is not old]
    if missing := wanted[len(texts) :]:
        pins = next((index for index, child in enumerate(children) if child.kind == "pin"), len(children))
        added = [QspiceItem(f'text (100,{-150 - 100 * i}) 1 7 0 {_TEXT_STYLE} "{encode(t)}"') for i, t in enumerate(missing)]
        children[pins:pins] = added
    symbol.children = children


def export_project(project: Project, name: str) -> ExportResult:
    """Return the files of a project; ``name`` is that of the main ``.qsch``."""
    return _Writer(project, name).write()
