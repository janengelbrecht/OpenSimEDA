"""Draws a netlist as a schematic: places the parts and connects them with wires.

The signal goes from left to right. Parts between two signals lie down, parts to
ground stand with the ground below them. Supplies and long connections get
labels. The drawing is always compared with the netlist afterwards; one that is
not the same is replaced by rows of parts with labels, which cannot go wrong.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field

from core.models import (
    Component,
    Orientation,
    Pin,
    Point,
    Rect,
    Rotation,
    Schematic,
)
from core.router import Router
from io_parsers.common import PartList

_SHEET_WIDTH = 1500
_STUB = 20
_MOST_PARTS = 150  # beyond that, wires make it no clearer, and take long
_MOST_PINS = 7  # of a net drawn with wires
_LONGEST = 460  # for one wire
_CELL = 100
_SUPPLY_RE = re.compile(r"\+?-?(?:v(?:cc|dd|ee|ss|pp|bat|in\+)|[+-]?\d+(?:\.\d+)?v|v[+-])\d*$", re.IGNORECASE)
_LOW_RE = re.compile(r"-|v(?:ee|ss|-)", re.IGNORECASE)

Placed = tuple[Component, Sequence[str]]
"""A part and the nets of its pins, in the order of ``ordered_pins``."""


def is_ground(node: str) -> bool:
    """Tell whether a node is ground."""
    return node.casefold() in ("0", "gnd")


def arrange(sheet: Schematic, parts: PartList, items: Sequence[Placed]) -> int:
    """Draw parts that are on the sheet already, and their connections.

    Returns:
        The y coordinate below everything.
    """
    if 1 < len(items) <= _MOST_PARTS:
        known = set(sheet.components), set(sheet.wires), set(sheet.labels)
        drawing = _Drawing(sheet, parts, items)
        drawing.draw()
        if is_faithful(sheet, items):
            return drawing.bottom
        for item_id in (*set(sheet.components) - known[0], *set(sheet.wires) - known[1], *set(sheet.labels) - known[2]):
            sheet.remove(item_id)
        for component, _ in items:
            component.orientation = Orientation()
    rows = _Rows(sheet, parts)
    for component, nodes in items:
        rows.place(component, nodes)
    return rows.bottom


def is_faithful(sheet: Schematic, items: Sequence[Placed]) -> bool:
    """Tell whether the drawing connects exactly the pins that the netlist does."""
    connectivity = sheet.connectivity()
    names: dict[str, int] = {}
    nets: dict[int, str] = {}
    for component, nodes in items:
        for pin, node in zip(component.symbol.ordered_pins, nodes):
            net = connectivity.net_of_pin(component.id, pin.number)
            key = "0" if is_ground(node) else node.casefold()
            if names.setdefault(key, id(net)) != id(net) or nets.setdefault(id(net), key) != key or net.is_ground != (key == "0"):
                return False
    return True


def _side(pin: Pin, bounds: Rect) -> Point:
    """Return the direction in which a pin points away from its symbol."""
    at = pin.position
    distances = {
        Point(0, -1): at.y - bounds.top,
        Point(0, 1): bounds.bottom - at.y,
        Point(-1, 0): at.x - bounds.left,
        Point(1, 0): bounds.right - at.x,
    }
    return min(distances, key=lambda side: distances[side])


class _Ends:
    """Draws what is at a pin: ground, or a label on a short wire."""

    def __init__(self, sheet: Schematic, parts: PartList) -> None:
        self._sheet = sheet
        self._parts = parts

    def end(self, start: Point, side: Point, node: str) -> None:
        """Connect a pin to ground or to a label with the name of its net."""
        end = Point(start.x + side.x * _STUB, start.y + side.y * _STUB)
        self._sheet.add_wire(start, end)
        if not is_ground(node):
            self._sheet.add_label(node, end)
        elif side.y < 0:  # ground hangs down, so lead the wire around
            self._sheet.add_wire(end, Point(end.x - _STUB, end.y))
            self._parts.add_ground(Point(end.x - _STUB, end.y))
        else:
            self._parts.add_ground(end)


class _Rows(_Ends):
    """Puts parts in rows. Every pin gets a short wire with the name of its net."""

    def __init__(self, sheet: Schematic, parts: PartList) -> None:
        super().__init__(sheet, parts)
        self._x = 0
        self._y = 0
        self.bottom = 0

    def place(self, component: Component, nodes: Sequence[str]) -> None:
        bounds = component.symbol.bounds()
        pins = component.symbol.ordered_pins
        names = max((len(node) for node in nodes if not is_ground(node)), default=0) * 8 + 2 * _STUB
        text = min(32, max(len(component.value), len(component.reference))) * 8
        left = -bounds.left + (names if any(_side(pin, bounds).x < 0 for pin in pins) else _STUB)
        right = bounds.right + max(text, names) + _STUB
        width = (left + right + 19) // 20 * 20
        if self._x and self._x + width > _SHEET_WIDTH:
            self._x, self._y = 0, self.bottom + 60
        component.position = Point(self._x + (left + 9) // 10 * 10, self._y - bounds.top + 40).snapped()
        for pin, node in zip(pins, nodes):
            self.end(component.position + pin.position, _side(pin, bounds), node)
        self._x += width
        self.bottom = max(self.bottom, component.position.y + bounds.bottom + 2 * _STUB)


@dataclass
class _Part:
    component: Component
    nodes: list[str]  # "0" for ground
    pins: list[Pin] = field(default_factory=list)

    def signals(self, rails: Collection[str]) -> list[str]:
        return [node for node in dict.fromkeys(self.nodes) if node != "0" and node not in rails]


class _Drawing(_Ends):
    """Places each part next to those it is connected to, then draws the wires."""

    def __init__(self, sheet: Schematic, parts: PartList, items: Sequence[Placed]) -> None:
        super().__init__(sheet, parts)
        self._items = [
            # A symbol may have fewer pins than the netlist has nodes: a MOSFET whose substrate is joined to its source.
            _Part(component, ["0" if is_ground(node) else node.casefold() for _, node in zip(pins, nodes)], pins)
            for component, nodes in items
            for pins in [list(component.symbol.ordered_pins)]
        ]
        self._names = {node.casefold(): node for _, nodes in items for node in nodes}
        self._users: defaultdict[str, list[_Part]] = defaultdict(list)
        for part in self._items:
            for node in set(part.nodes):
                self._users[node].append(part)
        self._rails = {node for node in self._users if node != "0" and self._is_rail(node)}
        self._pins: defaultdict[str, list[Point]] = defaultdict(list)  # of placed parts, by net
        self._taken: defaultdict[tuple[int, int], list[Rect]] = defaultdict(list)
        self.bottom = 0

    def _is_rail(self, node: str) -> bool:
        users = self._users[node]
        feeds = any(part.component.symbol.prefix == "V" and "0" in part.nodes for part in users)
        return len(users) > _MOST_PINS or bool(_SUPPLY_RE.match(node)) or (feeds and len(users) > 4)

    # -- placing ------------------------------------------------------------ #

    def draw(self) -> None:
        """Place and connect everything."""
        for part in self._in_order():
            self._place(part)
        self._draw_ends()
        self._draw_wires()

    def _in_order(self) -> Iterator[_Part]:
        """Yield the parts from the sources on, each next to one before it if possible."""
        waiting = {id(part): part for part in self._items}
        while waiting:
            first = min(waiting.values(), key=self._rank_as_start)
            queue = [first]
            del waiting[id(first)]
            while queue:
                part = queue.pop(0)
                yield part
                near = [other for node in part.signals(self._rails) for other in self._users[node] if id(other) in waiting]
                # What goes to ground is placed last, so that the way on stays straight.
                for other in sorted({id(item): item for item in near}.values(), key=lambda item: len(item.signals(self._rails)) < 2):
                    del waiting[id(other)]
                    queue.append(other)

    def _rank_as_start(self, part: _Part) -> tuple[bool, bool]:
        is_source = part.component.symbol.prefix in ("V", "I")
        return not part.signals(self._rails), not is_source

    def _orientations(self, part: _Part) -> list[Orientation]:
        """Return the ways a part may be turned, the best first."""
        if len(part.nodes) != 2 or part.pins[0].position.x != part.pins[1].position.x:
            return [Orientation()]
        upright, reverse = Orientation(), Orientation(Rotation.R180)
        first, second = (self._height(node) for node in part.nodes)
        if (first, second) != (1, 1):
            return [upright if first <= second or part.component.symbol.prefix in ("V", "I") else reverse]
        return [Orientation(Rotation.R270), Orientation(Rotation.R90), upright, reverse]

    def _place(self, part: _Part) -> None:
        best: tuple[int, int, Point, Orientation] | None = None
        anchors = [(index, at) for index, node in enumerate(part.nodes) if self._is_signal(node) for at in self._pins[node][-6:]]
        for turn, orientation in enumerate(self._orientations(part)):
            offsets = [orientation.apply(pin.position) for pin in part.pins]
            box = self._room(part, orientation)
            for index, at in anchors:
                for shift in _SHIFTS:
                    origin = Point(at.x + shift.x - offsets[index].x, at.y + shift.y - offsets[index].y)
                    cost = self._cost(part, origin, offsets) + 25 * turn
                    if best is not None and cost >= best[0]:
                        continue
                    if self._is_free(_moved(box, origin)):
                        best = (cost, turn, origin, orientation)
        if best is None:
            orientation = self._orientations(part)[0]
            box = self._room(part, orientation)
            origin = self._fresh(box, bool(part.signals(self._rails)))
        else:
            _, _, origin, orientation = best
            box = self._room(part, orientation)
        part.component.position, part.component.orientation = origin, orientation
        self._take(_moved(box, origin))
        for pin, node in zip(part.pins, part.nodes):
            self._pins[node].append(part.component.to_sheet(pin.position))

    def _height(self, node: str) -> int:
        """Return where a net belongs: supplies on top, ground at the bottom."""
        if node == "0":
            return 3
        return 1 if node not in self._rails else 2 if _LOW_RE.match(node) else 0

    def _is_signal(self, node: str) -> bool:
        return node != "0" and node not in self._rails

    def _cost(self, part: _Part, origin: Point, offsets: Sequence[Point]) -> int:
        """Return how far the pins are from what they connect to."""
        total = 0
        for node, offset in zip(part.nodes, offsets):
            placed = self._pins[node] if self._is_signal(node) else []
            if not placed:
                continue
            pin = origin + offset
            near = min(placed, key=pin.manhattan)
            total += pin.manhattan(near) + (30 if pin.x != near.x and pin.y != near.y else 0)
            total += 60 if pin.x < near.x else 0  # the signal goes to the right
        return total

    def _room(self, part: _Part, orientation: Orientation) -> Rect:
        """Return the space a part needs around its origin, with its texts and ends."""
        bounds = part.component.symbol.bounds()
        box = Rect.around([orientation.apply(corner) for corner in bounds.corners()])
        text = min(24, max(len(part.component.value), len(part.component.reference))) * 7 + 10
        left, top, right, bottom = box.left - 15, box.top - 15, box.right + 15, box.bottom + 15
        if box.width > box.height and len(part.nodes) == 2:
            top -= 25  # the texts are above and below
            right = max(right, box.left + text)
        else:
            right += text
        for pin, node in zip(part.pins, part.nodes):
            if self._is_signal(node):
                continue
            side = orientation.apply(_side(pin, bounds))
            reach = 45 if node == "0" else 30 + 8 * len(node) * abs(side.x)
            left, right = left - reach * (side.x < 0), right + reach * (side.x > 0)
            top, bottom = top - reach * (side.y < 0), bottom + reach * (side.y > 0)
        return Rect(left, top, right, bottom)

    def _fresh(self, box: Rect, is_signal: bool) -> Point:
        """Return a place for a part that is not connected to any before it."""
        if is_signal or not self._taken:
            return Point(-box.left, self.bottom + 40 - box.top).snapped()
        x = 0
        while not self._is_free(_moved(box, origin := Point(x - box.left, -200 - box.bottom).snapped())):
            x += 20
        return origin

    def _is_free(self, box: Rect) -> bool:
        return not any(box.intersects(other) for cell in _cells(box) for other in self._taken.get(cell, ()))

    def _take(self, box: Rect) -> None:
        for cell in _cells(box):
            self._taken[cell].append(box)
        self.bottom = max(self.bottom, box.bottom)

    # -- connecting --------------------------------------------------------- #

    def _draw_ends(self) -> None:
        for part in self._items:
            bounds = part.component.symbol.bounds()
            for pin, node in zip(part.pins, part.nodes):
                if not self._is_signal(node):
                    side = part.component.orientation.apply(_side(pin, bounds))
                    self.end(part.component.to_sheet(pin.position), side, self._names.get(node, "0"))

    def _draw_wires(self) -> None:
        links: list[tuple[int, Point, Point, str]] = []
        for node, points in self._pins.items():
            if self._is_signal(node):
                links += [(a.manhattan(b), a, b, node) for a, b in _tree(points)]
        groups = {(node, at): (node, at) for node, points in self._pins.items() for at in points}

        def find(key: tuple[str, Point]) -> tuple[str, Point]:
            while groups[key] != key:
                key = groups[key]
            return key

        for length, a, b, node in sorted(links, key=lambda link: link[0]):
            path = Router(self._sheet).route(a, b) if a != b and length <= _LONGEST else None
            if path is not None and _length(path) <= 2 * length + 200:
                self._sheet.add_wire_path(path)
            if a == b or path is not None and _length(path) <= 2 * length + 200:
                groups[find((node, a))] = find((node, b))
        for node, points in self._pins.items():
            if self._is_signal(node):
                for at in {find((node, point)): point for point in points}.values():
                    self._sheet.add_label(self._names[node], at)


_SHIFTS = sorted(
    (Point(x, y) for x in range(-160, 321, 20) for y in range(-240, 241, 20) if abs(x) + abs(y) >= 40),
    key=lambda shift: abs(shift.x) + abs(shift.y),
)


def _moved(box: Rect, by: Point) -> Rect:
    return Rect(box.left + by.x, box.top + by.y, box.right + by.x, box.bottom + by.y)


def _cells(box: Rect) -> Iterator[tuple[int, int]]:
    for x in range(box.left // _CELL, box.right // _CELL + 1):
        for y in range(box.top // _CELL, box.bottom // _CELL + 1):
            yield x, y


def _length(path: Sequence[Point]) -> int:
    return sum(a.manhattan(b) for a, b in zip(path, path[1:]))


def _tree(points: Sequence[Point]) -> Iterator[tuple[Point, Point]]:
    """Yield the shortest set of links that joins all points."""
    if not points:
        return
    joined, rest = [points[0]], list(points[1:])
    while rest:
        a, b = min(((a, b) for a in joined for b in rest), key=lambda pair: pair[0].manhattan(pair[1]))
        yield a, b
        rest.remove(b)
        joined.append(b)
