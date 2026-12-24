"""Draws the gates of the logic converter on a sheet."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from core import editing
from core.logic import OUTPUT, Gate, depth_of
from core.models import Component, Point, Project, Schematic
from core.router import Router
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import ImportResult, PartList
from io_parsers.layout import Placed, arrange, is_faithful

_GAP = 80
_COLUMN, _ROW, _STUB = 160, 80, 20


def draw_gates(sheet: Schematic, gates: Sequence[Gate]) -> dict[str, str]:
    """Add gates below everything on a sheet, with labels at the inputs and the output.

    Returns:
        The labels by the name of the input or output. They differ if a net of
        the sheet has that name already.
    """
    inner = {gate.output for gate in gates} - {OUTPUT}
    outer = sorted({net for gate in gates for net in gate.inputs} - inner) + [OUTPUT]
    taken = {label.name.casefold() for label in sheet.labels.values()}
    names = {}
    for name in (*outer, *sorted(inner)):
        number, free = 2, name
        while free.casefold() in taken:
            number, free = number + 1, f"{name}_{number}"
        names[name] = free
        taken.add(free.casefold())
    drawing = Schematic("gates")
    parts = PartList(ImportResult(Project.single(drawing)), drawing)
    items: list[Placed] = []
    for gate, place in zip(gates, _places(gates)):
        symbol = BUILTIN_SYMBOLS[gate.kind]
        part = parts.add(Component(symbol, "", place, value=symbol.default_value, params=dict(symbol.default_params)))
        items.append((part, [names[net] for net in (*gate.inputs, gate.output)]))
    _connect(drawing, gates, items, names)
    if not is_faithful(drawing, items):
        for item_id in (*drawing.wires, *drawing.labels):
            drawing.remove(item_id)
        arrange(drawing, parts, items)
    here, there = sheet.bounds(), drawing.bounds()
    if there is not None:
        corner = Point(here.left, here.bottom + _GAP) if here is not None else Point(0, 0)
        editing.paste_items(sheet, drawing.to_dict(), Point(corner.x - there.left, corner.y - there.top).snapped())
    return {name: names[name] for name in outer}


def _places(gates: Sequence[Gate]) -> list[Point]:
    """Return where the gates go: a column for each step of the signal, each gate halfway between those before it."""
    depth, by_output = depth_of(gates), {gate.output: gate for gate in gates}
    rows: dict[str, int] = {}
    ends: dict[int, int] = {}  # the first free row of each column

    def place(gate: Gate) -> None:
        before = [by_output[net] for net in dict.fromkeys(gate.inputs) if net in by_output]
        for other in before:
            if other.output not in rows:
                place(other)
        column = depth[gate.output]
        wanted = sum(rows[other.output] for other in before) // len(before) if before else max(ends.values(), default=0)
        rows[gate.output] = max(wanted, ends.get(column, 0)) // 20 * 20
        ends[column] = rows[gate.output] + _ROW

    place(by_output[OUTPUT])
    return [Point(depth[gate.output] * _COLUMN, rows[gate.output]) for gate in gates]


def _connect(sheet: Schematic, gates: Sequence[Gate], items: Sequence[Placed], names: Mapping[str, str]) -> None:
    """Draw wires between the gates, and a label at each input and at the output."""
    outputs = {gate.output: part.pin_position(len(gate.inputs) + 1) for gate, (part, _) in zip(gates, items)}
    links = []
    for gate, (part, _) in zip(gates, items):
        for number, net in enumerate(gate.inputs, start=1):
            pin = part.pin_position(number)
            if net in outputs:
                links.append((outputs[net].manhattan(pin), outputs[net], pin))
            else:
                end = Point(pin.x - _STUB, pin.y)
                sheet.add_wire(pin, end)
                sheet.add_label(names[net], end)
    end = Point(outputs[OUTPUT].x + _STUB, outputs[OUTPUT].y)
    sheet.add_wire(outputs[OUTPUT], end)
    sheet.add_label(names[OUTPUT], end)
    for _, start, pin in sorted(links, key=lambda link: link[0]):
        if (path := Router(sheet).route(start, pin)) is not None:
            sheet.add_wire_path(path)
