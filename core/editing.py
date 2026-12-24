"""Schematic editing operations that keep the wiring connected.

The functions change the schematic in place. They have no Qt dependency; the
UI wraps them in undo steps.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from core.models import (
    GRID,
    Component,
    NetLabel,
    Orientation,
    Point,
    Rect,
    Schematic,
    SymbolKind,
    TextItem,
    Wire,
    bus_members,
    new_id,
)
from core.router import Router, direct_path, part_within

_LARGE = 200  # components; above, routes are sought in a part of the sheet first
_AROUND = 600  # how far around a connection that part goes

PointMap = Callable[[Point], Point]
OrientationMap = Callable[[Orientation], Orientation]


Link = tuple[Point, Point, bool]
"""A connection to restore: a point that has moved, one that has not, and whether it is a bus."""


def connect(sheet: Schematic, start: Point, goal: Point, is_bus: bool = False) -> bool:
    """Draw an automatically routed wire.

    Returns:
        False if no clean route exists and a plain one was drawn instead.
    """
    path = None
    if len(sheet.components) > _LARGE:
        path = Router(part_within(sheet, Rect.around((start, goal)).expanded(_AROUND))).route(start, goal)
    path = path or Router(sheet).route(start, goal)
    sheet.add_wire_path(path or direct_path(start, goal), is_bus)
    return path is not None


def move_items(sheet: Schematic, ids: Collection[str], delta: Point, keeps_wires: bool = True) -> bool:
    """Move items, rerouting the wires attached to them.

    Args:
        keeps_wires: If false, the items are torn off their wires.

    Returns:
        False if some wire had no clean route.
    """
    return _transform(sheet, ids, lambda point: point + delta, lambda orientation: orientation, keeps_wires)


class DragPlan:
    """Routes the wires of items while they are being dragged.

    It works on a copy of the sheet without the items and their wires, which
    is indexed once, so each new position only costs the search itself.
    """

    def __init__(self, sheet: Schematic, ids: Collection[str]) -> None:
        rest = Schematic("", dict(sheet.components), {k: replace(w) for k, w in sheet.wires.items()}, dict(sheet.labels))
        chosen = set(ids)
        self._links = sorted(_detach(rest, chosen, lambda point: point), key=lambda link: link[0].manhattan(link[1]))
        self.rerouted = {key for key in sheet.wires if key not in rest.wires}
        """The wires that will be replaced."""
        self.carried = {key for key in chosen if key in sheet.wires} - set(ids)
        """The wires that go along although they are not chosen."""
        self._bodies = [part.bounds() for key, part in sheet.components.items() if key in chosen]
        for table in (rest.components, rest.wires, rest.labels):
            for key in chosen & table.keys():
                del table[key]
        self._rest = rest
        self._area: Rect | None = None  # what the router knows, if not all of it
        self._router: Router | None = None

    def _router_for(self, area: Rect) -> Router:
        """Return a router that knows an area; on large sheets it knows little more."""
        if self._router is None or self._area is not None and not _covers(self._area, area):
            is_large = len(self._rest.components) > _LARGE
            self._area = area.expanded(_AROUND) if is_large else None
            self._router = Router(self._rest if self._area is None else part_within(self._rest, self._area))
        return self._router

    def paths(self, offset: Point, seconds: float = 0.02) -> list[tuple[list[Point], bool]]:
        """Return the wires to show, and whether each is a bus. When time runs out, the rest are plain."""
        if not self._links:
            return []
        router = self._router_for(Rect.around([p for moved, fixed, _ in self._links for p in (moved + offset, fixed)]).expanded(200))
        end = time.perf_counter() + seconds
        bodies = [Rect(b.left + offset.x, b.top + offset.y, b.right + offset.x, b.bottom + offset.y) for b in self._bodies]
        found = []
        for moved, fixed, is_bus in self._links:
            goal = moved + offset
            path = router.route(fixed, goal, bodies) if time.perf_counter() < end else None
            found.append((path or direct_path(fixed, goal), is_bus))
        return found


def draw_wire(sheet: Schematic, points: Sequence[Point], is_bus: bool = False) -> str:
    """Draw a wire. Where a single wire leaves a bus, it gets the next free name of that bus.

    Returns:
        The name that was given, if any.
    """
    sheet.add_wire_path(points, is_bus)
    given = ""
    if not is_bus and len(points) > 1:
        nets = sheet.connectivity()
        for end, towards in ((points[0], points[1]), (points[-1], points[-2])):
            bus, own = nets.bus_at(end), nets.net_at(end)
            if given or bus is None or own is None or own.is_bus or own.label_ids or own.is_ground or not bus.name:
                continue
            taken = {label.name.casefold() for label in sheet.labels.values()}
            members = bus_members(bus.name)
            given = next((name for name in members if name.casefold() not in taken), members[0])
            length = max(abs(towards.x - end.x), abs(towards.y - end.y))
            step = min(length, 2 * GRID)  # the name stands above its place, clear of the bus
            across = Point((towards.x - end.x) * step // length, (towards.y - end.y) * step // length)
            sheet.add_label(given, end + across if (end + across).manhattan(end) else towards)
    sheet.normalize_wires()
    return given


def name_open_pins(sheet: Schematic, ids: Collection[str], names: Sequence[str]) -> int:
    """Give the open pins of parts a short wire each, and names in order.

    Returns:
        How many pins got a name.
    """
    nets = sheet.connectivity()
    pins = []
    for component in (sheet.components[key] for key in ids if key in sheet.components):
        body = component.bounds()
        for pin, at in component.pin_positions():
            net = nets.net_of_pin(component.id, pin.number)
            if not net.is_bus and len(net.pins) == 1 and not net.label_ids and not net.wire_ids:
                out = min(
                    (abs(at.x - body.left), Point(-1, 0)), (abs(at.x - body.right), Point(1, 0)),
                    (abs(at.y - body.top), Point(0, -1)), (abs(at.y - body.bottom), Point(0, 1)),
                    key=lambda item: item[0],
                )[1]  # fmt: skip
                pins.append((at, out))
    count = 0
    for (at, out), name in zip(pins, names):
        sheet.add_wire(at, Point(at.x + 2 * GRID * out.x, at.y + 2 * GRID * out.y))
        sheet.add_label(name, Point(at.x + 2 * GRID * out.x, at.y + 2 * GRID * out.y))
        count += 1
    sheet.normalize_wires()
    return count


def _covers(outer: Rect, inner: Rect) -> bool:
    return outer.contains(Point(inner.left, inner.top)) and outer.contains(Point(inner.right, inner.bottom))


def rotate_items(sheet: Schematic, ids: Collection[str], quarter_turns: int = 1) -> bool:
    """Rotate items clockwise about their common centre."""
    pivot = _pivot(sheet, ids)
    turn = Orientation().rotated(quarter_turns)
    return _transform(sheet, ids, lambda p: turn.apply(p - pivot) + pivot, lambda o: o.rotated(quarter_turns))


def flip_items(sheet: Schematic, ids: Collection[str]) -> bool:
    """Mirror items left/right about their common centre."""
    pivot = _pivot(sheet, ids)
    return _transform(
        sheet, ids, lambda p: Point(2 * pivot.x - p.x, p.y), lambda orientation: orientation.flipped_horizontally()
    )


def delete_items(sheet: Schematic, ids: Iterable[str]) -> None:
    """Remove items and join the wires that are left."""
    for item_id in ids:
        sheet.remove(item_id)
    sheet.normalize_wires()


def place_component(sheet: Schematic, component: Component) -> None:
    """Add a component; a two-pin part dropped on a wire is inserted in it."""
    sheet.add_component(component)
    _cut_wire_under(sheet, component)
    sheet.normalize_wires()


def copy_items(sheet: Schematic, ids: Collection[str]) -> dict[str, Any]:
    """Return the items in serialized form, for the clipboard."""
    part = Schematic(
        sheet.name,
        {key: item for key, item in sheet.components.items() if key in ids},
        {key: item for key, item in sheet.wires.items() if key in ids},
        {key: item for key, item in sheet.labels.items() if key in ids},
        {key: item for key, item in sheet.texts.items() if key in ids},
    )
    return part.to_dict()


def paste_items(sheet: Schematic, data: Mapping[str, Any], offset: Point) -> list[str]:
    """Add copied items with new ids, and new references where taken.

    Raises:
        ProjectFormatError: if ``data`` was not made by :func:`copy_items`.
    """
    part = Schematic.from_dict(data)
    ids: list[str] = []
    for component in part.components.values():
        component.id = new_id()
        component.position += offset
        if component.symbol.kind is not SymbolKind.GROUND and sheet.find_component(component.reference):
            prefix = component.reference.rstrip("0123456789") or component.symbol.auto_reference_prefix
            component.reference = sheet.next_reference(prefix)
        sheet.add_component(component)
        ids.append(component.id)
    for wire in part.wires.values():
        new_wire = sheet.add_wire(wire.start + offset, wire.end + offset, wire.is_bus)
        ids.append(new_wire.id)
    for label in part.labels.values():
        ids.append(sheet.add_label(label.name, label.position + offset, label.port).id)
    for text in part.texts.values():
        ids.append(sheet.add_text(text.text, text.position + offset, text.kind).id)
    return ids


def items_bounds(sheet: Schematic, ids: Collection[str]) -> Rect | None:
    """Return the bounding box of some items."""
    part = Schematic(
        "",
        {key: item for key, item in sheet.components.items() if key in ids},
        {key: item for key, item in sheet.wires.items() if key in ids},
        {key: item for key, item in sheet.labels.items() if key in ids},
        {key: item for key, item in sheet.texts.items() if key in ids},
    )
    return part.bounds()


# --------------------------------------------------------------------------- #
# Transformations
# --------------------------------------------------------------------------- #


def _pivot(sheet: Schematic, ids: Collection[str]) -> Point:
    placed: list[Component | NetLabel | TextItem] = [
        item for table in (sheet.components, sheet.labels, sheet.texts) for key, item in table.items() if key in ids
    ]
    if len(placed) == 1 and not any(key in ids for key in sheet.wires):
        return placed[0].position
    bounds = items_bounds(sheet, ids)
    if bounds is None:
        return Point(0, 0)
    return Point((bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2).snapped()


def _transform(
    sheet: Schematic, ids: Collection[str], place: PointMap, orient: OrientationMap, keeps_wires: bool = True
) -> bool:
    chosen = set(ids)
    links = _detach(sheet, chosen, place) if keeps_wires else set()
    moved: list[Component] = []
    for component in sheet.components.values():
        if component.id in chosen:
            component.position = place(component.position)
            component.orientation = orient(component.orientation)
            moved.append(component)
    for wire in sheet.wires.values():
        if wire.id in chosen:
            wire.start, wire.end = place(wire.start), place(wire.end)
    items: list[NetLabel | TextItem] = [*sheet.labels.values(), *sheet.texts.values()]
    for item in items:
        if item.id in chosen:
            item.position = place(item.position)
    for component in moved:
        _cut_wire_under(sheet, component)
    clean = True
    # Short links first: they have the fewest alternatives.
    for start, goal, is_bus in sorted(links, key=lambda link: (link[0].manhattan(link[1]), link)):
        if start != goal:
            clean &= connect(sheet, start, goal, is_bus)
    sheet.normalize_wires()
    return clean


def _detach(sheet: Schematic, chosen: set[str], place: PointMap) -> set[Link]:
    """Find what the chosen items are attached to, before they move.

    Wires that merely lead to a moving item are taken out, to be routed anew.
    Those that carry other connections stay, and are extended instead.

    Returns:
        The connections to restore.
    """
    anchors: set[Point] = set()
    fixed_contacts: set[Point] = set()
    for component in sheet.components.values():
        target = anchors if component.id in chosen else fixed_contacts
        target.update(position for _, position in component.pin_positions())
    for label in sheet.labels.values():
        (anchors if label.id in chosen else fixed_contacts).add(label.position)
    bus_points = {label.position for label in sheet.labels.values() if bus_members(label.name)}
    bus_points |= {end for wire in sheet.wires.values() if wire.is_bus for end in (wire.start, wire.end)}
    fixed_wires: list[Wire] = []
    for wire in sheet.wires.values():
        if wire.id in chosen:
            anchors.update((wire.start, wire.end))
        else:
            fixed_wires.append(wire)

    links: set[Link] = set()
    removed: set[str] = set()
    carried: set[str] = set()
    for wire in fixed_wires:
        ends = [end for end in (wire.start, wire.end) if end in anchors]
        if not ends:
            continue
        others = [other for other in fixed_wires if other is not wire]
        # Other things attached along the wire, or at the end that moves.
        shared = any(wire.has_interior(p) or p in ends for p in fixed_contacts) or any(
            wire.has_interior(end) or end in ends for other in others for end in (other.start, other.end)
        )
        shared = shared or any(other.has_interior(end) for other in others for end in ends)
        shared = shared or any(wire.has_interior(anchor) for anchor in anchors)
        if shared:
            continue
        if len(ends) == 2:
            carried.add(wire.id)
        else:
            removed.add(wire.id)
            far = wire.end if ends[0] == wire.start else wire.start
            links.add((place(ends[0]), far, wire.is_bus))

    remaining = [wire for wire in fixed_wires if wire.id not in removed and wire.id not in carried]
    for anchor in anchors:
        touching = [wire for wire in remaining if wire.contains(anchor)]
        if anchor in fixed_contacts or touching:
            is_bus = all(wire.is_bus for wire in touching) if touching else anchor in bus_points
            links.add((place(anchor), anchor, is_bus))
    # A selected wire may also have fixed pins, labels or wire ends along it.
    points = fixed_contacts | {end for wire in remaining for end in (wire.start, wire.end)}
    for wire in sheet.wires.values():
        if wire.id in chosen:
            links.update((place(point), point, wire.is_bus) for point in points if wire.has_interior(point))

    for wire_id in removed:
        del sheet.wires[wire_id]
    chosen |= carried
    return links


def _cut_wire_under(sheet: Schematic, component: Component) -> None:
    """Remove the piece of wire that would short a two-pin part."""
    if len(component.symbol.pins) != 2:
        return
    a, b = sorted(position for _, position in component.pin_positions())
    for wire in list(sheet.wires.values()):
        if a != b and not wire.is_bus and wire.contains(a) and wire.contains(b):
            start, end = sorted((wire.start, wire.end))
            del sheet.wires[wire.id]
            for low, high in ((start, a), (b, end)):
                if low != high:
                    sheet.add_wire(low, high)
