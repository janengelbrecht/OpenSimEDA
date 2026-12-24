"""A small circuit for each part, which shows what the part does.

They are made on the spot from the part itself, so there is one for every part
of the library. Each has an analysis, and names the curves that are worth seeing.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from core.models import Component, Point, Project, Schematic, SymbolKind, TextKind, new_id
from core.symbols import BUILTIN_SYMBOLS as S


@dataclass(frozen=True)
class TestCircuit:
    """A circuit to try a part in.

    Attributes:
        project: The drawing, with an analysis.
        traces: What to plot.
        about: What there is to see.
    """

    __test__ = False  # for pytest, which looks at the name

    project: Project
    traces: tuple[str, ...]
    about: str


class _Bench:
    """A sheet on which parts are connected by the names of their nets."""

    def __init__(self, part: Component) -> None:
        self.sheet = Schematic("Test circuit")
        self.part = copy.deepcopy(part)
        self.part.id = new_id()
        self.part.reference = self.sheet.next_reference(part.symbol.auto_reference_prefix)
        self.part.position, self.part.attributes = Point(300, 0), {}
        self.name = self.part.reference
        self._column = 0

    def connect(self, *nets: str) -> None:
        """Place the part itself."""
        self.sheet.add_component(self.part)
        self._name_pins(self.part, nets)

    def put(self, symbol: str, value: str, *nets: str, **params: str) -> Component:
        """Place another part, with a net for each pin."""
        right = self.part.bounds().right
        column, row = divmod(self._column, 3)
        self._column += 1
        x = -60 - 200 * column if column < 2 else right + 160 + 200 * (column - 2)
        part = self.sheet.place(S[symbol], Point(x, 140 * row), value=value or None)
        part.params.update(params)
        self._name_pins(part, nets)
        return part

    def _name_pins(self, part: Component, nets: Sequence[str]) -> None:
        for (_, at), net in zip(part.pin_positions(), nets, strict=True):
            if net == "0":
                self.sheet.place(S["ground"], at)
            elif net:
                self.sheet.add_label(net, at)

    def done(self, analysis: str, traces: str, about: str) -> TestCircuit:
        """Add the texts."""
        bounds = self.sheet.bounds()
        below = bounds.bottom + 60 if bounds is not None else 200
        self.sheet.add_text(about, Point(-160, below), TextKind.COMMENT)
        self.sheet.add_text(analysis, Point(-160, below + 30))
        return TestCircuit(Project.single(self.sheet), tuple(traces.split()), about)


_SINE = "SINE(0 1 1k)"
_STEP = "PULSE(0 1 0.1m 1u 1u 1m 2m)"


def _passive(b: _Bench, kind: str) -> TestCircuit:
    b.put("voltage", _STEP if kind != "R" else _SINE, "in", "0")
    b.part.value = b.part.value or {"R": "1k", "C": "100n", "L": "100m"}[kind]
    if kind == "R":
        b.connect("in", "out")
        b.put("resistor", "1k", "out", "0")
        return b.done(".tran 5u 3m", "V(in) V(out)", "Two resistors divide the voltage.")
    b.put("resistor", "1k", "in", "out")
    b.connect("out", "0")
    return b.done(".tran 2u 4m", "V(in) V(out)", "The answer to a step: the capacitor charges." if kind == "C"
                  else "The answer to a step: the voltage across the coil dies away as its current grows.")  # fmt: skip


def _diode(b: _Bench) -> TestCircuit:
    b.put("voltage", "DC 0", "a", "0")
    b.connect("a", "0")
    return b.done(".dc V1 -1 1 0.01", f"I({b.name})", "The current against the voltage.")


def _zener(b: _Bench) -> TestCircuit:
    b.put("voltage", "DC 0", "in", "0")
    b.put("resistor", "1k", "in", "out")
    b.connect("0", "out")
    return b.done(".dc V1 -5 60 0.1", "V(in) V(out)", "The output follows the input up to the Zener voltage, and then stays there.")


def _varicap(b: _Bench) -> TestCircuit:
    b.put("voltage", "PWL(0 0 1u 1 31u 31)", "k", "0")
    b.connect("0", "k")
    return b.done(".tran 20n 30u", "-I(V1)/1meg", "The voltage rises by 1 V each microsecond, so the curve is the capacitance in farads.")


def _led(b: _Bench) -> TestCircuit:
    b.put("voltage", "DC 5", "in", "0")
    b.put("resistor", "330", "in", "a")
    b.connect("a", "0")
    return b.done(".dc V1 0 9 0.05", f"I({b.name}) V(a)", "Press F6 to see it light up. The graph shows current and voltage.")


def _transistor(b: _Bench, sign: int, is_mos: bool, is_junction: bool) -> TestCircuit:
    minus = "" if sign > 0 else "-"
    b.put("voltage", "DC 0", "out", "0")
    pins = ["out", "in", "0", *["0"] * (len(b.part.symbol.pins) - 3)]
    if not is_mos and not is_junction:
        b.put("current", "DC 0", *(("0", "in") if sign > 0 else ("in", "0")))
        b.connect(*pins)
        return b.done(f".dc V1 0 {minus}5 {minus}0.05 I1 10u 50u 10u", "-I(V1)", "The collector current for base currents of 10 to 50 microamperes.")
    b.put("voltage", "DC 0", "in", "0")
    b.connect(*pins)
    if is_mos:
        return b.done(f".dc V1 0 {minus}10 {minus}0.1 V2 {minus}2 {minus}10 {minus}2", "-I(V1)", "The drain current for gate voltages of 2 to 10 V.")
    other = "-" if sign > 0 else ""
    return b.done(f".dc V1 0 {minus}10 {minus}0.1 V2 0 {other}3 {other}0.5", "-I(V1)", "The drain current for gate voltages of 0 to 3 V in reverse.")


def _amplifier(b: _Bench, supply: str) -> TestCircuit:
    b.put("voltage", "SINE(0 0.05 1k)", "in", "0")
    b.put("resistor", "1k", "in", "minus")
    b.put("voltage", f"DC {supply}", "vp", "0")
    b.put("voltage", f"DC -{supply}", "vn", "0")
    b.put("resistor", "10k", "minus", "out")
    b.put("resistor", "10k", "out", "0")
    nets = {"+": "0", "-": "minus", "V+": "vp", "V-": "vn", "OUT": "out"}
    b.connect(*(nets[pin.name] for pin in b.part.symbol.ordered_pins))
    return b.done(".tran 5u 3m", "V(in) V(out)", "An inverting amplifier: ten times as large, and upside down.")


_OUTPUT = re.compile(r"(?:\d?Y\d*|Q\w*|CO)$", re.IGNORECASE)
_HIGH = frozenset({"PRE", "CLR", "SRCLR", "G1", "CTL"})
_LOW = frozenset({"RST", "SET", "INH", "OE", "G2A", "G2B", "1G", "2G", "R01", "R02", "R91", "R92"})


def _net(pin: str) -> str:
    """Return a name for the net of a pin; one that begins with a digit would be taken for a number."""
    return f"n{pin}".lower() if pin[:1].isdigit() and pin != "0" else pin.lower()


def _logic(b: _Bench) -> TestCircuit:
    nets, inputs, outputs = [], [], []
    for pin in b.part.symbol.ordered_pins:
        name = pin.name.upper()
        nets.append({"VCC": "vcc", "GND": "0"}.get(name, name.lower()))
        if _OUTPUT.match(name) or (b.part.value.upper() == "CD4066" and name == "B"):
            outputs.append(name)
        elif name not in ("VCC", "GND"):
            inputs.append(name)
    chained = {"CKB": "qa"}  # the second half of the 74LS90 counts what the first has divided
    nets = [chained.get(net.upper(), _net(net)) for net in nets]
    inputs = sorted((name for name in inputs if name not in chained), key=lambda name: not name.endswith(("CLK", "CKA")))
    if "vcc" in nets:
        b.put("voltage", "DC 5", "vcc", "0")
    period = 2.0
    for name in inputs:
        if name in _HIGH or name in _LOW:
            value = "DC 5" if name in _HIGH else "DC 0"
        elif name == "RCLK":
            value = "PULSE(0 5 1.5u 10n 10n 1u 2u)"
        else:
            value = f"PULSE(0 5 {period / 2:g}u 10n 10n {period / 2:g}u {period:g}u)"
            period *= 2 if not name.endswith(("CLK", "CKA")) or name == "SRCLK" else 3
        b.put("voltage", value, _net(name), "0")
    b.connect(*nets)
    for name in outputs:
        b.put("resistor", "100k", _net(name), "0")
    shown = [*[name for name in inputs if name not in _HIGH | _LOW][:3], *outputs[:4]]
    return b.done(".tran 20n 40u", " ".join(f"V({_net(name)})" for name in shown), "The inputs change at different rates, so that all cases occur.")


def _digital(b: _Bench) -> TestCircuit:
    names = [pin.name.lower() for pin in b.part.symbol.ordered_pins]
    period = 2.0
    for name in names:
        if name in ("y", "q", "qn", "out"):
            continue
        value = "DC 0" if name in ("set", "rst") else f"PULSE(0 3.3 {period / 2:g}u 10n 10n {period / 2:g}u {period:g}u)"
        if name == "in" and b.part.symbol.name == "adc_bridge":
            value = "SINE(1.65 1.65 200k)"
        b.put("voltage", value, name, "0")
        period *= 3 if name == "clk" else 2
    b.connect(*names)
    outputs = [name for name in names if name in ("y", "q", "qn", "out")]
    for name in outputs:
        b.put("resistor", "100k", name, "0")
    shown = [name for name in names if name not in ("set", "rst")]
    return b.done(".tran 20n 20u", " ".join(f"V({name})" for name in shown), "The inputs change at different rates, so that all cases occur.")


def _operated(b: _Bench, kind: str) -> TestCircuit:
    b.put("voltage", "DC 9", "in", "0")
    if kind == "potentiometer":
        b.connect("in", "0", "out")
        b.put("resistor", "1meg", "out", "0")
        return b.done(".tran 10u 1m", "V(out)", "Press F6, and turn the knob with the mouse.")
    if kind == "changeover":
        b.connect("in", "0", "out")
    else:
        b.connect("in", "out")
    b.put("resistor", "1k" if kind != "fuse" else "1", "out", "0")
    text = "A current of 9 A flows, so the fuse blows." if kind == "fuse" else "Press F6, and click on it."
    return b.done(".tran 100u 2m" if kind != "fuse" else ".tran 1m 2", "V(out)", text)


def _display(b: _Bench) -> TestCircuit:
    is_common_anode = b.part.symbol.name.endswith("ca")
    b.put("voltage", "DC 5", "vcc", "0")
    names = list("abcdefg")
    lit = "abged"  # the figure 2
    for name in names:
        b.put("resistor", "330", ("0" if is_common_anode else "vcc") if name in lit else f"nc_{name}", name)
    b.connect(*names, "dp", "vcc" if is_common_anode else "0")
    return b.done(".tran 10u 1m", "V(a) V(f)", "Press F6. The figure 2 lights up.")


def _source(b: _Bench, name: str) -> TestCircuit:
    if name in ("voltage", "current"):
        b.part.value = f"DC 0 AC 1 {_SINE}" if name == "voltage" else "SINE(0 1m 1k)"
        b.connect("out", "0")
        b.put("resistor", "1k", "out", "0")
        return b.done(".tran 5u 3m", "V(out)", "A sine of 1 kHz. SINE, PULSE, PWL and others can be written as the value.")
    drive = b.put("voltage", _SINE, "in", "0")
    if name in ("cccs", "ccvs"):
        b.put("resistor", "1k", "in", "0")
    b.part.value = {
        "bvoltage": "V=V(in)*V(in)", "bcurrent": "I=V(in)*V(in)*1m", "vcvs": "2", "vccs": "2m", "cccs": f"{drive.reference} 2",
        "ccvs": f"{drive.reference} 2k",
    }[name]  # fmt: skip
    b.connect("out", "0", *(("in", "0") if len(b.part.symbol.pins) == 4 else ()))
    b.put("resistor", "1k", "out", "0")
    return b.done(".tran 5u 3m", "V(in) V(out)", "The output is worked out from the input.")


def _thermal(b: _Bench, name: str) -> TestCircuit:
    if name == "heat_sink":
        b.put("current", "DC 10", "0", "t")
        b.connect("t")
        return b.done(".tran 1 1000 uic", "V(t)", "A heat of 10 W, as a current of 10 A. The temperature is a voltage: 1 V per degree.")
    if name == "resistor_heated":
        b.put("voltage", "DC 10", "in", "0")
        b.part.value = "100"
        b.connect("in", "0", "t")
        return b.done(".tran 10m 100", "V(t) I(V1)", "The resistor gets warm, and V(t) is its temperature in degrees.")
    sign = "-" if name.startswith("p") else ""
    b.put("voltage", f"DC {sign}10", "supply", "0")
    b.put("resistor", "5", "supply", "d")
    b.put("voltage", f"DC {sign}5", "g", "0")
    b.put("heat_sink", "5", "tc")
    b.connect("d", "g", "0", "tj", "tc")
    return b.done(".tran 10m 100", "V(tj) V(tc)", "The temperatures of the chip and of the case, in degrees.")


def _instrument(b: _Bench, name: str) -> TestCircuit:
    b.part.position = Point(480, 0)
    if name in ("logic_analyzer", "logic_analyzer16", "word_generator", "word_generator16"):
        wide = name.endswith("16")
        lines = [f"d{number}" for number in range(16 if wide else 8)]
        if name.startswith("word"):
            b.connect(*lines, "clk")
            for net in lines[:2]:
                b.put("resistor", "10k", net, "0")
        else:
            b.put("word_generator16" if wide else "word_generator", "", *lines, "clk")
            b.connect(*lines)
            b.put("resistor", "10k", "d0", "0")
        return b.done(".tran 1u 4m", "V(d0) V(d1)", "Press F6 and double-click the instrument.")
    if name == "iv_analyzer":
        b.put("diode", "", "a", "0")
        b.connect("a", "0", "")
        return b.done(".op", "", "Double-click the instrument to see the curve of the diode.")
    if name == "logic_converter":
        b.put("nand", "", "a", "b", "y")
        b.put("resistor", "100k", "y", "0")
        b.connect("a", "b", *[""] * 6, "y")
        return b.done(".op", "", "Double-click the instrument, and let it make a table of the gate.")
    if name == "network_analyzer":
        b.put("inductor", "796n", "p1", "p2")
        b.put("capacitor", "318p", "p2", "0")
        b.connect("p1", "p2")
        return b.done(".op", "", "Double-click the instrument to see the S-parameters of the filter.")
    if name in ("fra", "fra_impedance"):
        if name == "fra_impedance":
            b.connect("out", "0")
            b.put("resistor", "100", "out", "0")
            b.put("capacitor", "1u", "out", "0")
        else:
            b.put("vcvs", "1000", "x", "0", "0", "fb")
            b.put("resistor", "100k", "x", "y")
            b.put("capacitor", "1u", "y", "0")
            b.put("vcvs", "1", "out", "0", "y", "0")
            b.connect("out", "fb")
        return b.done(".fra Tstop=2m", "", "Run it with F5: the frequency response is measured in time.")
    if name == "function_generator":
        b.connect("in", "0")
    else:
        b.put("function_generator", "", "in", "0")
    source = "a" if name == "wattmeter" else "in"
    b.put("resistor", "1k", source, "out")
    b.put("capacitor", "159.155n", "out", "0")
    nets = {
        "oscilloscope2": "in out", "oscilloscope4": "in out", "multimeter": "out 0", "bode_plotter": "in out", "distortion_analyzer": "out",
        "wattmeter": "in 0 in a", "frequency_counter": "in",
    }.get(name, "").split()  # fmt: skip
    if name != "function_generator":
        b.connect(*nets, *[""] * (len(b.part.symbol.pins) - len(nets)))
    return b.done(".tran 5u 5m", "V(in) V(out)", "Press F6 and double-click the instrument. The circuit is a low-pass filter for 1 kHz.")


_POLARITY: dict[str, tuple[int, bool, bool]] = {
    "npn": (1, False, False), "pnp": (-1, False, False), "njf": (1, False, True), "pjf": (-1, False, True), "nmos": (1, True, False),
    "nmos4": (1, True, False), "pmos": (-1, True, False), "pmos4": (-1, True, False),
}  # fmt: skip


def circuit_of_netlist(title: str, netlist: str, traces: tuple[str, ...]) -> TestCircuit:
    """Draw a netlist as a circuit to try; ``tol=`` on a line becomes the tolerance of the part."""
    from io_parsers.spice import parse_spice, to_project  # here, as the parsers build on this package

    tolerances = {line.split()[0].casefold(): line.partition(" tol=")[2] for line in netlist.splitlines() if " tol=" in line}
    plain = "\n".join(line.partition(" tol=")[0] for line in netlist.splitlines())
    project = to_project(parse_spice(f"{title}\n{plain}\n.end\n"), "Example").project
    for part in project.root_sheet.components.values():
        if tolerance := tolerances.get(part.reference.casefold()):
            part.attributes["tolerance"] = tolerance
    return TestCircuit(project, traces, title)


def circuit_for(part: Component, category: str = "", family: str = "") -> TestCircuit | None:
    """Return a circuit that shows a part at work, or None if nothing is known about it.

    Args:
        part: As it would be placed, with its value and models.
        category: Its category in the library.
        family: The symbol that a part of the library is based on, such as ``npn``.
    """
    symbol = part.symbol
    name, bench = family or symbol.name, _Bench(part)
    simple: dict[str, Callable[[_Bench], TestCircuit]] = {
        "diode": _diode, "schottky": _diode, "zener": _zener, "varicap": _varicap, "led": _led,
        "seven_segment": _display, "seven_segment_ca": _display,
    }  # fmt: skip
    if symbol.kind is SymbolKind.INSTRUMENT or name in ("fra", "fra_impedance"):
        return _instrument(bench, name)
    if symbol.kind is not SymbolKind.DEVICE:
        return None
    if name in ("resistor", "capacitor", "inductor"):
        return _passive(bench, symbol.prefix)
    if name in simple:
        return simple[name](bench)
    if name in _POLARITY:
        return _transistor(bench, *_POLARITY[name])
    if name == "opamp" or [pin.name for pin in symbol.ordered_pins] == ["+", "-", "V+", "V-", "OUT"]:
        return _amplifier(bench, "2.5" if "rail-to-rail" in category else "12")
    if name in ("voltage", "current", "bvoltage", "bcurrent", "vcvs", "vccs", "cccs", "ccvs"):
        return _source(bench, name)
    if symbol.category == "Digital":
        return _digital(bench)
    if symbol.category == "Thermal":
        return _thermal(bench, name)
    if name in ("switch", "button", "changeover", "potentiometer", "fuse"):
        return _operated(bench, name)
    if "logic" in category.casefold():
        return _logic(bench)
    return None
