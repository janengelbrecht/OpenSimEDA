"""Changes to the drawing of a symbol. No Qt."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace

from core.models import GRID, Graphic, GraphicKind, Orientation, Pin, PinType, Point, Rect, SymbolDef, SymbolKind

_CURVE_STEPS = 32
_MOST_UNDO = 200


@dataclass(frozen=True)
class Drawing:
    """Lines and pins. The place of a pin in the list is its place among the SPICE nodes.

    Items are told apart by index: graphics first, then pins.
    """

    graphics: tuple[Graphic, ...] = ()
    pins: tuple[Pin, ...] = ()

    @classmethod
    def of(cls, symbol: SymbolDef) -> Drawing:
        """Return the drawing of a symbol."""
        return cls(symbol.graphics, symbol.ordered_pins).numbered()

    def numbered(self) -> Drawing:
        """Return the drawing with the pins numbered in order."""
        return replace(self, pins=tuple(replace(pin, number=place) for place, pin in enumerate(self.pins, start=1)))

    def __len__(self) -> int:
        return len(self.graphics) + len(self.pins)

    def is_pin(self, index: int) -> bool:
        return index >= len(self.graphics)

    def pin_index(self, place: int) -> int:
        """Return the index of the pin at a place in the list, from 0."""
        return len(self.graphics) + place

    def points(self, index: int) -> tuple[Point, ...]:
        """Return the points that define an item."""
        return (self.pins[index - len(self.graphics)].position,) if self.is_pin(index) else self.graphics[index].points

    def bounds(self) -> Rect | None:
        """Return the box around everything; None if there is nothing."""
        points = [pin.position for pin in self.pins] + [point for item in self.graphics for point in item.extent()]
        return Rect.around(points) if points else None

    # -- changes ------------------------------------------------------------------ #

    def with_graphic(self, graphic: Graphic) -> Drawing:
        return replace(self, graphics=(*self.graphics, graphic))

    def with_pin(self, position: Point, name: str = "") -> Drawing:
        """Add a pin at the end of the list."""
        number = len(self.pins) + 1
        return replace(self, pins=(*self.pins, Pin(number, name or self._free_name(number), position)))

    def _free_name(self, number: int) -> str:
        names = {pin.name for pin in self.pins}
        while str(number) in names:
            number += 1
        return str(number)

    def with_item(self, index: int, item: Graphic | Pin) -> Drawing:
        """Replace one item by another of its kind."""
        if isinstance(item, Pin):
            place = index - len(self.graphics)
            return replace(self, pins=(*self.pins[:place], item, *self.pins[place + 1 :]))
        return replace(self, graphics=(*self.graphics[:index], item, *self.graphics[index + 1 :]))

    def item(self, index: int) -> Graphic | Pin:
        return self.pins[index - len(self.graphics)] if self.is_pin(index) else self.graphics[index]

    def without(self, indexes: Collection[int]) -> Drawing:
        """Remove items."""
        count = len(self.graphics)
        return Drawing(
            tuple(item for index, item in enumerate(self.graphics) if index not in indexes),
            tuple(pin for index, pin in enumerate(self.pins, start=count) if index not in indexes),
        ).numbered()

    def moved(self, indexes: Collection[int], delta: Point) -> Drawing:
        """Move items."""
        return self._mapped(indexes, lambda point: point + delta)

    def turned(self, indexes: Collection[int], orientation: Orientation, center: Point) -> Drawing:
        """Rotate or mirror items about a point."""
        changed = self._mapped(indexes, lambda point: orientation.apply(point - center) + center)
        if not orientation.mirrored:
            return changed
        # Arcs run counter-clockwise, so mirroring swaps where they start and end.
        graphics = tuple(
            replace(item, points=(*item.points[:2], item.points[3], item.points[2]))
            if item.kind is GraphicKind.ARC and index in indexes else item
            for index, item in enumerate(changed.graphics)
        )  # fmt: skip
        return replace(changed, graphics=graphics)

    def _mapped(self, indexes: Collection[int], change: Callable[[Point], Point]) -> Drawing:
        count = len(self.graphics)
        return Drawing(
            tuple(replace(item, points=tuple(map(change, item.points))) if index in indexes else item
                  for index, item in enumerate(self.graphics)),
            tuple(replace(pin, position=change(pin.position)) if index in indexes else pin
                  for index, pin in enumerate(self.pins, start=count)),
        )  # fmt: skip

    def with_point(self, index: int, number: int, position: Point) -> Drawing:
        """Move one of the points that define an item."""
        if self.is_pin(index):
            return self.moved([index], position - self.points(index)[0])
        item = self.graphics[index]
        points = (*item.points[:number], position, *item.points[number + 1 :])
        return self.with_item(index, replace(item, points=points))

    def with_pin_order(self, order: Sequence[int]) -> Drawing:
        """Put the pins in another order, given their present places from 0."""
        if sorted(order) != list(range(len(self.pins))):
            raise ValueError("every pin must be used once")
        return replace(self, pins=tuple(self.pins[place] for place in order)).numbered()

    # -- finding -------------------------------------------------------------------- #

    def distance(self, index: int, x: float, y: float) -> float:
        """Return how far a place is from the lines of an item."""
        if self.is_pin(index) or self.graphics[index].kind is GraphicKind.TEXT:
            at = self.points(index)[0]
            return math.hypot(at.x - x, at.y - y)
        outline = outline_of(self.graphics[index])
        return min(_distance((x, y), a, b) for a, b in zip(outline, outline[1:]))

    def nearest(self, x: float, y: float, reach: float) -> int | None:
        """Return the item at a place. Pins are preferred, then what was drawn last."""
        found = [(round(self.distance(index, x, y) / reach, 1), not self.is_pin(index), -index) for index in range(len(self))]
        close = [item for item in found if item[0] <= 1]
        return -min(close, key=lambda item: (item[1], item[0], item[2]))[2] if close else None

    def inside(self, area: Rect) -> list[int]:
        """Return the items that lie wholly in a rectangle."""
        extents = [item.extent() for item in self.graphics] + [(pin.position,) for pin in self.pins]
        return [index for index, points in enumerate(extents) if all(map(area.contains, points))]

    def problems(self) -> list[str]:
        """Return what would keep the symbol from being used."""
        found: list[str] = []
        if not self.pins:
            found.append("The symbol needs at least one pin.")
        names = [pin.name.casefold() for pin in self.pins]
        if twice := sorted({name for name in names if names.count(name) > 1}):
            found.append(f"Every pin needs a name of its own; {twice[0]} is used twice.")
        if not all(names):
            found.append("Every pin needs a name.")
        places = [pin.position for pin in self.pins]
        if len(set(places)) < len(places):
            found.append("Two pins are in the same place.")
        if any(point.x % GRID or point.y % GRID for point in places):
            found.append(f"Pins must be on the grid of {GRID}, or wires cannot reach them.")
        return found

    def symbol(self, name: str, letter: str, reference: str, value: str = "", description: str = "", category: str = "") -> SymbolDef:
        """Return the drawing as a symbol without a model."""
        return SymbolDef(name, letter, self.pins, self.graphics, SymbolKind.DEVICE, description, category, value,
                         reference_prefix=reference)  # fmt: skip


def outline_of(graphic: Graphic) -> list[tuple[float, float]]:
    """Return a graphic as a chain of points."""
    first, *_, last = graphic.points
    if graphic.kind is GraphicKind.POLYLINE:
        return [(point.x, point.y) for point in graphic.points]
    second = graphic.points[1]
    if graphic.kind is GraphicKind.RECTANGLE:
        corners = [(first.x, first.y), (second.x, first.y), (second.x, second.y), (first.x, second.y)]
        return [*corners, corners[0]]
    x, y = (first.x + second.x) / 2, (first.y + second.y) / 2
    width, height = abs(second.x - first.x) / 2, abs(second.y - first.y) / 2
    begin, span = 0.0, 2 * math.pi
    if graphic.kind is GraphicKind.ARC:
        start = graphic.points[2]
        begin, end = (math.atan2(-(p.y - y) / (height or 1), (p.x - x) / (width or 1)) for p in (start, last))
        span = (end - begin) % (2 * math.pi) or 2 * math.pi
    angles = (begin + span * step / _CURVE_STEPS for step in range(_CURVE_STEPS + 1))
    return [(x + width * math.cos(angle), y - height * math.sin(angle)) for angle in angles]


def half_circle(start: Point, end: Point) -> Graphic:
    """Return the arc that runs counter-clockwise from one point to another, about their middle."""
    radius = max(1, round(math.hypot(end.x - start.x, end.y - start.y) / 2))
    middle = Point(round((start.x + end.x) / 2), round((start.y + end.y) / 2))
    corner = Point(radius, radius)
    return Graphic(GraphicKind.ARC, (middle - corner, middle + corner, start, end))


def _distance(at: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    """Return the distance from a point to a line segment."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    part = min(max(((at[0] - a[0]) * dx + (at[1] - a[1]) * dy) / length, 0.0), 1.0) if length else 0.0
    return math.hypot(a[0] + part * dx - at[0], a[1] + part * dy - at[1])


class History:
    """A drawing with the steps that led to it."""

    def __init__(self, drawing: Drawing) -> None:
        self._steps = [drawing]
        self._place = 0

    @property
    def present(self) -> Drawing:
        return self._steps[self._place]

    @property
    def can_undo(self) -> bool:
        return self._place > 0

    @property
    def can_redo(self) -> bool:
        return self._place < len(self._steps) - 1

    def push(self, drawing: Drawing) -> bool:
        """Take a step; returns False if nothing is different."""
        if drawing == self.present:
            return False
        self._steps = [*self._steps[: self._place + 1], drawing][-_MOST_UNDO:]
        self._place = len(self._steps) - 1
        return True

    def undo(self) -> None:
        self._place = max(0, self._place - 1)

    def redo(self) -> None:
        self._place = min(len(self._steps) - 1, self._place + 1)


PIN_TYPES = tuple(PinType)
