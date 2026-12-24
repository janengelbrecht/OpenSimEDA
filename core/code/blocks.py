"""Code blocks: what their source says about them, and how they enter a netlist.

A block is a part whose behaviour the user has written. The source also defines
the pins and parameters, so there is nothing to keep in step by hand:

Python
    ``OUTPUTS = ["y", "q: bool"]``, ``PARAMETERS = {"gain": 2.0}`` and
    ``def step(time, u, clk: bool): return y, q``.
C and C++
    ``PARAM(gain, 2.0)`` and ``void step(double time, double u, bool clk,
    double *y, bool *q)``. The form that QSPICE uses is understood too.
Verilog
    The ports and parameters of the outermost module.
Verilog-A
    The same; the module becomes a device of ngspice itself.

In a netlist, a comment holds the source, and ordinary elements connect the
block, so a deck is complete in itself. All names begin with ``_cb_``.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from core.code.security import BLOCK_MARK, digest
from core.code.verilog import Design, VerilogError
from core.errors import NgspiceError
from core.models import Component, Pin, PinType, SymbolDef, parse_spice_value
from core.spice_text import closing

LANGUAGES = {"python": "Python", "c": "C", "cpp": "C++", "verilog": "Verilog", "veriloga": "Verilog-A"}
"""Names of the languages by their key."""

BEHAVIOR = "code"
"""The ``behavior`` of the symbol of a code block."""

SOURCE, LANGUAGE = "_code", "_language"
"""Attributes of a component that hold its source."""

SETTINGS = {"vdd": "5", "edge": "1n", "sample": "0", "rout": "10"}
"""What every block can be told: voltage of a logic 1, time that an edge takes,
time between calculations (0: at every time point), and output resistance."""

NODE_RE = re.compile(r"(?:(.+)\.)?_cb_([0-9a-f]{12})_(.+)_([iok])(\d+)")
"""Matches a node of a block: path of the subcircuit, key, part, kind, number."""


class CodeError(NgspiceError):
    """A mistake in the user's code.

    Attributes:
        line: Where it is, or 0 if it is not in one place.
    """

    def __init__(self, message: str, line: int = 0) -> None:
        super().__init__(message)
        self.line = line


@dataclass(frozen=True)
class CodePort:
    """A pin of a block. Those of Verilog-A have no direction."""

    name: str
    is_input: bool = True
    is_digital: bool = False
    is_two_way: bool = False


@dataclass(frozen=True)
class Interface:
    """What a source says about the block."""

    name: str
    ports: tuple[CodePort, ...]
    parameters: Mapping[str, str] = field(default_factory=dict)

    @property
    def inputs(self) -> tuple[CodePort, ...]:
        """The ports that the code reads."""
        return tuple(port for port in self.ports if port.is_input)

    @property
    def outputs(self) -> tuple[CodePort, ...]:
        """The ports that the code drives."""
        return tuple(port for port in self.ports if not port.is_input)


def interface(language: str, source: str) -> Interface:
    """Find the pins and parameters of a block, without running it.

    Raises:
        CodeError: if the source has a mistake that shows already here.
    """
    readers = {"python": _python, "c": _c, "cpp": _c, "verilog": _verilog, "veriloga": _verilog_a}
    if language not in readers:
        raise CodeError(f"the language {language!r} is not known")
    found = readers[language](source)
    names = [port.name.casefold() for port in found.ports]
    if not names:
        raise CodeError("the block has no pins")
    if repeated := [port.name for port in found.ports if names.count(port.name.casefold()) > 1]:
        raise CodeError(f"two pins are called {repeated[0]}")
    if taken := [name for name in found.parameters if name.casefold() in SETTINGS and language != "veriloga"]:
        raise CodeError(f"a parameter cannot be called {taken[0]}, as every block has a setting of that name")
    return found


# --------------------------------------------------------------------------- #
# Languages
# --------------------------------------------------------------------------- #


def _python(source: str) -> Interface:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CodeError(exc.msg or "this is not Python", exc.lineno or 0) from exc
    except ValueError as exc:
        raise CodeError(str(exc)) from exc
    outputs: list[CodePort] = []
    parameters: dict[str, str] = {}
    step: ast.FunctionDef | None = None
    for item in tree.body:
        if isinstance(item, ast.FunctionDef) and item.name == "step":
            step = item
        elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
            name = item.targets[0].id
            if name not in ("OUTPUTS", "PARAMETERS"):
                continue
            try:
                value = ast.literal_eval(item.value)
                if name == "OUTPUTS":
                    outputs = [_python_output(text) for text in ([value] if isinstance(value, str) else value)]
                else:
                    parameters = {str(key): repr(float(number)) for key, number in value.items()}
            except (ValueError, TypeError, AttributeError) as exc:
                example = '["y", "q: bool"]' if name == "OUTPUTS" else '{"gain": 2.0}'
                raise CodeError(f"{name} must be written out, as in {name} = {example}", item.lineno) from exc
    if step is None:
        raise CodeError("there is no function called step, as in: def step(time, u):")
    arguments = [*step.args.posonlyargs, *step.args.args]
    if not arguments or step.args.vararg or step.args.kwonlyargs or step.args.kwarg:
        raise CodeError("step takes the time and then the inputs, as in: def step(time, u):", step.lineno)
    if not outputs:
        raise CodeError('the outputs are missing, as in OUTPUTS = ["y"]')
    inputs = [
        CodePort(item.arg, True, isinstance(item.annotation, ast.Name) and item.annotation.id in ("bool", "int"))
        for item in arguments[1:]
    ]
    return Interface("Python", (*inputs, *outputs), parameters)


def _python_output(text: str) -> CodePort:
    name, _, kind = (part.strip() for part in text.partition(":"))
    if not name.isidentifier() or kind not in ("", "float", "bool", "int"):
        raise ValueError(text)
    return CodePort(name, False, kind in ("bool", "int"))


def without_comments(source: str) -> str:
    """Blank out comments and texts of C, keeping all line breaks."""

    def blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group())

    return re.sub(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*.*?\*/', blank, source, flags=re.DOTALL)


_C_STEP = re.compile(r"\bvoid\s+step\s*\(([^)]*)\)\s*\{")
_C_ARGUMENT = re.compile(r"(?:const\s+)?(double|float|bool|_Bool|int)\s*([*&]?)\s*([A-Za-z_]\w*)")
_C_PARAMETER = re.compile(r"^[ \t]*PARAM\s*\(\s*([A-Za-z_]\w*)\s*,\s*([^)\n]+?)\s*\)", re.MULTILINE)
QSPICE_ENTRY = re.compile(r"\bvoid\s+([A-Za-z_]\w*)\s*\(\s*(?:struct\s+\w+|void)\s*\*\s*\*\s*\w+\s*,\s*double\s+\w+\s*,\s*union\s+uData\s*\*")
_QSPICE_PORT = re.compile(r"^[ \t]*(?:const\s+)?((?:unsigned\s+|long\s+)*\w+)\s*(&?)\s*(\w+)\s*=\s*data\s*\[\s*(\d+)\s*\]\s*\.\s*(\w+)", re.MULTILINE)

_QSPICE_TEXT = re.compile(r"\bchar\s*\*\s*(\w+)\s*=\s*data\s*\[")


def is_qspice(source: str) -> bool:
    """Tell whether C++ code is written for QSPICE."""
    return QSPICE_ENTRY.search(without_comments(source)) is not None


def _c(source: str) -> Interface:
    plain = without_comments(source)
    if (entry := QSPICE_ENTRY.search(plain)) is not None:
        slots = qspice_slots(source)
        if (word := _QSPICE_TEXT.search(plain, entry.end())) is not None:
            raise CodeError(f"{word[1]} is a parameter with a text, which cannot be used here", _line(plain, word.start()))
        if not slots or [slot.index for slot in slots] != list(range(len(slots))):
            raise CodeError("data[0], data[1]... must each be given a name once", _line(plain, entry.start()))
        ports = [CodePort(slot.name, slot.is_input, slot.member == "b") for slot in slots if not slot.is_parameter]
        return Interface(entry[1], tuple(ports), {slot.name: "0" for slot in slots if slot.is_parameter})
    match = _C_STEP.search(plain)
    if match is None:
        raise CodeError("there is no function: void step(double time, double u, double *y)")
    line = _line(plain, match.start())
    ports = []
    for index, text in enumerate(match[1].split(",")):
        argument = _C_ARGUMENT.fullmatch(text.strip())
        if argument is None:
            raise CodeError(f"{' '.join(text.split())!r} must be of the form 'double u' or 'double *y'; bool is for logic", line)
        if index == 0:
            if argument[1] != "double" or argument[2]:
                raise CodeError("the first argument of step is the time, a double", line)
            continue
        ports.append(CodePort(argument[3], not argument[2], argument[1] in ("bool", "_Bool", "int")))
    return Interface("C", tuple(ports), dict(_C_PARAMETER.findall(plain)))


def c_types(source: str) -> list[str]:
    """Return the types of the arguments of ``step`` after the time."""
    match = _C_STEP.search(without_comments(source))
    found = [_C_ARGUMENT.fullmatch(text.strip()) for text in match[1].split(",")[1:]] if match else []
    return [item[1] for item in found if item is not None]


@dataclass(frozen=True)
class QspiceSlot:
    """What an element of ``data`` is for, in code for QSPICE."""

    index: int
    name: str
    member: str
    is_input: bool
    is_parameter: bool


def qspice_slots(source: str) -> list[QspiceSlot]:
    """Return the inputs, parameters and outputs of code for QSPICE. Outputs are references."""
    plain = without_comments(source)
    entry = QSPICE_ENTRY.search(plain)
    found: dict[int, QspiceSlot] = {}
    if entry is None:
        return []
    start = plain.find("{", entry.end())
    end = closing(plain, start) if start >= 0 else -1  # other functions, such as Trunc, give the names again
    for match in _QSPICE_PORT.finditer(plain, entry.end(), end if end >= 0 else len(plain)):
        remark = source[match.end() :].partition("\n")[0]  # QSPICE writes what it is after the statement
        found[int(match[4])] = QspiceSlot(int(match[4]), match[3], match[5], not match[2], not match[2] and "parameter" in remark)
    return [found[index] for index in sorted(found)]


def _line(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _verilog(source: str) -> Interface:
    try:
        design = Design(source)
    except VerilogError as exc:
        raise CodeError(str(exc), exc.line) from exc
    ports = []
    for port in design.ports:
        if port.is_real or port.width == 1:
            ports.append(CodePort(port.name, port.is_input, not port.is_real))
        else:
            ports += [CodePort(f"{port.name}{bit}", port.is_input, True) for bit in reversed(range(port.width))]
    return Interface(design.top, tuple(ports), {name: repr(value) for name, value in design.parameters.items()})


_VA_MODULE = re.compile(r"\bmodule\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*;")
_VA_PARAMETER = re.compile(r"\bparameter\s+(?:real|integer)\s+([A-Za-z_]\w*)\s*=\s*([^;]+?)\s*(?:\b(?:from|exclude)\b[^;]*)?;")


def _verilog_a(source: str) -> Interface:
    plain = without_comments(source)
    modules = _VA_MODULE.findall(plain)
    if not modules:
        raise CodeError("there is no module, as in: module resistor(p, n);")
    if len(modules) > 1:
        raise CodeError("only one module can be used in a block")
    name, ports = modules[0]
    names = [word.split()[-1] for word in ports.split(",") if word.strip()]
    if not all(re.fullmatch(r"[A-Za-z_]\w*", word) for word in names):
        raise CodeError("the ports must be simple names")
    return Interface(name, tuple(CodePort(word, is_two_way=True) for word in names), dict(_VA_PARAMETER.findall(plain)))


def renamed_module(source: str, name: str) -> str:
    """Give the module of a Verilog-A source another name.

    ngspice cannot forget a module, so each version needs a name of its own.
    """
    match = _VA_MODULE.search(without_comments(source))
    if match is None:
        raise CodeError("there is no module")
    return source[: match.start(1)] + name + source[match.end(1) :]


# --------------------------------------------------------------------------- #
# Parts
# --------------------------------------------------------------------------- #


def is_code(component: Component) -> bool:
    """Tell whether a part is a code block."""
    return component.symbol.behavior == BEHAVIOR


def source_of(component: Component) -> tuple[str, str]:
    """Return the language and the source of a block."""
    return component.attributes.get(LANGUAGE, "python"), component.attributes.get(SOURCE, "")


def make_symbol(name: str, found: Interface) -> SymbolDef:
    """Draw a box with the pins of a block. Pins are numbered as in the source."""
    from core.symbols import make_box_symbol

    two_way = [port.name for port in found.ports if port.is_two_way]
    left = [port.name for port in found.inputs if not port.is_two_way] + two_way[: (len(two_way) + 1) // 2]
    right = [port.name for port in found.outputs] + two_way[(len(two_way) + 1) // 2 :]
    symbol = make_box_symbol(name, left, right, pin_order=[port.name for port in found.ports], category="Code")
    kinds = {port.name: PinType.PASSIVE if port.is_two_way else PinType.INPUT if port.is_input else PinType.OUTPUT for port in found.ports}
    pins = tuple(Pin(pin.number, pin.name, pin.position, kinds[pin.name]) for pin in symbol.pins)
    return replace(symbol, prefix="", spice_template="$nodes", behavior=BEHAVIOR, pins=pins, default_value="",
                   description="A block of your own code")  # fmt: skip


def make_component(name: str, language: str, source: str, params: Mapping[str, str] | None = None) -> Component:
    """Return a block, ready to be placed. Settings that no longer exist are dropped.

    Raises:
        CodeError: if the source has a mistake.
    """
    found = interface(language, source)
    part = Component(make_symbol(name, found), "", value=LANGUAGES[language])
    known = settings(language, found)
    given = {key: text for key, text in (params or {}).items() if key in known}
    part.params = known | given
    part.attributes = {LANGUAGE: language, SOURCE: source}
    return part


def settings(language: str, found: Interface) -> dict[str, str]:
    """Return what can be set for a block, with the values it starts with."""
    if language == "veriloga":
        return dict(found.parameters)
    needed = dict(SETTINGS)
    if not any(port.is_digital for port in found.ports):
        del needed["vdd"]
    if language == "verilog":
        del needed["sample"]  # it has a clock of its own
    return {**found.parameters, **needed}


# --------------------------------------------------------------------------- #
# Netlist
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BlockSpec:
    """A block as the engine sees it."""

    reference: str
    language: str
    source: str
    vdd: float = 5.0
    edge: float = 1e-9
    sample: float = 0.0
    parameters: tuple[str, ...] = ()  # names of those that come through nodes

    @property
    def text(self) -> str:
        """The block as JSON, in ASCII and on one line."""
        data = {"ref": self.reference, "language": self.language, "vdd": self.vdd, "edge": self.edge, "sample": self.sample,
                "parameters": self.parameters, "source": self.source}  # fmt: skip
        return json.dumps(data)

    @property
    def key(self) -> str:
        """Identifies the block in the names of its nodes."""
        return hashlib.sha256(self.text.encode()).hexdigest()[:12]

    @property
    def module(self) -> str:
        """The name that ngspice knows a Verilog-A module by."""
        return f"va_{digest(self.language, self.source)[:12]}"

    @classmethod
    def parse(cls, text: str) -> BlockSpec:
        """Read what :attr:`text` gives.

        Raises:
            CodeError: if it is damaged.
        """
        try:
            data: dict[str, Any] = json.loads(text)
            return cls(str(data["ref"]), str(data["language"]), str(data["source"]), float(data["vdd"]), float(data["edge"]),
                       float(data["sample"]), tuple(map(str, data["parameters"])))  # fmt: skip
        except (ValueError, KeyError, TypeError) as exc:
            raise CodeError("the netlist has a code block that is damaged") from exc


def specs(lines: Iterable[str]) -> dict[str, BlockSpec]:
    """Return the blocks in a deck by their keys."""
    found = (BlockSpec.parse(line[len(BLOCK_MARK) :]) for line in lines if line.startswith(BLOCK_MARK))
    return {spec.key: spec for spec in found}


def _number(params: Mapping[str, str], name: str) -> float:
    text = params.get(name, SETTINGS[name])
    try:
        value = parse_spice_value(text)
    except ValueError as exc:
        raise CodeError(f"the setting {name} must be a number, not {text!r}") from exc
    if value < 0 or value == 0 and name in ("vdd", "edge"):
        raise CodeError(f"the setting {name} must be positive")
    return value


def _own_nodes(component: Component, nodes: Sequence[str], found: Interface) -> tuple[list[str], str]:
    """Return the net of each port, and the one that voltages refer to.

    A drawing from QSPICE may have pins that the code knows nothing of.
    """
    nets = {pin.name.casefold(): node for pin, node in zip(component.symbol.ordered_pins, nodes)}
    try:
        return [nets[port.name.casefold()] for port in found.ports], nets.get("com", "0")
    except KeyError as exc:
        raise CodeError(f"the symbol has no pin for {exc.args[0]}; open the code and press OK") from exc


def netlist_lines(component: Component, name: str, nodes: Sequence[str]) -> list[str]:
    """Return the lines that a block adds to a netlist.

    Args:
        name: The name of the part in the netlist.
        nodes: The nets at its pins, in the order of their numbers.

    Raises:
        CodeError: if the source or a setting has a mistake.
    """
    language, source = source_of(component)
    found = interface(language, source)
    nodes, common = _own_nodes(component, nodes, found)
    if any(port.name.casefold() == "com" for port in found.ports):
        common = "0"
    given = {key: text.strip() for key, text in component.params.items() if key in found.parameters and text.strip()}
    if language == "veriloga":
        spec = BlockSpec(name, language, source)
        model = f"_va_{spec.key}_{name}"
        changed = [f"{key}={text}" for key, text in given.items() if text != found.parameters[key]]
        return [BLOCK_MARK + spec.text, f"N_{name} {' '.join(nodes)} {model}", " ".join([f".model {model} {spec.module}", *changed])]
    through: dict[str, str] = {}
    for key, text in given.items():
        try:
            parse_spice_value(text)
        except ValueError:
            # An expression for ngspice has braces; anything else must be the text in the source.
            if text == found.parameters[key]:
                continue
            if not re.fullmatch(r"\{[^{}]+\}", text):
                raise CodeError(f"{key} must be a number or an {{expression}}, not {text!r}") from None
        through[key] = text
    params = component.params
    spec = BlockSpec(
        name, language, source, _number(params, "vdd"), _number(params, "edge"), _number(params, "sample"), tuple(through)
    )
    stem = f"_cb_{spec.key}_{name}"
    lines = [BLOCK_MARK + spec.text]
    inputs = [node for node, port in zip(nodes, found.ports) if port.is_input]
    outputs = [node for node, port in zip(nodes, found.ports) if not port.is_input]
    for index, node in enumerate(inputs):
        # The copy has a name that can be found, also when the block is on another sheet.
        lines += [f"E{stem}_i{index} {stem}_i{index} 0 {node} {common} 1", f"R{stem}_i{index} {node} {common} 1g"]
    for index, text in enumerate(through.values()):
        lines.append(f"V{stem}_k{index} {stem}_k{index} 0 {text}")
    resistance = max(_number(params, "rout"), 1e-3)
    for index, node in enumerate(outputs):
        lines += [f"V{stem}_o{index} {stem}_o{index} {common} dc 0 external", f"R{stem}_o{index} {stem}_o{index} {node} {resistance:.12g}"]
    return lines
