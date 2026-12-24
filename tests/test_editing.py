"""Tests of routing, editing, probing and live edits (no Qt)."""

from __future__ import annotations

import random
import time

import pytest

from core.editing import (
    connect,
    copy_items,
    delete_items,
    flip_items,
    items_bounds,
    move_items,
    paste_items,
    place_component,
    rotate_items,
)
from core.engine.bindings import NgspiceError
from core.engine.session import Alteration, NgspiceSession, RunOptions, SimulationState
from core.live_edit import live_changes
from core.models import (
    Component,
    NetlistGenerator,
    Orientation,
    Point,
    Rotation,
    Schematic,
    Wire,
)
from core.probing import ProbeMap, evaluate
from core.router import Router, direct_path
from core.symbols import BUILTIN_SYMBOLS as S
from tests.test_models import divider

P = Point


def partition(sheet: Schematic) -> set[frozenset[tuple[str, int]]]:
    """Return which pins are connected, by reference: the circuit itself."""
    nets = sheet.connectivity().nets
    groups = (
        frozenset((sheet.components[ref.component_id].reference, ref.pin_number) for ref in net.pins) for net in nets
    )
    return {group for group in groups if group}


def is_orthogonal(path: list[Point]) -> bool:
    return all((a.x == b.x) != (a.y == b.y) for a, b in zip(path, path[1:]))


# -- router ------------------------------------------------------------------- #


def test_straight_and_l_shaped_routes() -> None:
    router = Router(Schematic())
    assert router.route(P(0, 0), P(100, 0)) == [P(0, 0), P(100, 0)]
    path = router.route(P(0, 0), P(100, 50))
    assert path is not None and len(path) == 3 and is_orthogonal(path)
    assert router.route(P(5, 5), P(5, 5)) == [P(5, 5)]
    assert direct_path(P(0, 0), P(10, 20)) == [P(0, 0), P(10, 0), P(10, 20)]
    assert direct_path(P(0, 0), P(10, 0)) == [P(0, 0), P(10, 0)]


def test_off_grid_ends_are_reached() -> None:
    path = Router(Schematic()).route(P(3, 7), P(-48, 96))
    assert path is not None and path[0] == P(3, 7) and path[-1] == P(-48, 96) and is_orthogonal(path)


def test_route_goes_around_a_component() -> None:
    sheet = Schematic()
    part = sheet.place(S["resistor"], P(50, 0))
    path = Router(sheet).route(P(0, 0), P(100, 0))
    assert path is not None and len(path) == 4
    body = part.bounds()
    for a, b in zip(path, path[1:]):
        for t in range(101):
            x, y = a.x + (b.x - a.x) * t / 100, a.y + (b.y - a.y) * t / 100
            assert not (body.left < x < body.right and body.top < y < body.bottom)
        assert not any(Wire(a, b).contains(position) for _, position in part.pin_positions())


def test_route_crosses_but_does_not_touch_other_nets() -> None:
    sheet = Schematic()
    sheet.add_wire(P(50, -500), P(50, 500))
    path = Router(sheet).route(P(0, 0), P(100, 0))
    assert path == [P(0, 0), P(100, 0)]
    sheet.add_wire(P(50, 0), P(60, 40))  # now there is a wire end in the way
    path = Router(sheet).route(P(0, 0), P(100, 0))
    assert path is not None and not any(Wire(a, b).contains(P(50, 0)) for a, b in zip(path, path[1:]))


def test_blocked_route_returns_none() -> None:
    sheet = Schematic()
    for corner in ((-10, -10, 10, -10), (10, -10, 10, 10), (10, 10, -10, 10), (-10, 10, -10, -10)):
        sheet.add_wire(P(corner[0], corner[1]), P(corner[2], corner[3]))
    sheet.add_label("a", P(0, -10))
    sheet.add_label("b", P(10, 0))
    sheet.add_label("c", P(0, 10))
    sheet.add_label("d", P(-10, 0))
    assert Router(sheet).route(P(0, 0), P(200, 0)) is None
    assert connect(sheet, P(0, 0), P(200, 0)) is False


def test_random_routes_never_create_connections() -> None:
    rng = random.Random(3)
    slowest = 0.0
    failures = 0
    for _ in range(40):
        sheet = Schematic()
        for index in range(14):
            symbol = S[rng.choice(["resistor", "npn", "voltage", "nmos", "vcvs"])]
            position = P(rng.randrange(6) * 90 + index % 2 * 10, rng.randrange(6) * 90)
            if any(c.bounds().intersects(Component.create(symbol, "x", position).bounds().expanded(5))
                   for c in sheet.components.values()):  # fmt: skip
                continue
            sheet.place(symbol, position, orientation=Orientation(Rotation(rng.randrange(4)), rng.random() < 0.5))
        for _ in range(8):
            pins = [(c.reference, pin.number, at) for c in sheet.components.values() for pin, at in c.pin_positions()]
            (ref_a, pin_a, a), (ref_b, pin_b, b) = rng.sample(pins, 2)
            before = partition(sheet)
            begin = time.perf_counter()
            path = Router(sheet).route(a, b)
            slowest = max(slowest, time.perf_counter() - begin)
            if path is None:
                failures += 1
                continue
            assert is_orthogonal(path) or a == b
            sheet.add_wire_path(path)
            sheet.normalize_wires()
            joined = [group for group in before if (ref_a, pin_a) in group or (ref_b, pin_b) in group]
            expected = (before - set(joined)) | {frozenset().union(*joined)}
            assert partition(sheet) == expected
    assert failures < 16, "nearly every route should succeed"
    assert slowest < 1.0


# -- editing --------------------------------------------------------------------- #


def test_moving_keeps_the_circuit() -> None:
    sheet = divider()
    before = partition(sheet)
    r1 = sheet.find_component("R1")
    assert r1 is not None
    assert move_items(sheet, [r1.id], P(70, -40))
    assert r1.position == P(170, -40)
    assert partition(sheet) == before
    assert all(wire.is_horizontal or wire.is_vertical for wire in sheet.wires.values())


def test_moving_directly_connected_parts_adds_a_wire() -> None:
    sheet = Schematic()
    sheet.place(S["resistor"], P(0, 0))
    second = sheet.place(S["resistor"], P(0, 60))
    move_items(sheet, [second.id], P(50, 0))
    assert len(sheet.wires) == 1
    assert frozenset({("R1", 2), ("R2", 1)}) in partition(sheet)


def test_wires_between_moved_parts_move_along() -> None:
    sheet = Schematic()
    a = sheet.place(S["resistor"], P(0, 0))
    b = sheet.place(S["resistor"], P(100, 0))
    sheet.add_wire(P(0, -30), P(100, -30))
    move_items(sheet, [a.id, b.id], P(20, 20))
    assert [(w.start, w.end) for w in sheet.wires.values()] == [(P(20, -10), P(120, -10))]


def test_moving_a_wire_keeps_its_ends_connected() -> None:
    sheet = divider()
    before = partition(sheet)
    top = next(w for w in sheet.wires.values() if w.is_horizontal and w.start.y == -30)
    assert move_items(sheet, [top.id], P(0, -50))
    assert partition(sheet) == before
    assert min(w.start.y for w in sheet.wires.values()) == -80


def test_moved_wire_keeps_connections_along_it() -> None:
    sheet = Schematic()
    wire = sheet.add_wire(P(-100, -30), P(100, -30))
    sheet.place(S["resistor"], P(0, 0))
    sheet.add_label("x", P(100, -30))
    move_items(sheet, [wire.id], P(0, -40))
    nets = sheet.connectivity()
    assert nets.net_of_pin(next(iter(sheet.components)), 1).name == "x"


def test_random_moves_keep_the_circuit() -> None:
    rng = random.Random(4)
    for _ in range(60):
        sheet = divider()
        sheet.place(S["capacitor"], P(180, 60))
        connect(sheet, P(100, 30), P(180, 30))
        connect(sheet, P(180, 90), P(100, 90))
        before = partition(sheet)
        for _ in range(4):
            names = rng.sample(["V1", "R1", "R2", "C1"], rng.randint(1, 3))
            parts = [part for name in names if (part := sheet.find_component(name))]
            delta = P(rng.randrange(-3, 4) * 10, rng.randrange(-3, 4) * 10)
            others = [c.bounds() for c in sheet.components.values() if c not in parts]
            landed = [part.bounds() for part in parts]
            if any(o.intersects(type(o)(b.left + delta.x - 10, b.top + delta.y - 10, b.right + delta.x + 10,
                                        b.bottom + delta.y + 10)) for o in others for b in landed):  # fmt: skip
                continue
            wires = [w for w in sheet.wires.values()]
            pins = [at + delta for part in parts for _, at in part.pin_positions()]
            if any(w.contains(pin) for w in wires for pin in pins):
                continue  # dropping a pin on a wire is a deliberate connection
            if move_items(sheet, [part.id for part in parts], delta):
                assert partition(sheet) == before


def test_rotate_and_flip() -> None:
    sheet = Schematic()
    part = sheet.place(S["npn"], P(50, 50))
    rotate_items(sheet, [part.id])
    assert part.orientation == Orientation(Rotation.R90) and part.position == P(50, 50)
    flip_items(sheet, [part.id])
    assert part.orientation == Orientation(Rotation.R270, True)
    group = divider()
    before = partition(group)
    everything = [*group.components, *group.wires, *group.labels]
    for _ in range(4):
        rotate_items(group, everything)
        assert partition(group) == before
    flip_items(group, everything)
    assert partition(group) == before


def test_part_dropped_on_a_wire_is_inserted() -> None:
    sheet = Schematic()
    sheet.add_wire(P(0, 0), P(200, 0))
    part = Component.create(S["resistor"], "R1", P(100, 0), Orientation(Rotation.R90))
    place_component(sheet, part)
    assert sorted((w.start, w.end) for w in sheet.wires.values()) == [(P(0, 0), P(70, 0)), (P(130, 0), P(200, 0))]


def test_delete_heals_wires() -> None:
    sheet = Schematic()
    sheet.add_wire(P(0, 0), P(50, 0))
    sheet.add_wire(P(50, 0), P(100, 0))
    branch = sheet.add_wire(P(50, 0), P(50, 50))
    delete_items(sheet, [branch.id])
    assert len(sheet.wires) == 1


def test_copy_and_paste() -> None:
    sheet = divider()
    ids = [*sheet.components, *sheet.wires, *sheet.labels]
    data = copy_items(sheet, ids)
    new = paste_items(sheet, data, P(300, 0))
    assert len(new) == len(ids) and not set(new) & set(ids)
    assert {c.reference for c in sheet.components.values()} >= {"R1", "R2", "R3", "R4", "V1", "V2"}
    old_bounds, new_bounds = items_bounds(sheet, ids), items_bounds(sheet, new)
    assert old_bounds and new_bounds and new_bounds.left == old_bounds.left + 300
    assert items_bounds(sheet, []) is None


# -- probing ------------------------------------------------------------------------- #


def test_wire_current_uses_the_known_side() -> None:
    sheet = divider()
    probe = ProbeMap(sheet, NetlistGenerator(sheet).generate())
    top = next(w for w in sheet.wires.values() if w.start.y == w.end.y == -30)
    found = probe.wire_current(top.id, P(40, -33))
    assert found == ((("@r1[i]", 1),), P(100, 0))
    bottom = next(w for w in sheet.wires.values() if w.start.y == w.end.y == 90)
    found = probe.wire_current(bottom.id, P(50, 90))
    assert found == ((("@r2[i]", -1),), P(100, 0))  # the other side has the ground symbol
    assert probe.net_name_at(P(100, 30)) == "out"
    assert probe.saved_vectors == ("@r1[i]", "@r2[i]")
    sheet.add_wire_path([P(0, -30), P(0, -60), P(100, -60), P(100, -30)])
    probe = ProbeMap(sheet, NetlistGenerator(sheet).generate())
    assert probe.wire_current(top.id, P(40, -30)) is None, "ambiguous in a loop"


def test_unknown_currents_are_not_guessed() -> None:
    sheet = Schematic()
    for index, value in enumerate(("LIBMOS", "BSIM", "PWR", "PDEF")):
        sheet.place(S["nmos"], P(100 * index, 0), value=value)
    sheet.add_text(".model BSIM NMOS(LEVEL=8\n.model PWR VDMOS(vto=2)\n.model PDEF PMOS\n+ (level=1)")
    probe = ProbeMap(sheet, NetlistGenerator(sheet).generate())
    lib, bsim, power, pmos = (part.id for part in sheet.components.values())
    assert probe.pin_current(lib, 1) is None
    assert probe.pin_current(bsim, 1) == (("@m2[id]", 1),) and probe.pin_current(bsim, 3) is None
    assert probe.pin_current(power, 1) == (("@m3[id]", 1),)
    assert probe.pin_current(pmos, 3) == (("@m4[is]", -1), ("@m4[ib]", -1))


@pytest.mark.ngspice
def test_pin_currents_obey_kirchhoff() -> None:
    """The currents into the pins of every net must add up to zero."""
    try:
        session = NgspiceSession()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    sheet = Schematic()

    def place(symbol: str, value: str | None, *nets: str) -> None:
        part = sheet.place(S[symbol], P(200 * len(sheet.components), 0), value=value)
        for (_, position), net in zip(part.pin_positions(), nets, strict=True):
            sheet.add_label(net, position)

    supplies = {"vp": "DC 5", "vn": "DC -5", "g": "SIN(2 0.5 1k)"}
    for net, value in supplies.items():
        place("voltage", value, net, "0")
    cases = [
        ("resistor", None, "*0"), ("capacitor", None, "*0"), ("inductor", None, "*0"), ("diode", None, "*0"),
        ("zener", None, "0*"), ("current", "DC 1m", "*0"), ("bvoltage", "V=2*V(g)", "*0"),
        ("bcurrent", "I=1m*V(g)", "*0"), ("vcvs", "3", "*0g0"), ("vccs", "1m", "*0g0"), ("cccs", "V3 2", "*0"),
        ("ccvs", "V3 1k", "*0"), ("npn", None, "*b0"), ("njf", None, "*00"), ("nmos", None, "*g0"),
        ("nmos4", None, "*g00"), ("pnp", None, "*c0"), ("pjf", None, "*00"), ("pmos", None, "*n0"),
        ("pmos4", None, "*n00"),
    ]  # fmt: skip
    names = {"b": "bn", "c": "bp", "n": "vn"}
    for index, (symbol, value, pins) in enumerate(cases):
        place(symbol, value, *(f"o{index}" if pin == "*" else names.get(pin, pin) for pin in pins))
        place("resistor", "1k", "vn" if symbol.startswith("p") else "vp", f"o{index}")
    place("resistor", "100k", "vp", "bn")
    place("resistor", "100k", "vn", "bp")
    sheet.add_text(".tran 1u 200u")
    netlist = NetlistGenerator(sheet).generate()
    nets = sheet.connectivity()
    probe = ProbeMap(sheet, netlist, nets)
    session.load(netlist.lines)
    session.run(RunOptions(save=probe.saved_vectors))
    assert session.wait(10) is SimulationState.FINISHED, session.errors
    plot = session.plots[0]
    assert len(plot) > 10
    checked = 0
    for net in nets.nets:
        if net.is_ground:
            continue
        parts = []
        for ref in net.pins:
            terms = probe.pin_current(*ref)
            assert terms is not None
            parts.append(evaluate(terms, lambda name: float(plot.read(name)[-1])))
        assert sum(parts) == pytest.approx(0, abs=1e-8 + 2e-3 * max(map(abs, parts))), (net.name, parts)
        checked += any(abs(part) > 1e-5 for part in parts)
    assert checked > 15
    session.close()


# -- live edits --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("reference", "old", "new", "expected"),
    [
        ("R1", "1k", "2.2k", [Alteration("R1", 2200.0)]),
        ("R1", "1k", "1k", []),
        ("R1", "1k", "{x}", None),
        ("R1", "1k", "1k tc1=1", None),
        ("V1", "DC 5", "dc 6", [Alteration("V1", 6.0)]),
        ("V1", "5", "7", [Alteration("V1", 7.0)]),
        ("V1", "SIN(0 1 1k)", "SIN(0 2 5k)", [Alteration("V1", (0.0, 2.0, 5000.0), "sin", origin=(0.0, 1.0, 1000.0))]),
        ("V1", "DC 1 SIN(0 1 1k)", "DC 2 AC 1 SIN(0 1 1k)", [Alteration("V1", (0.0, 1.0, 1000.0), "sin", origin=(0.0, 1.0, 1000.0))]),
        ("V1", "SIN(0 1 1k)", "SIN(0 2 5k 0)", None),
        ("V1", "SIN(0 1 1k)", "PULSE(0 2 5k)", None),
        ("V1", "SIN(0 1 1k)", "5", None),
        ("V1", "SIN(0 1 {f})", "SIN(0 2 {f})", None),
    ],
)
def test_live_changes(reference: str, old: str, new: str, expected: list[Alteration] | None) -> None:
    sheet = divider()
    part = sheet.find_component(reference)
    assert part is not None
    part.value = old
    before = NetlistGenerator(sheet).generate()
    part.value = new
    assert live_changes(before, NetlistGenerator(sheet).generate()) == expected


def test_structural_edits_are_not_live() -> None:
    sheet = divider()
    before = NetlistGenerator(sheet).generate()
    sheet.place(S["resistor"], P(300, 0))
    assert live_changes(before, NetlistGenerator(sheet).generate()) is None
    other = divider()
    other.add_label("renamed", P(0, -30))
    assert live_changes(before, NetlistGenerator(other).generate()) is None
