"""Orthogonal wire routing that avoids components and accidental connections."""

from __future__ import annotations

import heapq
import itertools
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator

from core.models import GRID, Connectivity, Net, Point, Rect, Schematic
from core.texts import boxes as text_boxes

_BEND_COST = 20
_CROSSING_COST = 10
_EDGE_COST = 10  # per step along the outline of a component
_BODY_COST = 400  # per step through a component; only when there is no way round
_TEXT_COST = 200  # per step through a reference or value; worth a detour, but not through a component
_CELL = 100
_MAX_EXPANSIONS = 40_000

_DIRECTIONS = (Point(1, 0), Point(0, 1), Point(-1, 0), Point(0, -1))
_State = tuple[Point, int]


class Router:
    """Finds wire paths on one sheet.

    A path never touches a foreign pin, label or wire end, and never bends on
    or runs along a foreign wire, because each of these would connect them. It
    may cross foreign wires. The sheet is indexed once, so create a new router
    after changing it.
    """

    def __init__(self, schematic: Schematic, grid: int = GRID, connectivity: Connectivity | None = None) -> None:
        self._grid = grid
        self._nets = connectivity or schematic.connectivity()
        self._sheet_bounds = schematic.bounds()
        self._contacts: defaultdict[Point, list[Net]] = defaultdict(list)
        self._contacts_in_row: dict[int, list[int]] = {}
        self._contacts_in_column: dict[int, list[int]] = {}
        self._rows: defaultdict[int, list[tuple[int, int, Net]]] = defaultdict(list)
        self._columns: defaultdict[int, list[tuple[int, int, Net]]] = defaultdict(list)
        self._diagonals = [wire for wire in schematic.wires.values() if not (wire.is_horizontal or wire.is_vertical)]
        self._bodies: defaultdict[tuple[int, int], list[Rect]] = defaultdict(list)
        self._texts: defaultdict[tuple[int, int], list[Rect]] = defaultdict(list)
        self._obstacles: tuple[Rect, ...] = ()
        self._index(schematic)

    def _index(self, schematic: Schematic) -> None:
        for component in schematic.components.values():
            for pin, position in component.pin_positions():
                self._contacts[position].append(self._nets.net_of_pin(component.id, pin.number))
            body = component.bounds()
            for cx in range(body.left // _CELL, body.right // _CELL + 1):
                for cy in range(body.top // _CELL, body.bottom // _CELL + 1):
                    self._bodies[cx, cy].append(body)
            for box in text_boxes(component):
                for cx in range(box.left // _CELL, box.right // _CELL + 1):
                    for cy in range(box.top // _CELL, box.bottom // _CELL + 1):
                        self._texts[cx, cy].append(box)
        for label in schematic.labels.values():
            self._contacts[label.position].append(self._nets.net_of_label(label.id))
        for wire in schematic.wires.values():
            net = self._nets.net_of_wire(wire.id)
            self._contacts[wire.start].append(net)
            self._contacts[wire.end].append(net)
            if wire.is_horizontal:
                self._rows[wire.start.y].append((*sorted((wire.start.x, wire.end.x)), net))  # type: ignore[arg-type]
            elif wire.is_vertical:
                self._columns[wire.start.x].append((*sorted((wire.start.y, wire.end.y)), net))  # type: ignore[arg-type]
        rows: defaultdict[int, list[int]] = defaultdict(list)
        columns: defaultdict[int, list[int]] = defaultdict(list)
        for point in self._contacts:
            rows[point.y].append(point.x)
            columns[point.x].append(point.y)
        self._contacts_in_row = {y: sorted(xs) for y, xs in rows.items()}
        self._contacts_in_column = {x: sorted(ys) for x, ys in columns.items()}

    # -- queries --------------------------------------------------------------- #

    def nets_at(self, point: Point) -> list[Net]:
        """Return every net touching a point; more than one where wires cross."""
        found = [*self._contacts.get(point, ())]
        found += [net for low, high, net in self._rows.get(point.y, ()) if low <= point.x <= high]
        found += [net for low, high, net in self._columns.get(point.x, ()) if low <= point.y <= high]
        found += [self._nets.net_of_wire(wire.id) for wire in self._diagonals if wire.contains(point)]
        return list({id(net): net for net in found}.values())

    def route(self, start: Point, goal: Point, obstacles: Iterable[Rect] = ()) -> list[Point] | None:
        """Return the corners of a path, or None if there is no legal one.

        Args:
            obstacles: More bodies to go around, such as those being moved.
        """
        if start == goal:
            return [start]
        self._obstacles = tuple(obstacles)
        own = {id(net) for net in (*self.nets_at(start), *self.nets_at(goal))}
        span = Rect.around((start, goal))
        region = span.expanded(max(12 * self._grid, start.manhattan(goal) // 4))
        path = self._search(start, goal, region, own)
        if path is None and self._sheet_bounds is not None:
            path = self._search(start, goal, span.united(self._sheet_bounds).expanded(12 * self._grid), own)
        return path

    # -- search ------------------------------------------------------------------ #

    def _search(self, start: Point, goal: Point, region: Rect, own: set[int]) -> list[Point] | None:
        """A* over (point, direction), minimizing length and bends."""
        order = itertools.count()
        first: _State = (start, -1)
        costs: dict[_State, int] = {first: 0}
        parents: dict[_State, _State] = {}
        queue: list[tuple[int, int, int, _State]] = [(self._estimate(start, goal), 0, next(order), first)]
        done: set[_State] = set()
        while queue and len(done) < _MAX_EXPANSIONS:
            _, _, _, state = heapq.heappop(queue)
            if state in done:
                continue
            done.add(state)
            point, heading = state
            if point == goal:
                return _corners(state, parents)
            may_turn = heading < 0 or not self._is_foreign_wire(point, own)
            for index, neighbour in self._neighbours(point, goal, region):
                if heading >= 0 and (index == (heading + 2) % 4 or (index != heading and not may_turn)):
                    continue
                step = self._step_cost(point, neighbour, index, goal, own)
                if step is None:
                    continue
                cost = costs[state] + step + (_BEND_COST if heading >= 0 and index != heading else 0)
                following = (neighbour, index)
                if cost < costs.get(following, cost + 1):
                    costs[following] = cost
                    parents[following] = state
                    rest = self._estimate(neighbour, goal)
                    # Among equal totals, prefer the state closest to the goal.
                    heapq.heappush(queue, (cost + rest, rest, next(order), following))
        return None

    @staticmethod
    def _estimate(point: Point, goal: Point) -> int:
        bend = _BEND_COST if point.x != goal.x and point.y != goal.y else 0
        return point.manhattan(goal) + bend

    def _neighbours(self, point: Point, goal: Point, region: Rect) -> Iterator[tuple[int, Point]]:
        """Yield the next point each way; the goal's row and column always count."""
        for index, direction in enumerate(_DIRECTIONS):
            if direction.x:
                x = _advance(point.x, direction.x, self._grid, goal.x)
                neighbour = Point(x, point.y)
            else:
                neighbour = Point(point.x, _advance(point.y, direction.y, self._grid, goal.y))
            if region.contains(neighbour):
                yield index, neighbour

    def _step_cost(self, a: Point, b: Point, direction: int, goal: Point, own: set[int]) -> int | None:
        """Return the cost of one step, or None if it would make a connection."""
        horizontal = direction % 2 == 0
        if horizontal:
            low, high = sorted((a.x, b.x))
            contacts, along = self._contacts_in_row.get(a.y), self._rows.get(a.y, ())
        else:
            low, high = sorted((a.y, b.y))
            contacts, along = self._contacts_in_column.get(a.x), self._columns.get(a.x, ())
        if contacts:
            for position in contacts[bisect_left(contacts, low) : bisect_right(contacts, high)]:
                point = Point(position, a.y) if horizontal else Point(a.x, position)
                if point not in (a, goal) and any(id(net) not in own for net in self._contacts[point]):
                    return None
        for first, last, net in along:
            if first < high and last > low and id(net) not in own:
                return None
        if b == goal and self._is_foreign_wire(b, own):
            return None
        cost = high - low
        if self._is_foreign_wire(b, own):
            cost += _CROSSING_COST
        return cost + self._body_cost(a, b, horizontal)

    def _body_cost(self, a: Point, b: Point, horizontal: bool) -> int:
        cost = 0
        middle_x, middle_y = (a.x + b.x) / 2, (a.y + b.y) / 2
        cell = int(middle_x // _CELL), int(middle_y // _CELL)
        for text in self._texts.get(cell, ()):
            if text.left < middle_x < text.right and text.top < middle_y < text.bottom:
                cost += _TEXT_COST
        for body in (*self._bodies.get(cell, ()), *self._obstacles):
            if not (body.left <= middle_x <= body.right and body.top <= middle_y <= body.bottom):
                continue
            inside = body.top < a.y < body.bottom if horizontal else body.left < a.x < body.right
            cost += _BODY_COST if inside else _EDGE_COST
        return cost

    def _is_foreign_wire(self, point: Point, own: set[int]) -> bool:
        for low, high, net in self._rows.get(point.y, ()):
            if low <= point.x <= high and id(net) not in own:
                return True
        for low, high, net in self._columns.get(point.x, ()):
            if low <= point.y <= high and id(net) not in own:
                return True
        return any(
            wire.contains(point) and id(self._nets.net_of_wire(wire.id)) not in own for wire in self._diagonals
        )


def part_within(sheet: Schematic, area: Rect) -> Schematic:
    """Return the components, wires and labels that reach into an area, for routing on a large sheet.

    What is connected outside the area seems to be separate nets in the part.
    A route in it is therefore still legal on the whole sheet.
    """
    reach: dict[int, int] = {}
    components = {}
    for key, part in sheet.components.items():
        if (size := reach.get(id(part.symbol))) is None:
            size = max(max(abs(corner.x), abs(corner.y)) for corner in part.symbol.bounds().corners())
            reach[id(part.symbol)] = size
        x, y = part.position.x, part.position.y
        if area.left - size <= x <= area.right + size and area.top - size <= y <= area.bottom + size:
            components[key] = part
    wires = {
        key: wire for key, wire in sheet.wires.items()
        if min(wire.start.x, wire.end.x) <= area.right and max(wire.start.x, wire.end.x) >= area.left
        and min(wire.start.y, wire.end.y) <= area.bottom and max(wire.start.y, wire.end.y) >= area.top
    }  # fmt: skip
    return Schematic("", components, wires, {key: label for key, label in sheet.labels.items() if area.contains(label.position)})


def _advance(position: int, sign: int, grid: int, goal: int) -> int:
    """Return the next global grid line, stopping at the goal on the way."""
    following = (position // grid + 1) * grid if sign > 0 else -((-position) // grid + 1) * grid
    return goal if min(position, following) < goal < max(position, following) else following


def _corners(state: _State, parents: dict[_State, _State]) -> list[Point]:
    """Trace a path back, keeping only its ends and corners."""
    path = [state[0]]
    while state in parents:
        previous = parents[state]
        if previous not in parents or previous[1] != state[1]:
            path.append(previous[0])
        state = previous
    return path[::-1]


def direct_path(start: Point, goal: Point) -> list[Point]:
    """Return a plain L-shaped path, for when routing is off or impossible."""
    corner = Point(goal.x, start.y)
    return [start, goal] if corner in (start, goal) else [start, corner, goal]
