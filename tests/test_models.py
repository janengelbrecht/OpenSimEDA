"""Unit tests for core.models."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from core.models import (
    Component,
    Diagnostic,
    Graphic,
    GraphicKind,
    NetlistError,
    NetlistGenerator,
    Orientation,
    Pin,
    PinRef,
    Point,
    PortDirection,
    Project,
    ProjectFormatError,
    Rect,
    Rotation,
    Schematic,
    SchematicError,
    Severity,
    SymbolDef,
    SymbolKind,
    TextKind,
    Wire,
    format_spice_value,
    parse_spice_value,
    sanitize_name,
)
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol

P = Point
S = BUILTIN_SYMBOLS


def divider() -> Schematic:
    """10 V over two 1k resistors, with the midpoint labelled ``out``.

    V1 stands at x=0, R1 and R2 are stacked at x=100.
    """
    sheet = Schematic("divider")
    sheet.place(S["voltage"], P(0, 0), value="DC 10")
    sheet.place(S["resistor"], P(100, 0))
    sheet.place(S["resistor"], P(100, 60))
    sheet.add_wire(P(0, -30), P(100, -30))
    sheet.add_wire_path([P(0, 30), P(0, 90), P(100, 90)])
    sheet.place(S["ground"], P(0, 90))
    sheet.add_label("out", P(100, 30))
    return sheet


def element_lines(source: Schematic | Project) -> list[str]:
    return NetlistGenerator(source).generate().body


def messages(diagnostics: list[Diagnostic]) -> str:
    return "\n".join(item.message for item in diagnostics)


# -- SPICE numbers ----------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", 1.0),
        ("-2.5", -2.5),
        (".5", 0.5),
        ("4.7k", 4.7e3),
        ("10Meg", 10e6),
        ("10MEGohm", 10e6),
        ("3M", 3e-3),
        ("100nF", 100e-9),
        ("1F", 1e-15),
        ("1mil", 25.4e-6),
        ("2.2\u00b5F", 2.2e-6),
        ("2.2\u03bcF", 2.2e-6),
        ("1e3", 1e3),
        ("1.5E-3k", 1.5),
        ("5V", 5.0),
        ("  7 ", 7.0),
        ("10k\u03a9", 10e3),
    ],
)
def test_parse_spice_value(text: str, expected: float) -> None:
    assert parse_spice_value(text) == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize("text", ["", "abc", "{R}", "4k7", "1 2", "1.2.3", "k"])
def test_parse_spice_value_rejects_non_numbers(text: str) -> None:
    with pytest.raises(ValueError):
        parse_spice_value(text)


@pytest.mark.parametrize("digits", [3, 6, 9])
def test_every_decade_is_written_right(digits: int) -> None:
    for power in range(-17, 16):
        for size in (1, 2, 5, 9.99):
            value = float(f"{size}e{power}")
            assert parse_spice_value(format_spice_value(value, digits)) == pytest.approx(value, rel=1e-9, abs=0)
            assert parse_spice_value(format_spice_value(-value, digits)) == pytest.approx(-value, rel=1e-9, abs=0)
    assert [format_spice_value(value) for value in (1e-6, 1e-12, 1e-3)] == ["1u", "1p", "1m"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (1, "1"),
        (999.9999999, "1k"),
        (4700, "4.7k"),
        (1e6, "1Meg"),
        (0.001, "1m"),
        (2.2e-6, "2.2u"),
        (-470, "-470"),
        (1e-15, "1f"),
        (1e-20, "1e-20"),
        (1e18, "1e+18"),
    ],
)
def test_format_spice_value(value: float, expected: str) -> None:
    assert format_spice_value(value) == expected


def test_spice_value_round_trip() -> None:
    rng = random.Random(1)
    for _ in range(2000):
        value = rng.choice((-1, 1)) * rng.uniform(1, 10) * 10 ** rng.randint(-18, 15)
        assert parse_spice_value(format_spice_value(value, 12)) == pytest.approx(value, rel=1e-11)


def test_format_rejects_non_finite() -> None:
    with pytest.raises(ValueError):
        format_spice_value(float("nan"))


# -- geometry ---------------------------------------------------------------- #


def test_point_arithmetic_and_snap() -> None:
    assert P(1, 2) + P(3, 4) - P(1, 1) == P(3, 5)
    assert P(14, 15).snapped() == P(10, 20)
    assert P(-14, -16).snapped() == P(-10, -20)
    assert P(7, 9).snapped(16) == P(0, 16)
    assert P(0, 0).manhattan(P(-3, 4)) == 7
    with pytest.raises(ValueError):
        P(0, 0).snapped(0)


def test_rect() -> None:
    rect = Rect.around([P(5, 9), P(-1, 2)])
    assert (rect.left, rect.top, rect.right, rect.bottom, rect.width, rect.height) == (-1, 2, 5, 9, 6, 7)
    assert rect.contains(P(5, 2)) and not rect.contains(P(6, 2))
    assert rect.intersects(Rect(5, 9, 20, 20)) and not rect.intersects(Rect(6, 9, 20, 20))
    assert rect.united(Rect(0, 0, 10, 3)) == Rect(-1, 0, 10, 9)
    assert rect.expanded(1) == Rect(-2, 1, 6, 10)
    with pytest.raises(ValueError):
        Rect.around([])


def test_rotation_is_clockwise_on_screen() -> None:
    up = P(0, -30)
    assert [Orientation(r).apply(up) for r in Rotation] == [P(0, -30), P(30, 0), P(0, 30), P(-30, 0)]


@pytest.mark.parametrize("rotation", list(Rotation))
@pytest.mark.parametrize("mirrored", [False, True])
def test_orientation_operations_act_on_screen(rotation: Rotation, mirrored: bool) -> None:
    before = Orientation(rotation, mirrored)
    local = P(3, 7)
    seen = before.apply(local)
    assert before.rotated().apply(local) == P(-seen.y, seen.x)
    assert before.rotated(4) == before
    assert before.flipped_horizontally().apply(local) == P(-seen.x, seen.y)
    assert before.flipped_vertically().apply(local) == P(seen.x, -seen.y)


def test_wire_contains_exactly() -> None:
    wire = Wire(P(0, 0), P(30, 10))
    assert wire.contains(P(15, 5)) and wire.contains(P(30, 10))
    assert not wire.contains(P(15, 6)) and not wire.contains(P(60, 20))
    assert wire.has_interior(P(3, 1)) and not wire.has_interior(P(0, 0))
    assert wire.direction() == P(3, 1)


# -- symbols and components -------------------------------------------------- #


def test_symbol_validation() -> None:
    with pytest.raises(ValueError, match="duplicate pin"):
        SymbolDef("x", "R", (Pin(1, "a", P(0, 0)), Pin(1, "b", P(0, 10))))
    with pytest.raises(ValueError, match="single letter"):
        SymbolDef("x", "RR")
    with pytest.raises(ValueError, match="name"):
        SymbolDef("")
    with pytest.raises(ValueError, match="cannot be drawn"):
        Graphic(GraphicKind.ARC, (P(0, 0), P(1, 1)))
    with pytest.raises(KeyError):
        S["resistor"].pin(3)


def test_builtin_symbols_are_on_grid() -> None:
    for symbol in S.values():
        assert symbol.pins and symbol.graphics and symbol.description and symbol.category
        assert [pin.number for pin in symbol.ordered_pins] == list(range(1, len(symbol.pins) + 1))
        for pin in symbol.pins:
            assert pin.position == pin.position.snapped()


def test_component_pins_and_bounds_follow_orientation() -> None:
    part = Component.create(S["npn"], "Q1", P(100, 50), Orientation(Rotation.R90))
    assert part.pin_position(1) == P(130, 70)
    assert part.pin_position(2) == P(100, 30)
    assert part.bounds() == Rect(70, 30, 130, 70)


def test_created_components_do_not_share_params() -> None:
    symbol = SymbolDef("x", "R", default_params={"m": "1"})
    first, second = Component.create(symbol, "R1"), Component.create(symbol, "R2")
    first.params["m"] = "2"
    assert second.params == {"m": "1"} and symbol.default_params == {"m": "1"}


def test_box_symbol() -> None:
    box = make_box_symbol("amp", ["in+", "in-"], ["out"], pin_order=["out", "in+", "in-"])
    assert [pin.name for pin in box.ordered_pins] == ["out", "in+", "in-"]
    assert box.default_value == "amp"
    assert all(pin.position == pin.position.snapped() for pin in box.pins)
    with pytest.raises(ValueError):
        make_box_symbol("bad", ["a"], ["a"])


# -- schematic editing ------------------------------------------------------- #


def test_reference_numbering_and_uniqueness() -> None:
    sheet = Schematic()
    first = sheet.place(S["resistor"], P(0, 0))
    second = sheet.place(S["resistor"], P(50, 0))
    assert (first.reference, second.reference) == ("R1", "R2")
    with pytest.raises(SchematicError):
        sheet.place(S["resistor"], P(0, 0), reference="r1")
    with pytest.raises(SchematicError):
        sheet.rename_component(second.id, "R1")
    with pytest.raises(SchematicError):
        sheet.rename_component(second.id, " ")
    with pytest.raises(SchematicError):
        sheet.add_component(first)
    sheet.rename_component(second.id, "r2")
    sheet.remove(first.id)
    assert sheet.next_reference("R") == "R1"
    assert sheet.find_component("R2") is second


def test_remove_every_item_type() -> None:
    sheet = divider()
    sheet.add_text("hello", kind=TextKind.COMMENT)
    ids = [*sheet.components, *sheet.wires, *sheet.labels, *sheet.texts]
    for item_id in ids:
        sheet.remove(item_id)
    assert sheet.bounds() is None
    with pytest.raises(KeyError):
        sheet.remove(ids[0])


def test_invalid_wires_and_labels() -> None:
    sheet = Schematic()
    with pytest.raises(SchematicError):
        sheet.add_wire(P(0, 0), P(0, 0))
    with pytest.raises(SchematicError):
        sheet.add_label("  ", P(0, 0))
    assert len(sheet.add_wire_path([P(0, 0), P(0, 0), P(10, 0)])) == 1


def test_bounds() -> None:
    assert divider().bounds() == Rect(-20, -30, 108, 108)


# -- connectivity ------------------------------------------------------------ #


def test_divider_nets() -> None:
    sheet = divider()
    nets = sheet.connectivity()
    v1, r1, r2 = (sheet.find_component(name) for name in ("V1", "R1", "R2"))
    assert v1 and r1 and r2
    assert nets.net_of_pin(v1.id, 1) is nets.net_of_pin(r1.id, 1)
    assert nets.net_of_pin(r1.id, 2) is nets.net_of_pin(r2.id, 1)
    assert nets.net_of_pin(r1.id, 2).name == "out"
    assert nets.net_of_pin(v1.id, 2).is_ground and nets.net_of_pin(r2.id, 2).is_ground
    assert len(nets.nets) == 3
    assert nets.diagnostics == []


def test_crossing_wires_connect_only_at_an_end() -> None:
    sheet = Schematic()
    a = sheet.add_wire(P(0, 50), P(100, 50))
    b = sheet.add_wire(P(50, 0), P(50, 100))
    nets = sheet.connectivity()
    assert nets.net_of_wire(a.id) is not nets.net_of_wire(b.id)
    assert sheet.junctions() == set()

    c = sheet.add_wire(P(50, 50), P(90, 90))
    nets = sheet.connectivity()
    assert nets.net_of_wire(a.id) is nets.net_of_wire(b.id) is nets.net_of_wire(c.id)
    assert sheet.junctions() == {P(50, 50)}


def test_pin_and_label_connect_in_the_middle_of_a_wire() -> None:
    sheet = Schematic()
    wire = sheet.add_wire(P(-50, -30), P(50, -30))
    part = sheet.place(S["resistor"], P(0, 0))
    label = sheet.add_label("A", P(20, -30))
    nets = sheet.connectivity()
    assert nets.net_of_wire(wire.id) is nets.net_of_pin(part.id, 1) is nets.net_of_label(label.id)
    assert sheet.junctions() == {P(0, -30)}


def test_labels_join_nets_ignoring_case() -> None:
    sheet = Schematic()
    a = sheet.add_wire(P(0, 0), P(10, 0))
    b = sheet.add_wire(P(0, 50), P(10, 50))
    sheet.add_label("Bus", P(0, 0))
    sheet.add_label("BUS", P(0, 50))
    nets = sheet.connectivity()
    assert nets.net_of_wire(a.id) is nets.net_of_wire(b.id)
    assert nets.net_named("bus") is nets.net_of_wire(a.id)
    assert nets.diagnostics == []


@pytest.mark.parametrize("name", ["0", "gnd", "GND"])
def test_ground_labels(name: str) -> None:
    sheet = Schematic()
    wire = sheet.add_wire(P(0, 0), P(10, 0))
    sheet.add_label(name, P(0, 0))
    assert sheet.connectivity().net_of_wire(wire.id).is_ground


def test_net_name_conflicts_are_reported() -> None:
    sheet = Schematic()
    wire = sheet.add_wire(P(0, 0), P(10, 0))
    sheet.add_label("b", P(0, 0))
    sheet.add_label("a", P(10, 0))
    nets = sheet.connectivity()
    assert nets.net_of_wire(wire.id).name == "a"
    assert "also labelled 'b'" in messages(nets.diagnostics)


def test_illegal_net_names_stay_distinct() -> None:
    sheet = Schematic()
    a = sheet.add_wire(P(0, 0), P(10, 0))
    b = sheet.add_wire(P(0, 50), P(10, 50))
    sheet.add_label("a b", P(0, 0))
    sheet.add_label("a_b", P(0, 50))
    nets = sheet.connectivity()
    names = {nets.net_of_wire(a.id).name, nets.net_of_wire(b.id).name}
    assert names == {"a_b", "a_b_2"}
    assert sanitize_name("D[0]") == "D_0_"


def test_automatic_names_avoid_labels() -> None:
    sheet = Schematic()
    first = sheet.add_wire(P(0, 0), P(10, 0))
    second = sheet.add_wire(P(100, 0), P(110, 0))
    sheet.add_label("n001", P(100, 0))
    nets = sheet.connectivity()
    assert nets.net_of_wire(second.id).name == "n001"
    assert nets.net_of_wire(first.id).name == "N002"


def test_net_at_for_probing() -> None:
    nets = divider().connectivity()
    on_wire = nets.net_at(P(50, 90))
    assert on_wire is not None and on_wire.is_ground
    assert nets.net_at(P(50, 50)) is None


def test_junction_rules() -> None:
    sheet = Schematic()
    sheet.add_wire_path([P(0, 0), P(50, 0), P(50, 50)])
    assert sheet.junctions() == set()
    sheet.add_wire(P(50, 0), P(100, 0))
    assert sheet.junctions() == {P(50, 0)}
    overlapping = Schematic()
    overlapping.add_wire(P(0, 0), P(50, 0))
    overlapping.add_wire(P(20, 0), P(90, 0))
    assert overlapping.junctions() == set()


# -- wire normalization ------------------------------------------------------ #


def test_normalize_merges_collinear_wires() -> None:
    sheet = Schematic()
    first = sheet.add_wire(P(50, 0), P(0, 0))
    sheet.add_wire(P(50, 0), P(100, 0))
    sheet.add_wire(P(20, 0), P(70, 0))
    sheet.add_wire(P(200, 0), P(210, 0))
    sheet.normalize_wires()
    assert sorted((w.start, w.end) for w in sheet.wires.values()) == [
        (P(0, 0), P(100, 0)),
        (P(200, 0), P(210, 0)),
    ]
    assert first.id in sheet.wires


def test_normalize_keeps_four_way_connection() -> None:
    sheet = Schematic()
    for end in (P(-10, 0), P(10, 0), P(0, -10), P(0, 10)):
        sheet.add_wire(P(0, 0), end)
    sheet.normalize_wires()
    assert len(sheet.wires) == 3
    assert len(sheet.connectivity().nets) == 1
    assert sheet.junctions() == {P(0, 0)}


def test_normalize_preserves_connectivity_of_random_drawings() -> None:
    rng = random.Random(2)
    for _ in range(300):
        sheet = Schematic()
        for _ in range(12):
            start = P(rng.randrange(6), rng.randrange(6))
            length = rng.randint(1, 4)
            step = rng.choice([P(1, 0), P(0, 1), P(1, 1), P(-1, 1)])
            sheet.add_wire(start, P(start.x + step.x * length, start.y + step.y * length))
        ends = sorted({p for w in sheet.wires.values() for p in (w.start, w.end)})

        def partition() -> set[frozenset[Point]]:
            nets = sheet.connectivity()
            groups: dict[int, set[Point]] = {}
            for point in ends:
                groups.setdefault(id(nets.net_at(point)), set()).add(point)
            return {frozenset(group) for group in groups.values()}

        before, dots = partition(), sheet.junctions()
        sheet.normalize_wires()
        assert partition() == before
        assert sheet.junctions() == dots
        drawn = sorted((w.start, w.end) for w in sheet.wires.values())
        sheet.normalize_wires()
        assert sorted((w.start, w.end) for w in sheet.wires.values()) == drawn


# -- netlist ----------------------------------------------------------------- #


def test_divider_netlist() -> None:
    sheet = divider()
    sheet.add_text(".op\n.end")
    netlist = NetlistGenerator(sheet).generate()
    assert netlist.text == "divider\nV1 N001 0 DC 10\nR1 N001 out 1k\nR2 out 0 1k\n.op\n.end\n"
    assert netlist.diagnostics == []
    r1 = sheet.find_component("R1")
    assert r1 is not None
    assert netlist.pin_nets[PinRef(r1.id, 2)] == "out"
    assert netlist.element_names[r1.id] == "R1"


def test_reference_gets_its_spice_prefix() -> None:
    sheet = Schematic()
    diode = sheet.place(S["diode"], P(0, 0), reference="LED1")
    clash = sheet.place(S["diode"], P(50, 0), reference="D_LED1")
    netlist = NetlistGenerator(sheet).generate()
    assert netlist.element_names == {clash.id: "D_LED1", diode.id: "D_LED1_2"}


def test_params_flags_and_multiline_values() -> None:
    sheet = Schematic()
    part = sheet.place(S["capacitor"], P(0, 0), value="1\u00b5\nIC=2")
    part.params = {"m": "2", "OFF": ""}
    assert element_lines(sheet) == ["C1 NC_001 NC_002 1u IC=2 m=2 OFF"]


def test_disabled_and_graphic_parts_are_left_out() -> None:
    sheet = divider()
    r1 = sheet.find_component("R1")
    assert r1 is not None
    r1.enabled = False
    sheet.place(SymbolDef("frame", kind=SymbolKind.GRAPHIC), P(0, 0), reference="FRAME")
    sheet.place(SymbolDef("scope", kind=SymbolKind.INSTRUMENT), P(0, 0), reference="XSC1")
    assert [line.split()[0] for line in element_lines(sheet)] == ["V1", "R2"]


def test_mosfet_template_ties_bulk_to_source() -> None:
    sheet = Schematic()
    part = sheet.place(S["nmos"], P(0, 0))
    part.params = {"W": "10u"}
    for name, number in (("d", 1), ("g", 2), ("s", 3)):
        sheet.add_label(name, part.pin_position(number))
    assert element_lines(sheet)[0] == "M1 d g s s NMOS_DEFAULT W=10u"


def test_template_parameters_and_errors() -> None:
    pins = (Pin(1, "a", P(0, 0)), Pin(2, "b", P(0, 10)), Pin(3, "w", P(10, 0)))
    pot = SymbolDef(
        "pot",
        "R",
        pins,
        default_value="10k",
        default_params={"pos": "0.5"},
        spice_template="${ref}_a $n1 $n3 {$value*$p_pos}\n\n${ref}_b $n3 $n2 {$value*(1-$p_pos)}",
        reference_prefix="RV",
    )
    sheet = Schematic()
    part = sheet.place(pot, P(0, 0))
    part.params["pos"] = "0.2"
    assert element_lines(sheet) == ["RV1_a NC_001 NC_003 {10k*0.2}", "RV1_b NC_003 NC_002 {10k*(1-0.2)}"]
    bad = Schematic()
    bad.place(SymbolDef("bad", "R", pins, spice_template="$ref $nope"), P(0, 0))
    with pytest.raises(NetlistError, match="template"):
        element_lines(bad)


def test_builtin_model_is_added_only_when_needed() -> None:
    sheet = Schematic()
    sheet.place(S["diode"], P(0, 0))
    sheet.place(S["diode"], P(50, 0))
    assert sum(line.startswith(".model") for line in element_lines(sheet)) == 1
    sheet.add_text(".MODEL d_default D(IS=1n)")
    assert [line for line in element_lines(sheet) if line.lower().startswith(".model")] == [
        ".MODEL d_default D(IS=1n)"
    ]
    other = Schematic()
    other.place(S["diode"], P(0, 0), value="1N4148")
    assert not any(line.startswith(".model") for line in element_lines(other))


def test_diagnostics_locate_the_problem() -> None:
    sheet = Schematic()
    part = sheet.place(S["resistor"], P(0, 0), value="")
    found = NetlistGenerator(sheet).generate().diagnostics
    text = messages(found)
    assert "R1: no value given" in text
    assert "R1: pin '1' is not connected" in text
    assert any(d.severity is Severity.ERROR and "no ground" in d.message for d in found)
    assert any(d.component_id == part.id and d.position == P(0, -30) for d in found)


def test_netlist_errors() -> None:
    sheet = Schematic()
    sheet.place(S["resistor"], P(0, 0))
    sheet.place(S["resistor"], P(50, 0)).reference = "r1"
    with pytest.raises(NetlistError, match="more than once"):
        element_lines(sheet)
    no_prefix = Schematic()
    no_prefix.place(SymbolDef("odd"), P(0, 0))
    with pytest.raises(NetlistError, match="no SPICE prefix"):
        element_lines(no_prefix)
    for text, match in ((".subckt a b", "without .ends"), (".control\nrun", "without .endc")):
        broken = Schematic()
        broken.add_text(text)
        with pytest.raises(NetlistError, match=match):
            element_lines(broken)


def test_netlist_is_deterministic() -> None:
    project = Project.single(divider())
    copy = Project.from_dict(project.to_dict())
    assert NetlistGenerator(project).generate().text == NetlistGenerator(copy).generate().text


# -- hierarchy --------------------------------------------------------------- #


def attenuator_project() -> Project:
    """Two cascaded instances of a sheet that halves its unloaded input."""
    child = Schematic("half")
    child.place(S["resistor"], P(0, 0), value="1k")
    child.place(S["resistor"], P(0, 60), value="1k")
    child.place(S["ground"], P(0, 90))
    child.add_label("in", P(0, -30), PortDirection.INPUT)
    child.add_label("out", P(0, 30), PortDirection.OUTPUT)
    child.add_text(".tran 1u 1m\n+ 0 1u\n.param unused=1")

    top = Schematic("top")
    # The pin order differs from the port order on purpose.
    block = make_box_symbol("half", ["in"], ["out"], kind=SymbolKind.BLOCK, pin_order=["out", "in"])
    source = top.place(S["voltage"], P(0, 0), value="DC 10")
    top.add_label("a", source.pin_position(1))
    top.add_label("0", source.pin_position(2))
    for index, (left, right) in enumerate((("a", "b"), ("b", "c"))):
        part = top.place(block, P(200, 100 * index))
        part.sheet = "half"
        top.add_label(left, part.pin_position(2))
        top.add_label(right, part.pin_position(1))
    project = Project()
    project.add_sheet(top)
    project.add_sheet(child)
    return project


def test_hierarchical_netlist() -> None:
    netlist = NetlistGenerator(attenuator_project()).generate()
    assert netlist.body == [
        ".subckt half in out",
        "R1 in out 1k",
        "R2 out 0 1k",
        ".param unused=1",
        ".ends half",
        "V1 a 0 DC 10",
        "X_U1 a b half",
        "X_U2 b c half",
    ]
    assert "'half': .tran is ignored" in messages(netlist.diagnostics)


def test_hierarchy_errors() -> None:
    project = attenuator_project()
    block = project.root_sheet.find_component("U1")
    assert block is not None
    block.sheet = "missing"
    with pytest.raises(NetlistError, match="does not exist"):
        element_lines(project)
    block.sheet = "top"
    with pytest.raises(NetlistError, match="contains itself: top > top"):
        element_lines(project)

    project = attenuator_project()
    child = project.sheets["half"]
    port = next(label for label in child.labels.values() if label.name == "out")
    port.name = "other"
    with pytest.raises(NetlistError, match="no port 'out'"):
        element_lines(project)
    port.name = "out"
    child.add_wire(P(0, 30), P(0, 90))
    with pytest.raises(NetlistError, match="connected to ground"):
        element_lines(project)

    project = attenuator_project()
    project.sheets["half"].add_label("in2", P(0, -30), PortDirection.INPUT)
    with pytest.raises(NetlistError, match="shorted to another port"):
        element_lines(project)


def test_port_without_block_pin_is_left_open() -> None:
    project = attenuator_project()
    project.sheets["half"].add_label("spare", P(500, 0), PortDirection.INPUT)
    netlist = NetlistGenerator(project).generate()
    assert "X_U1 a b NC_X_U1_spare half" in netlist.body
    assert "port 'spare' has no pin" in messages(netlist.diagnostics)


# -- project files ----------------------------------------------------------- #


def test_project_file_round_trip(tmp_path: Path) -> None:
    project = attenuator_project()
    part = project.root_sheet.place(
        S["npn"], P(-100, 40), orientation=Orientation(Rotation.R270, True), value="2N\u00e6"
    )
    part.params["area"] = "2"
    part.attributes["tolerance"] = "5%"
    part.enabled = False
    project.root_sheet.add_text("note", P(1, 2), TextKind.COMMENT)
    path = tmp_path / "test.osim"
    project.save(path)
    loaded = Project.load(path)
    assert loaded == project
    assert [item.name for item in tmp_path.iterdir()] == ["test.osim"]


def test_different_symbols_with_the_same_name_survive() -> None:
    sheet = Schematic("s")
    sheet.place(SymbolDef("x", "R", description="one"), P(0, 0))
    sheet.place(SymbolDef("x", "R", description="two"), P(0, 0))
    assert Schematic.from_dict(sheet.to_dict()) == sheet


def test_failed_save_keeps_the_old_file(tmp_path: Path) -> None:
    path = tmp_path / "test.osim"
    project = Project.single(divider())
    project.save(path)
    before = path.read_bytes()
    part = next(iter(project.root_sheet.components.values()))
    part.attributes["bad"] = object()  # type: ignore[assignment]
    with pytest.raises(TypeError):
        project.save(path)
    assert path.read_bytes() == before


def test_malformed_projects_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.osim"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(ProjectFormatError, match="not valid JSON"):
        Project.load(path)
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ProjectFormatError, match="not an OpenSimEDA project"):
        Project.load(path)

    good = json.dumps(Project.single(divider()).to_dict())
    for old, new in (
        ('"version": 1', '"version": 99'),
        ('"rotation": 0', '"rotation": 45'),
        ('"start": [0, -30]', '"start": [0.5, -30]'),
        ('"symbol": "resistor"', '"symbol": "nope"'),
        ('"root": "divider"', '"root": "nope"'),
        ('"wires":', '"wire":'),
    ):
        assert old in good
        with pytest.raises(ProjectFormatError):
            Project.from_dict(json.loads(good.replace(old, new)))


def test_project_sheets() -> None:
    project = Project()
    with pytest.raises(Exception, match="no top-level sheet"):
        _ = project.root_sheet
    project.add_sheet(Schematic("a"))
    assert project.root_sheet.name == "a"
    with pytest.raises(SchematicError):
        project.add_sheet(Schematic("a"))
