"""Tests of the electrical check, the corrections, the explanations and the convergence doctor."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from core.advisor import TOPICS, explain, implausible
from core.doctor import GEAR, Pace, is_convergence_problem, smooth, treatments
from core.engine.bindings import NgspiceError, load_library
from core.engine.session import NgspiceSession, SessionListener, SimulationState
from core.erc import check
from core.fixes import apply_fix
from core.models import (
    Component,
    Diagnostic,
    Fix,
    FixKind,
    ModelError,
    Netlist,
    NetlistGenerator,
    PinRef,
    Point,
    PortDirection,
    Project,
    Schematic,
    Severity,
    SymbolKind,
    TextKind,
)
from core.symbols import BUILTIN_SYMBOLS as S
from core.symbols import LOGIC_SYMBOLS, make_box_symbol
from tests.conftest import RunNgspice

Part = tuple[str, str, str]
"""Symbol, nets of the pins in order, and value; ``-`` leaves a pin open."""


def place(sheet: Schematic, symbol: str, nets: str, value: str = "") -> Component:
    """Place a part and name the nets at its pins."""
    at = Point(200 * (len(sheet.components) % 6), 200 * (len(sheet.components) // 6))
    component = sheet.place((S | LOGIC_SYMBOLS)[symbol], at, value=value or None)
    for pin, net in zip(component.symbol.ordered_pins, nets.split()):
        if net != "-":
            sheet.add_label(net, component.pin_position(pin.number))
    return component


def draw(*parts: Part, directive: str = "") -> Schematic:
    sheet = Schematic("Main")
    for part in parts:
        place(sheet, *part)
    if directive:
        sheet.add_text(directive)
    return sheet


def problems(source: Schematic | Project) -> list[Diagnostic]:
    project = source if isinstance(source, Project) else Project.single(source)
    netlist = NetlistGenerator(project).generate()
    return [item for item in (*netlist.diagnostics, *check(project, netlist)) if item.severity is not Severity.INFO]


# -- electrical check -------------------------------------------------------------- #

SUPPLY: Part = ("voltage", "a 0", "5")
LOAD: Part = ("resistor", "a 0", "1k")


@pytest.mark.parametrize(
    ("parts", "severity", "topic", "words"),
    [
        ([SUPPLY, ("voltage", "a 0", "3")], "error", "loop", "V1 and V2 are connected in parallel"),
        ([SUPPLY, ("voltage", "a b", "1"), ("voltage", "b 0", "1"), LOAD], "error", "loop", "form a loop"),
        ([("voltage", "0 0", "5"), LOAD], "error", "loop", "both ends of V1"),
        ([SUPPLY, ("inductor", "a 0", "1m")], "warning", "loop", "V1 and L1"),
        ([SUPPLY, ("bvoltage", "a 0", "V=2")], "error", "loop", "parallel"),
        ([SUPPLY, ("capacitor", "a b", "1n"), ("capacitor", "b 0", "1n")], "warning", "floating", "net b has no path"),
        ([SUPPLY, ("nmos", "a g 0", ""), ("capacitor", "g 0", "1n")], "warning", "floating", "net g"),
        ([SUPPLY, LOAD, ("resistor", "b c", "1k"), ("resistor", "b c", "1k")], "warning", "floating", "part of the circuit"),
        ([SUPPLY, LOAD, ("current", "0 b", "1m"), ("capacitor", "b 0", "1n")], "warning", "floating", "I1 has nowhere to go"),
        ([SUPPLY, LOAD, ("current", "0 b", "1m"), ("current", "b 0", "2m")], "error", "current", "I1 and I2"),
        ([SUPPLY, ("resistor", "a 0", "abc")], "error", "value", "'abc' is neither a number nor a parameter"),
        ([SUPPLY, ("resistor", "a 0", "-5")], "warning", "value", "negative"),
        ([SUPPLY, ("resistor", "a 0", "0")], "warning", "value", "0 ohms"),
        ([SUPPLY, ("resistor", "a 0", "1M")], "warning", "value", "milliohms"),
        ([SUPPLY, LOAD, ("logic_inverter", "a q p 0", "INV"), ("logic_inverter", "a q p 0", "INV"), ("voltage", "p 0", "5")],
         "warning", "outputs", "the outputs of U1 and U2"),
        ([SUPPLY, LOAD, ("logic_inverter", "a q p 0", "INV"), ("logic_inverter", "a r p 0", "INV")], "warning", "supply", "U1 and U2"),
        ([("voltage", "a b", "5"), ("resistor", "a b", "1k")], "error", "ground", "no ground"),
        ([SUPPLY, LOAD, ("resistor", "a -", "1k")], "warning", "unconnected", "pin '2' is not connected"),
    ],
)  # fmt: skip
def test_mistakes_are_found(parts: list[Part], severity: str, topic: str, words: str) -> None:
    (found,) = problems(draw(*parts))
    assert (found.severity.value, found.topic) == (severity, topic)
    assert words in found.message and topic in TOPICS
    assert found.component_id is not None or topic == "ground"


@pytest.mark.parametrize(
    "parts",
    [
        [SUPPLY, LOAD],
        [SUPPLY, ("capacitor", "a b", "1n"), ("resistor", "b 0", "1k")],
        [SUPPLY, ("resistor", "a 0", "{2*3}"), ("resistor", "a 0", "4k7"), ("resistor", "a 0", "9/3"), ("resistor", "a 0", "load")],
        [SUPPLY, ("resistor", "a b", "1k"), ("npn", "a b 0", ""), ("diode", "b 0", "")],
        [("current", "0 a", "1m"), ("resistor", "a 0", "1k"), ("inductor", "a 0", "1m")],
        [SUPPLY, LOAD, ("vcvs", "b 0 a 0", "2"), ("resistor", "b 0", "1k"), ("vccs", "c 0 c 0", "1m")],
        [SUPPLY, ("nmos_heated", "a a 0 j c", ""), ("heat_sink", "c", "")],
        [("function_generator", "a 0", ""), ("oscilloscope2", "a b", ""), ("potentiometer", "a 0 b", "10k")],
    ],
)  # fmt: skip
def test_sound_circuits_pass(parts: list[Part]) -> None:
    assert problems(draw(*parts, directive=".param load=5")) == []


def test_other_ways_to_be_sound() -> None:
    sheet = draw(SUPPLY, ("voltage", "a 0", "5"), ("inductor", "a 0", "1m"))
    for reference in ("V2", "L1"):
        component = sheet.find_component(reference)
        assert component is not None
        component.params["Rser"] = "1m"
    assert problems(sheet) == []
    sheet = draw(SUPPLY, ("resistor", "a 0", "unknown"), directive='.include "missing.lib"')
    assert all("neither" not in item.message for item in problems(sheet))  # it may be in the file
    sheet = draw(SUPPLY, ("capacitor", "a b", "1n"), directive="R9 b 0 1meg")
    assert [item.topic for item in problems(sheet)] == []


def test_child_sheets_are_checked() -> None:
    child = draw(("resistor", "in x", "1k"), ("capacitor", "x y", "1n"), ("capacitor", "y in", "1n"))
    child.name = "Child"
    child.add_label("in", Point(0, -100), PortDirection.INPUT)
    child.add_wire(Point(0, -100), Point(0, -30))
    root = draw(SUPPLY)
    box = make_box_symbol("Child", ["in"], kind=SymbolKind.BLOCK)
    block = root.place(box, Point(400, 0))
    block.sheet = "Child"
    root.add_label("a", block.pin_position(1))
    (found,) = problems(Project({"Main": root, "Child": child}, "Main"))
    assert found.sheet == "Child" and found.nets == ("y",)
    assert found.component_id in child.components


# -- corrections --------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "parts",
    [
        [SUPPLY, ("voltage", "a 0", "3")],
        [SUPPLY, ("inductor", "a 0", "1m")],
        [SUPPLY, ("capacitor", "a b", "1n"), ("capacitor", "b 0", "1n")],
        [SUPPLY, LOAD, ("current", "0 b", "1m"), ("current", "b 0", "2m")],
        [SUPPLY, ("resistor", "a 0", "0")],
        [SUPPLY, ("resistor", "a 0", "1M")],
        [("voltage", "a b", "5"), ("resistor", "a b", "1k")],
        [SUPPLY, LOAD, ("resistor", "a -", "1k")],
    ],
)  # fmt: skip
def test_corrections_solve_the_problem(parts: list[Part], run_ngspice: RunNgspice) -> None:
    sheet = draw(*parts)
    (found,) = problems(sheet)
    (fix,) = found.fixes
    apply_fix(sheet, fix)
    assert [item for item in problems(sheet) if item.topic] == []
    assert run_ngspice(NetlistGenerator(sheet).generate(), "v(a)")["v(a)"] == pytest.approx(5, rel=1e-3)


def test_correction_of_a_missing_part() -> None:
    with pytest.raises(ModelError, match="no longer"):
        apply_fix(Schematic("Main"), Fix(FixKind.VALUE, "", component_id="gone"))


def test_a_directive_is_written_below_the_circuit() -> None:
    sheet = draw(SUPPLY)
    apply_fix(sheet, Fix(FixKind.DIRECTIVE, "", text=GEAR))
    (text,) = sheet.texts.values()
    assert text.text == GEAR and text.kind is TextKind.DIRECTIVE and text.position.y > 30


# -- explanations ---------------------------------------------------------------------- #

NETLIST = Netlist("t", pin_nets={PinRef("c1", 1): "Out", PinRef("c1", 2): "0"}, element_names={"c1": "D1", "u8": "X_U8", "v1": "V1"})


@pytest.mark.parametrize(
    ("text", "topic", "component", "nets"),
    [
        ("Warning: singular matrix:  check node v1#branch", "singular", "v1", ()),
        ("Warning: singular matrix:  check node out", "singular", None, ("Out",)),
        ("Warning: singular matrix:  check nodes v.x_u8.vlp#branch and v.x_u8.vln#branch", "singular", "u8", ()),
        ('doAnalyses: TRAN:  Timestep too small; initial timepoint: trouble with node "out"', "start", None, ("Out",)),
        ('doAnalyses: TRAN:  Timestep too small; time = 1.01e-10, timestep = 1.0e-55: trouble with node "v1#branch"', "timestep", "v1", ()),
        ("Error on line 3 or its substitute:\nd1 a 0 xx\ncould not find a valid modelname", "model", "c1", ()),
        ("Error: unknown subckt: x_u8 a 0 foo\nin line no. 3 from file circbyline", "model", "u8", ()),
        ('Too many parameters for subcircuit type "foo" (instance: xx_u8)', "pins", "u8", ()),
        ("Undefined parameter [foo]\nCannot compute substitute", "parameter", None, ()),
        ("Error on line 4 or its substitute:\n.foo 3\nunimplemented dot command '.foo'", "directive", None, ()),
        ("Error on line 4 or its substitute:\nv1 a 0 2k\ndevice already exists, bail out", "duplicate", "v1", ()),
        ("Error on line 4 or its substitute:\n.tran 1m\nTSTOP is invalid, must be greater than zero.", "directive", None, ()),
        ("Error: The operating point could not be simulated successfully.", "start", None, ()),
    ],
)  # fmt: skip
def test_messages_are_explained(text: str, topic: str, component: str | None, nets: tuple[str, ...]) -> None:
    found = explain(f"Circuit: t\n{text}\nNote: more", NETLIST)
    assert found is not None
    assert (found.topic, found.component_id, found.nets) == (topic, component, nets)
    assert "Error" not in found.message and topic in TOPICS


def test_explanations_use_the_names_of_the_drawing() -> None:
    found = explain("Error: unknown subckt: x_u8 a 0 foo", NETLIST)
    assert found is not None and found.message == "U8: there is no subcircuit called foo"
    found = explain("Warning: singular matrix:  check node out", NETLIST)
    assert found is not None and "the voltage of Out" in found.message


def test_what_is_not_known_is_not_explained() -> None:
    assert explain("Circuit: t\nNo. of Data Rows : 5", NETLIST) is None


def test_implausible_results() -> None:
    assert implausible({"out": 12, "v1#branch": -400}, NETLIST) is None
    found = implausible({"out": 12, "v1#branch": -9e69}, NETLIST)
    assert found is not None and found.component_id == "v1" and "-9e+69 A" in found.message
    found = implausible({"out": 9e10}, NETLIST)
    assert found is not None and found.nets == ("Out",)
    assert implausible({}, NETLIST) is None


# -- convergence doctor ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("V(a)*2", "V(a)*2"), ("time>1u ? 1 : 0", "time>1u ? 1 : 0"), ("V(a)*(time>1u)", "V(a)*(time>1u)"),
        ("V(a)>2", "(0.5+0.5*tanh(((V(a))-(2))/10m))"), ("V(a)<2", "(0.5+0.5*tanh(((2)-(V(a)))/10m))"),
        ("5*(I(V1)>1m)", "5*((0.5+0.5*tanh(((I(V1))-(1m))/10u)))"), ("5*u(V(a)-1)", "5*(0.5+0.5*tanh((V(a)-1)/10m))"),
        ("V(a)==2 ? 1 : 0", "V(a)==2 ? 1 : 0"),
    ],
)  # fmt: skip
def test_smoothing(formula: str, expected: str) -> None:
    assert smooth(formula) == expected


@pytest.mark.parametrize(
    "formula",
    ["V(a)>1 ? 5 : -5", "V(a)>1 ? V(b)>1 ? 1 : 2 : 3", "(V(a)>1) && (V(b)>1) ? 5 : 1", "V(a)>1 || V(b)>1 ? 5 : 1",
     "!(V(a)>1) ? 2 : 3", "max(V(a)>1 ? 1 : 0, V(b)>=1)", "3*u(V(a)-1)+(V(b)<=1)*2", "V(a)>(V(b)>1 ? 5 : -1) ? 1 : 0"],
)  # fmt: skip
def test_smoothing_keeps_the_levels(run_ngspice: RunNgspice, formula: str) -> None:
    """Away from the steps both formulas must give the same."""
    for a, b in ((0, 0), (0, 3), (3, 0), (3, 3)):
        netlist = Netlist("t", [f"V1 a 0 {a}", f"V2 b 0 {b}", f"B1 x 0 V={formula}", f"B2 y 0 V={smooth(formula)}"])
        result = run_ngspice(netlist, "v(x)", "v(y)")
        assert result["v(y)"] == pytest.approx(result["v(x)"], abs=1e-6), (a, b)


def test_order_of_treatments() -> None:
    deck = ["t", "B1 x 0 V=V(y)>1", "+ ? 1 : 0", "R1 x y 1k", ".tran 1n 1u", ".end"]
    found = treatments(deck)
    assert [item.directive.count(".option") for item in found] == [1, 2, 3, 0, 0]
    assert all(item.lines[0] == "t" and item.lines[-1] == ".end" for item in found)
    assert GEAR in found[0].lines and "tanh" in " ".join(found[3].lines) and ".tran 1n 1u uic" in found[4].lines
    at_start = treatments(deck, "Error: The operating point could not be simulated successfully.")
    assert len(at_start) == 4 and not any(GEAR in item.lines for item in at_start)
    assert len(treatments(["t", "R1 a 0 1", ".op", ".end"])) == 2


def test_only_convergence_is_treated() -> None:
    assert is_convergence_problem("doAnalyses: TRAN:  Timestep too small; initial timepoint")
    assert not is_convergence_problem("Error: unknown subckt: x1 a 0 foo")


@pytest.fixture
def session() -> Iterator[NgspiceSession]:
    try:
        session = NgspiceSession(load_library(), SessionListener())
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield session
    session.close()


def outcome(session: NgspiceSession, lines: tuple[str, ...] | list[str]) -> SimulationState:
    session.load(list(lines))
    session.run()
    return session.wait(20)


STUBBORN = {
    "own output": ["B1 x 0 V=V(x)>2 ? 0 : 5", "R1 x 0 1k", ".tran 10n 20u"],
    "window": ["V1 a 0 SIN(0 5 10k)", "B1 x 0 V=V(a)>(V(x)>2.5 ? -1 : 1) ? 0 : 5", "R1 x 0 1k", ".tran 10n 200u"],
    "latch": ["B1 q 0 V=5*(1-u(V(r)+V(n)-2.5))", "B2 n 0 V=5*(1-u(V(t)+V(q)-2.5))", "V1 r 0 PULSE(0 5 1u 1n 1n 1u 100u)",
              "V2 t 0 PULSE(0 5 5u 1n 1n 1u 100u)", ".tran 10n 10u"],
}  # fmt: skip


@pytest.mark.parametrize("name", STUBBORN)
def test_the_doctor_gets_stubborn_circuits_going(session: NgspiceSession, name: str) -> None:
    deck = ["t", *STUBBORN[name], ".end"]
    assert outcome(session, deck) is SimulationState.FAILED
    messages = "\n".join(session.errors)
    assert is_convergence_problem(messages)
    results = []
    for treatment in treatments(deck, messages):
        results.append(outcome(session, treatment.lines))
        if results[-1] is SimulationState.FINISHED:
            break
    assert results[-1] is SimulationState.FINISHED
    plot = session.plots[-1]
    times = plot.read("time")

    def value(node: str, time: float) -> float:
        return float(plot.read(node)[int((times < time).sum())])

    if name == "own output":
        assert value("x", 15e-6) == pytest.approx(2, abs=0.02)
    elif name == "window":  # between -1 V and +1 V it holds itself at the threshold
        assert value("x", 2e-6) == pytest.approx(2.5, abs=0.02) and value("x", 25e-6) == pytest.approx(0, abs=0.01)
        assert value("x", 50e-6) == pytest.approx(2.5, abs=0.02) and value("x", 75e-6) == pytest.approx(5, abs=0.01)
    else:
        assert value("q", 4e-6) == pytest.approx(0, abs=0.01) and value("q", 9e-6) == pytest.approx(5, abs=0.01)


def test_circuits_of_current_sources_are_refused(session: NgspiceSession) -> None:
    """ngspice 47 damages its memory with them, and crashes some circuits later."""
    for elements in (["I1 0 a 1m", "I2 a 0 2m"], ["B1 0 a I=1m"], ["X1 a s", ".subckt s a", "I1 0 a 1m", ".ends"]):
        with pytest.raises(NgspiceError, match="only current sources"):
            session.load(["t", *elements, ".op", ".end"])
    for elements in (["I1 0 a 1m", "R1 a 0 1k"], ["B1 a 0 V=1"], ["X1 a s", ".subckt s a", "R1 0 a 1m", ".ends"]):
        assert outcome(session, ["t", *elements, ".op", ".end"]) is SimulationState.FINISHED


def watch(speed: float, step: str = "10n", start: float = 0.0) -> bool:
    """Tell if a simulation of 100 us is taken for stuck; ``speed`` is in simulated seconds per second."""
    pace = Pace(["t", f".tran {step} 100u", ".end"])
    return any(pace.is_stuck(now / 2, start + speed * now / 2, 5000 * now) for now in range(1, 30))


def test_a_collapsed_time_step_is_noticed() -> None:
    assert watch(1e-8)  # 1 ps a step, and hours to go
    assert not watch(1e-5)  # will be done in 10 s
    assert not watch(1e-8, step="1p")  # slow because that is what was asked for
    assert not watch(1e-8, start=99.9e-6)  # nearly done
    assert not Pace(["t", ".op", ".end"]).is_stuck(100, 0, 5)
    pace = Pace(["t", ".tran 10n 100u", ".end"])
    for now in range(12):
        pace.pause()
        assert not pace.is_stuck(now, 1e-9 * now, 9000 * now)


# -- heat --------------------------------------------------------------------------------------- #


def test_a_resistor_heats_up(run_ngspice: RunNgspice) -> None:
    sheet = draw(SUPPLY, ("resistor_heated", "a 0 t", "100"))
    assert problems(sheet) == []
    result = run_ngspice(NetlistGenerator(sheet).generate(), "v(t)", "i(v1)")
    ohms = 100 * (1 + 4e-3 * (result["v(t)"] - 25))
    assert -result["i(v1)"] == pytest.approx(5 / ohms, rel=1e-3)
    assert result["v(t)"] == pytest.approx(25 + 50 * 25 / ohms, rel=1e-3)


@pytest.mark.parametrize(("symbol", "sign"), [("nmos_heated", 1), ("pmos_heated", -1)])
def test_a_mosfet_heats_up(run_ngspice: RunNgspice, symbol: str, sign: int) -> None:
    parts: list[Part] = [("voltage", "s 0", f"{sign * 20}"), ("voltage", "g 0", f"{sign * 10}"), ("resistor", "s d", "1"),
                         (symbol, "d g 0 j c", ""), ("heat_sink", "c", "5")]  # fmt: skip
    sheet = draw(*parts)
    assert problems(sheet) == []
    result = run_ngspice(NetlistGenerator(sheet).generate(), "v(d)", "v(j)", "v(c)", "i(v1)")
    power = abs(result["v(d)"] * result["i(v1)"])
    assert result["v(c)"] == pytest.approx(25 + 5 * power, rel=0.01)
    assert result["v(j)"] - result["v(c)"] == pytest.approx(power, rel=0.01)
    cold = run_ngspice(NetlistGenerator(draw(*parts[:4], ("voltage", "c 0", "25"))).generate(), "v(d)", "i(v1)")
    # The on-resistance is higher in the warm one.
    assert result["v(d)"] / result["i(v1)"] / (cold["v(d)"] / cold["i(v1)"]) > 1.1


# -- AC analysis without a signal ------------------------------------------------------ #


@pytest.mark.parametrize(
    ("value", "better"),
    [
        ("DC 5", "DC 5 AC 1"),
        ("SIN(0 1 1k)", "AC 1 SIN(0 1 1k)"),
        ("DC 2 PULSE(0 1 0 1n 1n 1u 2u)", "DC 2 AC 1 PULSE(0 1 0 1n 1n 1u 2u)"),
        ("DC 5 AC 0", "DC 5 AC 1"),
    ],
)
def test_ac_without_a_signal_is_told_and_corrected(value: str, better: str) -> None:
    sheet = draw(("voltage", "a 0", value), LOAD, directive=".ac dec 10 10 100k")
    (found,) = [item for item in problems(sheet) if item.topic == "stimulus"]
    assert found.severity is Severity.WARNING and "stimulus" in TOPICS
    apply_fix(sheet, found.fixes[0])
    assert next(part.value for part in sheet.components.values() if part.reference == "V1") == better
    assert not [item for item in problems(sheet) if item.topic == "stimulus"]


def test_ac_signal_is_only_missed_when_it_is_needed() -> None:
    def missed(*parts: Part, directive: str = ".ac dec 10 10 100k") -> list[Diagnostic]:
        return [item for item in problems(draw(*parts, directive=directive)) if item.topic == "stimulus"]

    assert not missed(("voltage", "a 0", "DC 5"), LOAD, directive=".tran 1u 1m")
    assert not missed(("voltage", "a 0", "AC"), LOAD) and not missed(("voltage", "a 0", "DC 0 ac {level}"), LOAD)
    assert not missed(("function_generator", "a 0", ""), LOAD)
    supply, signal = ("voltage", "p 0", "12"), ("voltage", "a 0", "SIN(0 1 1k)")
    (found,) = missed(supply, signal, LOAD, ("resistor", "p 0", "1k"))
    assert "V2" in found.fixes[0].title  # the supply is left alone
    (found,) = missed(supply, SUPPLY, LOAD, ("resistor", "p 0", "1k"))
    assert not found.fixes and "V1" in found.message and "V2" in found.message
