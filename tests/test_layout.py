"""Tests of the drawing of netlists."""

from __future__ import annotations

import pytest

from core.models import Component, NetlistGenerator, Point, Project, Schematic, Severity
from core.symbols import BUILTIN_SYMBOLS
from io_parsers.common import ImportResult, PartList
from io_parsers.layout import arrange
from io_parsers.spice import find_definition, parse_spice, to_project
from tests.conftest import is_part, wiring

AMPLIFIER = """Amplifier
VCC vcc 0 12
VEE vee 0 -12
Vin in 0 SIN(0 10m 1k)
C1 in b 10u
R1 vcc b 47k
R2 b 0 10k
RC vcc c 2.2k
Q1 c b e QX
RE e vee 1k
C2 c out 10u
RL out 0 10k
.model QX NPN(BF=200)
.tran 1u 5m
.end
"""


def nets_of(text: str) -> set[tuple[bool, frozenset[tuple[str, int]]]]:
    """Return the connections in a netlist of parts with two or three nodes."""
    nets: dict[str, set[tuple[str, int]]] = {}
    for line in text.splitlines()[1:]:
        words = line.split()
        if words and words[0][0].isalpha():
            for number, node in enumerate(words[1 : 4 if words[0][0] == "Q" else 3], start=1):
                nets.setdefault(node, set()).add((words[0], number))
    return {(name == "0", frozenset(pins)) for name, pins in nets.items()}


def test_an_amplifier_is_drawn_with_wires() -> None:
    sheet = to_project(parse_spice(AMPLIFIER), "amp").project.root_sheet
    assert wiring(sheet) == nets_of(AMPLIFIER)
    assert len(sheet.wires) > 10
    boxes = [part.bounds() for part in sheet.components.values() if is_part(part)]
    for index, box in enumerate(boxes):
        for other in boxes[index + 1 :]:
            assert min(box.right, other.right) <= max(box.left, other.left) or min(box.bottom, other.bottom) <= max(box.top, other.top)
    connectivity = sheet.connectivity()
    for part in sheet.components.values():
        if part.reference in ("VCC", "R2", "RL"):  # they stand, with ground below
            low = next(at for pin, at in part.pin_positions() if connectivity.net_of_pin(part.id, pin.number).is_ground)
            assert all(at.y <= low.y and at.x == low.x for _, at in part.pin_positions()), part.reference


@pytest.mark.parametrize("count", [1, 2, 40, 151])
def test_any_size_is_drawn_right(count: int) -> None:
    lines = [f"R{index} n{index} {'0' if index % 5 == 0 else f'n{index + 1}'} {index}k" for index in range(1, count + 1)]
    text = "\n".join(["ladder", *lines, ".end"])
    sheet = to_project(parse_spice(text), "ladder").project.root_sheet
    assert wiring(sheet) == nets_of(text)


def test_odd_connections() -> None:
    text = "odd\nR1 a a 1k\nR2 0 0 1k\nR3 b 0 1k\nR4 +5V b 1k\nR5 -5V b 2k\nV1 +5V -5V 1\n.end"
    assert wiring(to_project(parse_spice(text), "odd").project.root_sheet) == nets_of(text)


def test_nothing_to_draw_and_a_filled_sheet() -> None:
    sheet = Schematic("s")
    result = ImportResult(Project.single(sheet))
    parts = PartList(result, sheet)
    assert arrange(sheet, parts, []) >= 0
    label = sheet.add_label("mine", Point(-5000, -5000))
    items = [(parts.add(Component(BUILTIN_SYMBOLS["resistor"], f"R{index}", value="1k")), ["a", "0"]) for index in (1, 2)]
    arrange(sheet, parts, items)
    assert label.id in sheet.labels
    assert wiring(sheet) == {(False, frozenset({("R1", 1), ("R2", 1)})), (True, frozenset({("R1", 2), ("R2", 2)}))}


def test_resistance_of_diodes_is_kept() -> None:
    library = parse_spice(".model D1 D(Ron=0.1 Vfwd=0.4)\n.model M1 VDMOS(Rg=3 Ron=20m Vto=2)\n", has_title=False)
    assert "ron=0.1" in (find_definition(library, "D1") or "").lower()
    assert "ron" not in (find_definition(library, "M1") or "").lower()


def test_the_drawing_has_the_same_netlist() -> None:
    first = to_project(parse_spice(AMPLIFIER), "amp").project
    again = to_project(parse_spice(NetlistGenerator(first).generate().text), "amp").project
    assert wiring(again.root_sheet) == wiring(first.root_sheet)


def test_a_mosfet_with_a_bulk_node_of_its_own_is_drawn() -> None:
    """The symbol has three pins, but a netlist always names four nodes."""
    text = "inverter\nVDD vdd 0 5\nVIN in 0 0\nM1 out in vdd vdd MP\nM2 out in 0 0 MN\n.model MP PMOS\n.model MN NMOS\n.op\n.end\n"
    sheet = to_project(parse_spice(text), "inverter").project.root_sheet
    assert sum(is_part(part) for part in sheet.components.values()) == 4
    netlist = NetlistGenerator(Project.single(sheet)).generate()
    assert not [item for item in netlist.diagnostics if item.severity is Severity.ERROR]
