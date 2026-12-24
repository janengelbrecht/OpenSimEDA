"""Finds the simulation vectors behind a place on the drawing.

Voltages come straight from the net name. Currents are known per component
pin; the current in a wire follows from Kirchhoff's current law, by adding up
the pins on one side of it.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cached_property

from core.models import (
    Component,
    Connectivity,
    Netlist,
    PinRef,
    Point,
    Schematic,
    SymbolKind,
    Wire,
)

Terms = tuple[tuple[str, int], ...]
"""A sum of vectors with signs; the empty sum is zero."""

Reader = Callable[[str], float]
"""Returns the present value of a vector, or raises :class:`KeyError`."""

_TWO_PIN_VECTORS = {
    "r": "@{}[i]",
    "c": "@{}[i]",
    "d": "@{}[id]",
    "b": "@{}[i]",
    "f": "@{}[i]",
    "g": "@{}[i]",
    "i": "@{}[current]",
    "l": "{}#branch",
    "v": "{}#branch",
    "e": "{}#branch",
    "h": "{}#branch",
}
_TRANSISTOR_PINS = {"q": ("ic", "ib", "ie"), "j": ("id", "ig", "is"), "m": ("id", "ig", "is", "ib")}
_MODEL_RE = re.compile(r"\s*\.model\s+(\S+)\s+(\w+)(.*)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Model:
    type: str
    level: int


class ProbeMap:
    """Connects a drawn sheet to the vectors of its simulation.

    Args:
        sheet: The top-level sheet.
        netlist: The netlist generated from it.
    """

    def __init__(self, sheet: Schematic, netlist: Netlist, connectivity: Connectivity | None = None) -> None:
        self._sheet = sheet
        self._nets = connectivity or sheet.connectivity()
        self._currents: dict[PinRef, Terms | None] = {}
        models = _find_models(netlist.body)
        elements = {line.split(None, 1)[0].casefold() for line in netlist.body if line[:1].isalpha()}
        for component in sheet.components.values():
            element = netlist.element_names.get(component.id)
            for pin in component.symbol.pins:
                ref = PinRef(component.id, pin.number)
                self._currents[ref] = () if element is None else _pin_terms(component, element, pin.number, models)
                if element is not None and element.casefold() not in elements and f"v_{element}".casefold() in elements:
                    # Made of other elements, behind an ammeter: an ideal diode.
                    self._currents[ref] = ((f"v_{element}#branch".casefold(), 1 if pin.number == 1 else -1),)
                elif element is not None and element[0] in "iI" and element.casefold() not in elements and f"b_{element}".casefold() in elements:
                    # A current source that follows a formula: a load, or a sound.
                    self._currents[ref] = ((f"@b_{element}[i]".casefold(), 1 if pin.number == 1 else -1),)

    @property
    def saved_vectors(self) -> tuple[str, ...]:
        """Vectors that must be named in ``RunOptions.save``.

        Only names that are certain to exist are included: ngspice delivers no
        data at all if a single one is unknown.
        """
        names = {name for terms in self._currents.values() if terms for name, _ in terms if name.startswith("@")}
        return tuple(sorted(names))

    def current_names(self) -> tuple[dict[str, Terms], dict[str, str]]:
        """Return the known currents by name, for expressions.

        The names are ``r1`` for parts with two pins and ``q1:b`` for others;
        the second dictionary has them as they should be displayed.
        """
        currents: dict[str, Terms] = {}
        labels: dict[str, str] = {}
        for component in self._sheet.components.values():
            pins = component.symbol.ordered_pins
            for pin in pins if len(pins) != 2 else pins[:1]:
                terms = self._currents.get(PinRef(component.id, pin.number))
                if terms:
                    name = component.reference if len(pins) == 2 else f"{component.reference}:{pin.name}"
                    currents[name.casefold()] = terms
                    labels[name.casefold()] = name
        return currents, labels

    def net_name_at(self, point: Point) -> str | None:
        """Return the SPICE name of the net at a point."""
        net = self._nets.net_at(point)
        return net.name if net else None

    def pin_current(self, component_id: str, pin_number: int) -> Terms | None:
        """Return the current *into* a pin, or None if it is not available."""
        return self._currents.get(PinRef(component_id, pin_number))

    def wire_current(self, wire_id: str, point: Point) -> tuple[Terms, Point] | None:
        """Return the current in a wire, and the direction it is counted in.

        Returns None if it cannot be determined, as in a loop of wires.
        """
        graph = self._graph
        wire, stops = self._sheet.wires[wire_id], graph.stops[wire_id]
        near = _onto(wire, point)
        pair = next(((a, b) for a, b in zip(stops, stops[1:]) if a <= near <= b), None)
        if pair is None:
            return None
        a, b = pair
        towards_b = self._current_beyond(b, a)
        if towards_b is not None:
            return towards_b, b - a
        towards_a = self._current_beyond(a, b)
        return None if towards_a is None else (towards_a, a - b)

    @cached_property
    def _graph(self) -> _WireGraph:
        return _WireGraph(self._sheet)

    def _current_beyond(self, start: Point, blocked: Point) -> Terms | None:
        """Add up the current into all pins reached without passing ``blocked``.

        ``start`` and ``blocked`` are the ends of the piece of wire in question.
        """
        graph = self._graph
        reached, queue = {start}, [start]
        while queue:
            here = queue.pop()
            for neighbour in graph.neighbours[here]:
                if neighbour in reached or (here == start and neighbour == blocked):
                    continue
                if neighbour == blocked:
                    return None  # a loop: the current could go either way
                reached.add(neighbour)
                queue.append(neighbour)
        if reached & graph.grounds or any(group & reached and group - reached for group in graph.names.values()):
            return None  # connected to the other side, or elsewhere, by name
        total: list[tuple[str, int]] = []
        for point in reached:
            for ref in graph.pins.get(point, ()):
                terms = self._currents.get(ref)
                if terms is None:
                    return None
                total.extend(terms)
        return tuple(sorted(total))


class _WireGraph:
    """The wires of a sheet, divided at every point where something connects."""

    def __init__(self, sheet: Schematic) -> None:
        self.pins: defaultdict[Point, list[PinRef]] = defaultdict(list)
        self.names: defaultdict[str, set[Point]] = defaultdict(set)
        self.grounds: set[Point] = set()
        self.stops: dict[str, list[Point]] = {}
        self.neighbours: defaultdict[Point, set[Point]] = defaultdict(set)
        for component in sheet.components.values():
            for pin, position in component.pin_positions():
                self.pins[position].append(PinRef(component.id, pin.number))
                if component.symbol.kind is SymbolKind.GROUND:
                    self.grounds.add(position)
        for label in sheet.labels.values():
            self.names[label.name.casefold()].add(label.position)
            if label.port is not None or label.is_ground:
                self.grounds.add(label.position)

        points = {end for wire in sheet.wires.values() for end in (wire.start, wire.end)}
        points.update(self.pins, *self.names.values())
        rows: defaultdict[int, list[Point]] = defaultdict(list)
        columns: defaultdict[int, list[Point]] = defaultdict(list)
        for point in sorted(points):
            rows[point.y].append(point)
            columns[point.x].append(point)
        for wire in sheet.wires.values():
            if wire.is_horizontal or wire.is_vertical:
                line = rows[wire.start.y] if wire.is_horizontal else columns[wire.start.x]
                low, high = sorted((wire.start, wire.end))
                stops = line[bisect_left(line, low) : bisect_right(line, high)]
            else:
                stops = sorted(point for point in points if wire.contains(point))
            self.stops[wire.id] = stops
            for a, b in zip(stops, stops[1:]):
                self.neighbours[a].add(b)
                self.neighbours[b].add(a)


def _onto(wire: Wire, point: Point) -> Point:
    """Clamp a nearby point to a horizontal or vertical wire."""
    if wire.is_horizontal:
        low, high = sorted((wire.start.x, wire.end.x))
        return Point(min(max(point.x, low), high), wire.start.y)
    if wire.is_vertical:
        low, high = sorted((wire.start.y, wire.end.y))
        return Point(wire.start.x, min(max(point.y, low), high))
    return point


def evaluate(terms: Terms, read: Reader) -> float:
    """Return the present value of a sum; raises KeyError if data is missing."""
    return sum(sign * read(name) for name, sign in terms)


def format_quantity(value: float, unit: str) -> str:
    """Return a value with an SI prefix, such as ``12.35 mA``."""
    if value == 0 or not math.isfinite(value):
        return f"{value:g} {unit}"
    exponent = min(max(math.floor(math.log10(abs(value) * (1 + 1e-9)) / 3), -5), 4)
    text = f"{value / 1000.0**exponent:.4g}"
    if text in ("1000", "-1000") and exponent < 4:  # 999.99 rounded
        exponent, text = exponent + 1, text[:-3]
    if "e" in text:
        return f"{value:.3e} {unit}"
    return f"{text} {'fpnµm kMGT'[exponent + 5].strip()}{unit}"


def _find_models(lines: Iterable[str]) -> dict[str, _Model]:
    joined: list[str] = []
    for line in lines:
        if line.startswith("+") and joined:
            joined[-1] += " " + line[1:]
        else:
            joined.append(line)
    models: dict[str, _Model] = {}
    for line in joined:
        if match := _MODEL_RE.match(line):
            level = re.search(r"\blevel\s*=\s*(\d+)", match.group(3), re.IGNORECASE)
            models[match.group(1).casefold()] = _Model(match.group(2).lower(), int(level.group(1)) if level else 1)
    return models


def _template_terms(template: str, element: str, pin: int) -> Terms | None:
    """Add up the currents of the elements in a template that touch a pin."""
    terms: list[tuple[str, int]] = []
    for line in template.splitlines():
        words = line.replace("${ref}", element).replace("$ref", element).split()
        if not words or words[0][0] == "*" or f"$n{pin}" not in words[1:]:
            continue
        vector = _TWO_PIN_VECTORS.get(words[0][0].casefold())
        if vector is None or f"$n{pin}" in words[3:]:
            return None
        terms.append((vector.format(words[0].casefold()), 1 if words[1] == f"$n{pin}" else -1))
    return tuple(terms)


def _pin_terms(component: Component, element: str, pin: int, models: dict[str, _Model]) -> Terms | None:
    """Return the current into one pin of a simulated component."""
    if component.symbol.behavior and component.symbol.spice_template:
        return _template_terms(component.symbol.spice_template, element.casefold(), pin)
    kind, name = element[0].casefold(), element.casefold()
    if kind in _TWO_PIN_VECTORS and not component.symbol.spice_template:
        if pin > 2:
            return ()  # the control inputs of a source
        return ((_TWO_PIN_VECTORS[kind].format(name), 1 if pin == 1 else -1),)
    parameters = _TRANSISTOR_PINS.get(kind)
    if parameters is None or pin > len(parameters):
        return None
    model = models.get((component.value.split() or [""])[0].casefold())
    # ngspice counts P-channel currents the other way round, but not PNP ones.
    sign = -1 if model is not None and model.type in ("pmos", "pjf") else 1
    if model is None or model.level != 1 or model.type not in ("npn", "pnp", "njf", "pjf", "nmos", "pmos"):
        # Other models lack some of the parameters. Without the model card, for
        # instance in a library file, even the sign is unknown.
        return ((f"@{name}[{parameters[0]}]", sign),) if model is not None and pin == 1 else None
    if kind == "m" and pin == 3 and len(component.symbol.pins) == 3:
        return ((f"@{name}[is]", sign), (f"@{name}[ib]", sign))  # bulk tied to source
    return ((f"@{name}[{parameters[pin - 1]}]", sign),)
