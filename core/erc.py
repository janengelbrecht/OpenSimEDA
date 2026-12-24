"""Electrical rules check: finds circuits that cannot work before they are simulated.

ngspice stops at some of these mistakes with a message about a matrix. Others it
accepts, and then gives a voltage that means nothing. The check works on the
lines each part puts in the netlist, so it sees what the simulator will see.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from core.dialect import is_formula
from core.models import (
    GROUND_NET,
    Component,
    Diagnostic,
    Fix,
    FixKind,
    Netlist,
    PinType,
    Project,
    Schematic,
    Severity,
    parse_spice_value,
)
from core.spice_text import split_tokens

_SUPPLY_NAMES = frozenset({"VCC", "VDD", "V+", "VSS", "V-", "VEE", "VS+", "VS-", "AVDD", "DVDD"})
_UNITS = {"R": "resistance", "C": "capacitance", "L": "inductance"}
_INFIX_RE = re.compile(r"\d+(?:meg|[tgkmrunpf])\d+[a-z]*", re.IGNORECASE)
_VOLTAGE_RE = re.compile(r"\bv\s*=", re.IGNORECASE)
_PROBED_RE = re.compile(r"\bv\s*\(", re.IGNORECASE)
_SERIES_RE = re.compile(r"\brser\s*=\s*(?!0+(?:\.0*)?(?:\s|$))", re.IGNORECASE)
_MOST = 20
"""How many findings of one kind to report for a sheet."""


@dataclass(slots=True)
class _Element:
    """What an element does for direct current."""

    name: str
    owner: str | None  # the component it comes from
    nodes: list[str]
    paths: list[tuple[str, str]] = field(default_factory=list)  # current can pass
    fixed: tuple[str, str] | None = None  # the voltage between them is dictated
    is_coil: bool = False
    is_source: bool = False  # an independent current source
    is_anchored: bool = False  # a subcircuit or the like: assumed to hold its nodes


def _node(name: str) -> str:
    lowered = name.casefold()
    return GROUND_NET if lowered == "gnd" else lowered


def _chain(nodes: Sequence[str]) -> list[tuple[str, str]]:
    return list(zip(nodes, nodes[1:]))


def _parse(line: str, owner: str | None) -> _Element | None:
    """Find out what an element line means for direct current."""
    tokens = split_tokens(line)
    if len(tokens) < 3 or not tokens[0][0].isalpha():
        return None
    kind = tokens[0][0].lower()
    if kind == "k":
        return None
    count = next((index for index, token in enumerate(tokens) if "=" in token), len(tokens))
    nodes = [_node(token) for token in tokens[1:3]]
    element = _Element(tokens[0], owner, nodes)
    pair = (nodes[0], nodes[1])
    if kind in "rd":
        element.paths = [pair]
    elif kind in "vehl":
        element.paths = [pair]
        element.is_coil = kind == "l"
        if not _SERIES_RE.search(line):
            element.fixed = pair
    elif kind == "b":
        if _VOLTAGE_RE.search(line):
            element.paths, element.fixed = [pair], pair
        elif _PROBED_RE.search(line):
            element.paths = [pair]  # may depend on its own voltage, like a resistor
    elif kind == "g":
        if len(tokens) < 6 or set(pair) & {_node(token) for token in tokens[3:5]}:
            element.paths = [pair]
    elif kind == "i":
        element.is_source = True
    elif kind == "s" or kind == "w":
        element.paths = [pair]
    elif kind in "mjzq":
        element.nodes = [_node(token) for token in tokens[1 : max(4, count - 1)]]
        ends = element.nodes
        if len(ends) < 3:
            return element  # ngspice tells what is missing
        if kind == "m" and len(ends) > 4 and tokens[-1].lower() == "thermal":  # with the temperatures of chip and case
            element.nodes = ends[:5]
            element.paths = [(ends[0], ends[2]), (ends[3], ends[4])]
        elif kind == "m":  # the gate of a MOSFET carries no current
            element.paths = _chain([ends[0], *ends[2:]])
        elif kind == "z":
            element.paths = [(ends[0], ends[2])]
        else:
            element.paths = _chain(ends)
    elif kind not in "cf":
        element.nodes = [_node(token.strip("[]")) for token in tokens[1 : max(2, count - 1)] if token.strip("[]")]
        element.is_anchored = True
    return element


class _Groups:
    """Sets of nets that are joined."""

    def __init__(self) -> None:
        self._parents: dict[str, str] = {}

    def find(self, name: str) -> str:
        root = name
        while (parent := self._parents.setdefault(root, root)) != root:
            root = parent
        while self._parents[name] != root:
            self._parents[name], name = root, self._parents[name]
        return root

    def join(self, a: str, b: str) -> bool:
        """Join two sets; returns False if they were one already."""
        a, b = self.find(a), self.find(b)
        self._parents[a] = b
        return a != b


class _SheetCheck:
    def __init__(self, sheet: Schematic, elements: Iterable[tuple[str | None, str]], is_root: bool) -> None:
        self._sheet = sheet
        self._is_root = is_root
        self._elements = [item for owner, line in elements if (item := _parse(line, owner)) is not None]
        self._connectivity = sheet.connectivity()
        self._names = {net.name.casefold(): net.name for net in self._connectivity.nets}
        self.found: list[Diagnostic] = []

    def run(self, names: frozenset[str] | None) -> list[Diagnostic]:
        self._check_values(names)
        self._check_loops()
        if any(GROUND_NET in item.nodes for item in self._elements) or not self._is_root:
            self._check_paths()
        self._check_outputs()
        self._check_supplies()
        return self.found

    def _report(
        self, severity: Severity, message: str, topic: str, component_id: str | None = None,
        nets: Iterable[str] = (), fixes: tuple[Fix, ...] = (),
    ) -> None:  # fmt: skip
        component = self._sheet.components.get(component_id or "")
        self.found.append(
            Diagnostic(
                severity, message, component.id if component else None, component.position if component else None,
                topic, fixes, self._sheet.name, tuple(self._names.get(net, net) for net in nets),
            )
        )  # fmt: skip

    def _title(self, element: _Element) -> str:
        """Return the reference of the part an element belongs to."""
        component = self._sheet.components.get(element.owner or "")
        return component.reference if component is not None else element.name

    # -- values ------------------------------------------------------------- #

    def _check_values(self, names: frozenset[str] | None) -> None:
        """Look at the numbers; ``names`` are the models and parameters, None if they are not all known."""
        for component in self._sheet.components.values():
            quantity = _UNITS.get(component.symbol.prefix.upper())
            words = component.value.split()
            if quantity is None or component.symbol.spice_template or not component.enabled or not words:
                continue
            text = words[0]
            if len(words) > 1 or any(mark in text for mark in "{}=()'\"") or _INFIX_RE.fullmatch(text) or is_formula(text):
                continue  # options, or what the translation makes a number of
            try:
                value = parse_spice_value(text)
            except ValueError:
                if names is not None and text.casefold() not in names:
                    message = f"{component.reference}: {text!r} is neither a number nor a parameter"
                    self._report(Severity.ERROR, message, "value", component.id)
                continue
            if value < 0:
                message = f"{component.reference}: the {quantity} is negative"
                self._report(Severity.WARNING, message, "value", component.id)
            elif value == 0 and quantity == "resistance":
                message = f"{component.reference}: ngspice cannot use 0 ohms, and takes 1 picoohm"
                fix = Fix(FixKind.VALUE, "Use 1 milliohm", self._sheet.name, component.id, text="1m")
                self._report(Severity.WARNING, message, "value", component.id, fixes=(fix,))

    # -- loops of voltage sources --------------------------------------------- #

    def _check_loops(self) -> None:
        groups = _Groups()
        edges: dict[str, list[tuple[str, _Element]]] = defaultdict(list)
        reported = 0
        for element in sorted((item for item in self._elements if item.fixed), key=lambda item: item.is_coil):
            assert element.fixed is not None
            a, b = element.fixed
            if groups.join(a, b):
                edges[a].append((b, element))
                edges[b].append((a, element))
                continue
            loop = [*_path(edges, a, b), element]
            reported += 1
            if reported <= _MOST:
                self._report_loop(loop, a == b)

    def _report_loop(self, loop: list[_Element], is_shorted: bool) -> None:
        has_coil = any(item.is_coil for item in loop)
        names = _listing(dict.fromkeys(self._title(item) for item in loop))
        if is_shorted:
            text = f"both ends of {names} are on the same net"
        elif len(loop) == 2:
            text = f"{names} are connected in parallel with no resistance between them"
        else:
            text = f"{names} form a loop with no resistance in it"
        if is_shorted and has_coil:
            return  # a shorted coil does no harm
        culprit = next((item for item in reversed(loop) if self._can_have_resistance(item)), None)
        fixes: tuple[Fix, ...] = ()
        if culprit is not None and culprit.owner is not None and not is_shorted:
            title = f"Give {self._title(culprit)} 1 milliohm in series"
            fixes = (Fix(FixKind.PARAMETER, title, self._sheet.name, culprit.owner, text="Rser=1m"),)
        severity = Severity.WARNING if has_coil else Severity.ERROR
        shown = culprit or loop[0]
        self._report(severity, text, "loop", shown.owner, {node for item in loop for node in item.fixed or ()}, fixes)

    def _can_have_resistance(self, element: _Element) -> bool:
        component = self._sheet.components.get(element.owner or "")
        return component is not None and component.symbol.prefix.upper() in ("V", "L") and not component.symbol.spice_template

    # -- paths to ground -------------------------------------------------------- #

    def _check_paths(self) -> None:
        groups = _Groups()
        touching: dict[str, list[_Element]] = defaultdict(list)
        for element in self._elements:
            for node in element.nodes:
                groups.find(node)
                touching[node].append(element)
                if element.is_anchored or node.startswith("$g_"):
                    groups.join(node, GROUND_NET)
            for a, b in element.paths:
                groups.join(a, b)
        if not self._is_root:
            for port in self._sheet.ports():
                groups.join(_node(self._connectivity.net_of_label(port.id).name), GROUND_NET)
        islands: dict[str, list[str]] = defaultdict(list)
        for node in touching:
            if groups.find(node) != groups.find(GROUND_NET):
                islands[groups.find(node)].append(node)
        for nodes in list(islands.values())[:_MOST]:
            drawn = [node for node in nodes if node in self._names]
            if not drawn or all(len(self._connectivity.net_named(self._names[node]).pins) < 2 for node in drawn):  # type: ignore[union-attr]
                continue  # an open pin, which is reported as such
            self._report_island(drawn, [item for node in nodes for item in touching[node]])

    def _report_island(self, nodes: list[str], elements: list[_Element]) -> None:
        name = self._names[nodes[0]]
        net = self._connectivity.net_named(name)
        assert net is not None
        pin = net.pins[0]
        what = f"net {name}" if len(nodes) == 1 else f"the part of the circuit with net {name}"
        fix = Fix(FixKind.SHUNT, f"Connect {name} to ground through 1 gigaohm", self._sheet.name, *pin, "1g")
        sources = list(dict.fromkeys(self._title(item) for item in elements if item.is_source))
        if len(nodes) == 1 and all(item.is_source for item in elements):
            text = f"{what} is connected only to current sources ({_listing(sources)}), so its voltage is not defined"
            self._report(Severity.ERROR, text, "current", pin.component_id, nodes, (fix,))
            return
        text = f"{what} has no path for direct current to ground, so its voltage is arbitrary"
        if sources:
            text += f"; the current of {_listing(sources)} has nowhere to go"
        self._report(Severity.WARNING, text, "floating", pin.component_id, nodes, (fix,))

    # -- integrated circuits -------------------------------------------------------- #

    def _check_outputs(self) -> None:
        for net in self._connectivity.nets:
            outputs = []
            for component_id, number in net.pins:
                component = self._sheet.components[component_id]
                if component.enabled and _is_output(component, number):
                    outputs.append(component)
            if len({item.id for item in outputs}) > 1:
                names = _listing(dict.fromkeys(item.reference for item in outputs))
                self._report(Severity.WARNING, f"the outputs of {names} are connected to each other", "outputs", outputs[1].id,
                             [net.name.casefold()])  # fmt: skip

    def _check_supplies(self) -> None:
        for net in self._connectivity.nets:
            if len(net.pins) < 2 or net.is_ground or net.name[:3].casefold() == "$g_":
                continue
            if any(self._sheet.labels[key].port is not None for key in net.label_ids):
                continue
            parts = [(self._sheet.components[key], number) for key, number in net.pins]
            supplied = [part for part, number in parts if _is_supply(part, number)]
            if supplied and all(_is_supply(part, number) for part, number in parts):
                names = _listing(dict.fromkeys(item.reference for item in supplied))
                self._report(Severity.WARNING, f"nothing feeds the supply {net.name} of {names}", "supply", supplied[0].id,
                             [net.name.casefold()])  # fmt: skip


def _is_supply(component: Component, number: int) -> bool:
    pin = component.symbol.pin(number)
    return component.symbol.prefix.upper() == "X" and (pin.type is PinType.POWER or pin.name.upper() in _SUPPLY_NAMES)


def _is_output(component: Component, number: int) -> bool:
    pin = component.symbol.pin(number)
    return pin.type is PinType.OUTPUT or (component.symbol.name.startswith("opamp") and pin.name.upper() == "OUT")


def _path(edges: Mapping[str, list[tuple[str, _Element]]], start: str, goal: str) -> list[_Element]:
    """Return the elements between two nets of a tree."""
    came: dict[str, tuple[str, _Element]] = {}
    queue = deque([start])
    while queue and goal not in came:
        here = queue.popleft()
        for there, element in edges[here]:
            if there not in came and there != start:
                came[there] = here, element
                queue.append(there)
    path = []
    while goal != start and goal in came:
        goal, element = came[goal]
        path.append(element)
    return path


def _listing(names: Iterable[str]) -> str:
    items = list(names)
    if len(items) > 5:
        items = [*items[:4], f"{len(items) - 4} more"]
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}" if items else ""


def _defined_names(body: Iterable[str]) -> frozenset[str] | None:
    """Return the names of models and parameters; None if some may be in files."""
    found: set[str] = set()
    for line in body:
        words = line.split(None, 2)
        card = words[0].lower() if words else ""
        if card in (".include", ".inc", ".lib"):
            return None
        if card == ".model" and len(words) > 1:
            found.add(words[1].casefold())
        elif card in (".param", ".subckt", ".step"):
            found |= {name.casefold() for name in re.findall(r"([A-Za-z_]\w*)\s*=", line)}
            if card == ".step":
                found |= {word.casefold() for word in line.split()[1:4]}
    return frozenset(found)


def check(project: Project, netlist: Netlist) -> list[Diagnostic]:
    """Return what is electrically wrong with a circuit.

    Args:
        project: The drawing.
        netlist: What :class:`~core.models.NetlistGenerator` made of it.
    """
    names = _defined_names(netlist.body)
    found: list[Diagnostic] = []
    for name, elements in netlist.elements.items():
        found += _SheetCheck(project.sheets[name], elements, name == project.root).run(names)
    return found + _check_stimulus(project, netlist)


_NO_SIGNAL = r"\bac\b\s*=?\s*0+(?:\.0*)?(?=\s|$)"
_AC_VALUE_RE = re.compile(rf"\s*[vi]\S*\s+\S+\s+\S+\s(?:.*\s)?(?!{_NO_SIGNAL})ac\b", re.IGNORECASE)  # AC alone means AC 1
_WAVEFORM_RE = re.compile(r"\b(?:sin|sine|pulse|exp|pwl|sffm|am)\s*\(", re.IGNORECASE)


def _check_stimulus(project: Project, netlist: Netlist) -> list[Diagnostic]:
    """Find out whether an AC analysis has a signal. Without one every answer is zero, and nothing is drawn."""
    lines = [line for line in netlist.body if line.strip()]
    cards = {line.split(None, 1)[0].casefold() for line in lines}
    if ".ac" not in cards or cards & {".include", ".inc", ".lib"} or any(map(_AC_VALUE_RE.match, lines)):
        return []
    text = "The AC analysis has no signal: no source has an AC value, so all results are zero"
    sources = [part for part in project.root_sheet.components.values() if part.enabled and part.symbol.name in ("voltage", "current")]
    # The one with a waveform is the signal; the others are often supplies.
    likely = [part for part in sources if _WAVEFORM_RE.search(part.value)] or sources
    if len(likely) != 1:
        hint = f". Write AC 1 in the value of the one that is the input{': ' if likely else ''}{_listing(part.reference for part in likely)}"
        return [Diagnostic(Severity.WARNING, text + hint, sheet=project.root, topic="stimulus")]
    part = likely[0]
    old = re.sub(_NO_SIGNAL, "", part.value, flags=re.IGNORECASE).strip()
    match = _WAVEFORM_RE.search(old)
    value = f"{old[: match.start()]}AC 1 {old[match.start() :]}" if match is not None else f"{old or 0} AC 1"
    fix = Fix(FixKind.VALUE, f"Give {part.reference} the value {value}", project.root, part.id, text=value)
    return [Diagnostic(Severity.WARNING, text, sheet=project.root, component_id=part.id, topic="stimulus", fixes=(fix,))]

