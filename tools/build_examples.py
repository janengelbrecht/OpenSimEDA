"""Writes the example circuits in ``examples/``, each in every format that the program can write.

    python -m tools.build_examples

Each circuit has figures that follow from the theory of the circuit, not from
a simulation. ``tests/test_examples.py`` opens every file, simulates it and
compares with them.
"""

from __future__ import annotations

import math
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from core import editing
from core.code.blocks import make_component
from core.code.examples import TEMPLATES
from core.models import Component, Orientation, Point, PortDirection, Project, Rotation, Schematic, Severity, SymbolKind, TextKind
from core.symbols import BUILTIN_SYMBOLS as S
from core.symbols import make_box_symbol
from io_parsers.formats import FORMATS, export_file, import_file

FOLDER = Path(__file__).resolve().parent.parent / "examples"
FOLDERS = {
    "SPICE netlist": "spice",
    "LTspice schematic": "ltspice",
    "QSPICE schematic": "qspice",
    "KiCad schematic": "kicad",
    "Qucs-S schematic": "qucs-s",
    "Micro-Cap circuit": "micro-cap",
}
OWN = "opensimeda"
MULTISIM = "multisim"


@dataclass(frozen=True)
class Example:
    """A circuit, and what must come out of it: name of the figure, value, and relative tolerance."""

    name: str
    about: str
    netlist: str
    figures: dict[str, tuple[float, float]] = field(default_factory=dict)


_THERMAL = 1.380649e-23 * 300.15 / 1.602176634e-19
_NPN = ".model QN NPN(IS=1e-14 BF=200 VAF=100 CJE=8p CJC=4p TF=0.4n)"

EXAMPLES = (
    Example("01_rc_lowpass", "RC low-pass filter: the corner is at 1/(2 pi R C) = 1 kHz", """
V1 in 0 DC 0 AC 1
R1 in out 1k
C1 out 0 159.155n
.ac dec 50 10 100k
.meas ac corner WHEN vdb(out)=-3.0103
""", {"corner": (1000, 0.01)}),
    Example("02_rlc_resonance", "Series resonance at 1/(2 pi sqrt(L C)) = 5.03 kHz, where all of the voltage is across R", """
V1 in 0 DC 0 AC 1
L1 in mid 1m
C1 mid out 1u
R1 out 0 10
.ac dec 200 500 50k
.meas ac peak MAX vm(out)
.meas ac resonance WHEN vp(out)=0
""", {"peak": (1, 0.01), "resonance": (1 / (2 * math.pi * math.sqrt(1e-9)), 0.01)}),
    Example("03_bridge_rectifier", "Bridge rectifier with smoothing: the peak less two diodes, and a little ripple", """
V1 a b SINE(0 12 50)
D1 a out DR
D2 b out DR
D3 0 a DR
D4 0 b DR
C1 out 0 470u
R1 out 0 470
.model DR D(IS=1e-9 N=1.8 RS=0.05 CJO=50p)
.tran 50u 200m
.meas tran average AVG V(out) FROM=100m TO=200m
.meas tran ripple PP V(out) FROM=100m TO=200m
""", {"average": (10.2, 0.05), "ripple": (0.41, 0.25)}),
    Example("04_common_emitter", "Transistor amplifier: the gain is about Rc/Re = 4.7, less the loss in the transistor", f"""
VCC vcc 0 DC 12
V1 in 0 SINE(0 0.1 1k)
C1 in base 10u
R1 vcc base 47k
R2 base 0 10k
R3 vcc out 4.7k
R4 emitter 0 1k
Q1 out base emitter QN
{_NPN}
.tran 5u 5m
.meas tran swing PP V(out) FROM=2m TO=5m
""", {"swing": (0.2 * 4.7 / 1.02, 0.05)}),
    Example("05_inverting_amplifier", "Operational amplifier with a gain of -R2/R1 = -10", """
V1 in 0 SINE(0 0.1 1k)
R1 in minus 1k
R2 minus out 10k
X1 0 minus out OPA
.subckt OPA plus minus out
E1 a 0 plus minus 100k
R1 a b 1k
C1 b 0 1.6u
E2 out 0 b 0 1
.ends
.tran 5u 5m
.meas tran swing PP V(out) FROM=2m TO=5m
""", {"swing": (2, 0.02)}),
    Example("06_astable_multivibrator", "Two transistors that take turns: the period is about 2 ln(2) R C = 651 us", f"""
VCC vcc 0 DC 5
R1 vcc c1 1k
R2 vcc b2 47k
R3 vcc b1 47k
R4 vcc c2 1k
C1 c1 b2 10n
C2 c2 b1 10n
Q1 c1 b1 0 QN
Q2 c2 b2 0 QN
{_NPN}
.ic V(b1)=0 V(c1)=5
.options method=gear reltol=1e-4
.tran 1u 8m
.meas tran period TRIG V(b1) VAL=-1 RISE=4 TARG V(b1) VAL=-1 RISE=5
""", {"period": (651e-6, 0.12)}),
    Example("07_mosfet_switch", "Transistor as a switch: 12 V when off, and a few hundredths of a volt when on", """
VDD vdd 0 DC 12
VG gate 0 PULSE(0 10 10u 100n 100n 40u 100u)
R1 vdd drain 100
M1 drain gate 0 0 NSW
.model NSW NMOS(LEVEL=1 VTO=2 KP=0.5)
.tran 100n 300u
.meas tran off MAX V(drain)
.meas tran on FIND V(drain) AT=30u
""", {"off": (12, 0.01), "on": (12 / (1 + 100 * 0.5 * 8), 0.03)}),
    Example("08_diode_curve", "The current through a diode grows by a factor of ten for each 60 mV", """
V1 a 0 DC 0
D1 a 0 DX
.model DX D(IS=1e-14)
.dc V1 0.4 0.8 0.01
.meas dc current FIND I(V1) AT=0.7
""", {"current": (-1e-14 * math.exp(0.7 / _THERMAL), 0.02)}),
)  # fmt: skip


def _wire(sheet: Schematic, *points: tuple[int, int]) -> None:
    editing.draw_wire(sheet, [Point(x, y) for x, y in points])


def _lamp() -> Project:
    sheet = Schematic("Lamp with switch")
    sheet.place(S["voltage"], Point(0, 100), reference="V1", value="DC 9")
    sheet.place(S["switch"], Point(100, 0), orientation=Orientation(Rotation.R90), reference="S1").params["closed"] = "1"
    sheet.place(S["resistor"], Point(200, 60), reference="R1", value="470")
    sheet.place(S["led"], Point(200, 140), reference="LED1")
    ground = sheet.place(S["ground"], Point(0, 200))
    parts = {part.reference: part for part in sheet.components.values()}
    source, switch, resistor, led = (parts[name] for name in ("V1", "S1", "R1", "LED1"))
    left, right = sorted(at for _, at in switch.pin_positions())
    editing.connect(sheet, source.pin_position(1), left)
    editing.connect(sheet, right, resistor.pin_position(1))
    editing.connect(sheet, resistor.pin_position(2), led.pin_position(1))
    editing.connect(sheet, led.pin_position(2), ground.pin_position(1))
    editing.connect(sheet, source.pin_position(2), ground.pin_position(1))
    sheet.add_label("lamp", led.pin_position(1))
    sheet.add_text("Press F6 and click the switch: the lamp follows.", Point(-40, -70), TextKind.COMMENT)
    sheet.add_text(".tran 10u 10m\n.meas tran current FIND I(R1) AT=5m", Point(-40, 260))
    sheet.normalize_wires()
    return Project.single(sheet)


def _divider_with_bus() -> Project:
    child = Schematic("weights")
    child.add_label("D[0..1]", Point(0, 0), PortDirection.INPUT)
    child.add_wire(Point(0, 0), Point(220, 0), is_bus=True)
    child.add_label("out", Point(260, 180), PortDirection.OUTPUT)
    for index, value in enumerate(("20k", "10k")):
        x = 80 + 100 * index
        resistor = child.place(S["resistor"], Point(x, 100), reference=f"R{index + 1}", value=value)
        editing.draw_wire(child, [Point(x, 0), resistor.pin_position(1)])
        _wire(child, (x, 130), (x, 180))
    _wire(child, (80, 180), (260, 180))
    top = Schematic("Converter with a bus")
    block = top.place(make_box_symbol("weights", ["D[0..1]"], ["out"], kind=SymbolKind.BLOCK), Point(300, 0), reference="X1")
    block.sheet = "weights"
    data, out = block.pin_position(1), block.pin_position(2)
    top.add_wire(Point(-60, data.y), data, is_bus=True)
    top.add_label("Q[0..1]", Point(-60, data.y))
    for index, high in enumerate((0, 3)):
        x = 20 + 110 * index
        source = top.place(S["voltage"], Point(x, 140), reference=f"V{index + 1}", value=f"DC {high}")
        editing.draw_wire(top, [Point(x, data.y), source.pin_position(1)])
        top.place(S["ground"], Point(x, 200))
        editing.connect(top, source.pin_position(2), Point(x, 200))
    top.add_wire(out, Point(out.x + 80, out.y))
    top.add_label("out", Point(out.x + 80, out.y))
    top.add_text("V(out) = (V1 + 2 V2) / 3", Point(-60, -90), TextKind.COMMENT)
    top.add_text(".op\n.tran 1u 100u\n.meas tran level FIND V(out) AT=50u", Point(-60, 260))
    project = Project.single(top)
    project.add_sheet(child)
    return project


def _measured_filter() -> Project:
    sheet = Schematic("Filter with instruments")
    generator = sheet.place(S["function_generator"], Point(0, 0), reference="XFG1")
    resistor = sheet.place(S["resistor"], Point(160, -60), orientation=Orientation(Rotation.R90), reference="R1", value="1k")
    capacitor = sheet.place(S["capacitor"], Point(240, 20), reference="C1", value="159.155n")
    ground = sheet.place(S["ground"], Point(240, 120))
    scope = sheet.place(S["oscilloscope2"], Point(400, 0), reference="XSC1")
    first, last = sorted(at for _, at in resistor.pin_positions())
    for start, end in (
        (generator.pin_position(1), first), (last, capacitor.pin_position(1)), (capacitor.pin_position(2), ground.pin_position(1)),
        (generator.pin_position(2), ground.pin_position(1)), (capacitor.pin_position(1), scope.pin_position(1)),
        (first, scope.pin_position(2)),
    ):  # fmt: skip
        editing.connect(sheet, start, end)
        sheet.normalize_wires()
    sheet.add_label("out", capacitor.pin_position(1))
    sheet.add_text("Press F6 and double-click the instruments. At 1 kHz the output is 0.71 of the input.", Point(-60, -130), TextKind.COMMENT)
    sheet.add_text(".tran 5u 10m\n.meas tran swing PP V(out) FROM=5m TO=10m", Point(-60, 180))
    return Project.single(sheet)


def _code_block(sheet: Schematic, name: str, language: str, title: str, at: Point, **params: str) -> Component:
    """Place one of the example blocks of the editor."""
    part = make_component(name, language, TEMPLATES[language][title], params)
    part.reference, part.position = "U1", at
    sheet.components[part.id] = part
    return part


def _pin(part: Component, name: str) -> Point:
    return part.pin_position(next(pin.number for pin in part.symbol.pins if pin.name == name))


def _source(sheet: Schematic, reference: str, value: str, x: int, goal: Point) -> None:
    """Place a source to the left of a pin, with ground below it."""
    source = sheet.place(S["voltage"], Point(x, goal.y + 60), reference=reference, value=value)
    ground = sheet.place(S["ground"], Point(x, goal.y + 120))
    top = source.pin_position(1)
    editing.draw_wire(sheet, [goal, Point(x, goal.y), top] if goal.y != top.y else [goal, top])
    editing.connect(sheet, source.pin_position(2), ground.pin_position(1))


def _controller() -> Project:
    sheet = Schematic("Controller in Python")
    block = _code_block(sheet, "PID", "python", "PID controller", Point(200, 0), sample="2u")
    wanted, actual, drive = (_pin(block, name) for name in ("wanted", "actual", "drive"))
    _source(sheet, "V1", "PULSE(0 2 100u 1u 1u 10m 20m)", -140, wanted)
    resistor = sheet.place(S["resistor"], Point(drive.x + 60, drive.y), orientation=Orientation(Rotation.R90), reference="R1", value="1k")
    near, far = sorted(at for _, at in resistor.pin_positions())
    editing.connect(sheet, drive, near)
    capacitor = sheet.place(S["capacitor"], Point(far.x + 40, far.y + 60), reference="C1", value="100n")
    top = capacitor.pin_position(1)
    editing.draw_wire(sheet, [far, Point(top.x, far.y), top])
    ground = sheet.place(S["ground"], Point(top.x, far.y + 120))
    editing.connect(sheet, capacitor.pin_position(2), ground.pin_position(1))
    below = far.y + 160
    _wire(sheet, (top.x, far.y), (top.x + 40, far.y), (top.x + 40, below), (actual.x - 20, below), (actual.x - 20, actual.y), (actual.x, actual.y))
    sheet.normalize_wires()
    sheet.add_label("out", Point(top.x + 40, far.y))
    sheet.add_text("Double-click U1 to see its code. It keeps V(out) at the 2 V of V1.", Point(-40, -90), TextKind.COMMENT)
    sheet.add_text(".tran 2u 4m\n.meas tran level FIND V(out) AT=3.9m", Point(-40, below + 60))
    return Project.single(sheet)


def _counter() -> Project:
    sheet = Schematic("Counter in Verilog")
    block = _code_block(sheet, "counter", "verilog", "Counter", Point(200, 0))
    _source(sheet, "V1", "PULSE(0 5 50u 10n 10n 50u 100u)", -160, _pin(block, "clk"))
    reset = _pin(block, "reset")
    ground = sheet.place(S["ground"], Point(reset.x - 20, reset.y + 80))
    editing.draw_wire(sheet, [reset, Point(reset.x - 20, reset.y), ground.pin_position(1)])
    for name in ("q3", "q2", "q1", "q0", "carry"):
        at = _pin(block, name)
        _wire(sheet, (at.x, at.y), (at.x + 40, at.y))
        sheet.add_label(name, Point(at.x + 40, at.y))
    sheet.normalize_wires()
    sheet.add_text("Counts the edges of V1 from 0 to 9. After 13 edges it stands at 3.", Point(-40, -110), TextKind.COMMENT)
    sheet.add_text(".tran 1u 2m\n.meas tran low FIND V(q0) AT=1.3m\n.meas tran high FIND V(q1) AT=1.3m", Point(-40, 170))
    return Project.single(sheet)


def _pulse_width() -> Project:
    sheet = Schematic("Pulse-width modulator in C")
    block = _code_block(sheet, "PWM", "c", "Pulse-width modulator", Point(200, 0))
    gate = _pin(block, "gate")
    _source(sheet, "V1", "DC 0.4", 0, _pin(block, "control"))
    resistor = sheet.place(S["resistor"], Point(gate.x + 60, gate.y), orientation=Orientation(Rotation.R90), reference="R1", value="1k")
    near, far = sorted(at for _, at in resistor.pin_positions())
    editing.connect(sheet, gate, near)
    capacitor = sheet.place(S["capacitor"], Point(far.x + 40, far.y + 60), reference="C1", value="1u")
    top = capacitor.pin_position(1)
    editing.draw_wire(sheet, [far, Point(top.x, far.y), top])
    ground = sheet.place(S["ground"], Point(top.x, far.y + 120))
    editing.connect(sheet, capacitor.pin_position(2), ground.pin_position(1))
    sheet.normalize_wires()
    sheet.add_label("gate", near)
    sheet.add_label("out", Point(top.x, far.y))
    sheet.add_text("Needs a C compiler. The mean value is 0.4 times the 5 V of the pulses.", Point(-40, -90), TextKind.COMMENT)
    sheet.add_text(".tran 1u 10m\n.meas tran mean AVG V(out) FROM=8m TO=10m", Point(-40, 180))
    return Project.single(sheet)


def _own_device() -> Project:
    sheet = Schematic("Device in Verilog-A")
    block = _code_block(sheet, "varresistor", "veriloga", "Voltage-dependent resistor", Point(200, 0))
    first, last = _pin(block, "p"), _pin(block, "n")
    _source(sheet, "V1", "DC 10", 0, first)
    ground = sheet.place(S["ground"], Point(last.x + 20, last.y + 60))
    editing.draw_wire(sheet, [last, Point(last.x + 20, last.y), ground.pin_position(1)])
    sheet.normalize_wires()
    sheet.add_label("in", first)
    sheet.add_text("Needs OpenVAF. At 10 V the resistance has doubled from 1k to 2k.", Point(-40, -90), TextKind.COMMENT)
    sheet.add_text(".dc V1 0 10 0.1\n.meas dc current FIND I(V1) AT=10", Point(-40, 180))
    return Project.single(sheet)


SPECIAL = {
    "09_lamp_and_switch": (_lamp, {"current": (0.0153, 0.08)}),
    "10_converter_with_bus": (_divider_with_bus, {"level": (2, 0.01)}),
    "11_filter_with_instruments": (_measured_filter, {"swing": (math.sqrt(2), 0.02)}),
    "12_controller_in_python": (_controller, {"level": (2, 0.01)}),
    "13_counter_in_verilog": (_counter, {"low": (5, 0.01), "high": (5, 0.01)}),
    "14_pulse_width_in_c": (_pulse_width, {"mean": (2, 0.02)}),
    "15_device_in_verilog_a": (_own_device, {"current": (-0.005, 0.01)}),
}


def drawn(example: Example, folder: Path) -> Project:
    """Draw the netlist of an example."""
    path = folder / f"{example.name}.cir"
    path.write_text(f"{example.about}\n{example.netlist.strip()}\n.end\n", encoding="utf-8")
    project = import_file(path).project
    project.library_paths = []  # a temporary folder
    sheet = project.root_sheet
    bounds = sheet.bounds()
    assert bounds is not None
    if not any(text.kind is TextKind.COMMENT for text in sheet.texts.values()):
        sheet.add_text(example.about, Point(bounds.left, bounds.top - 60), TextKind.COMMENT)
    y = max(max(at.y for at in (wire.start, wire.end)) for wire in sheet.wires.values()) + 80
    for text in sheet.texts.values():  # one below the other, under the drawing
        text.position = Point(bounds.left, y)
        y += 15 * len(text.text.splitlines()) + 15
    return project


def main() -> None:
    """Write all files."""
    with tempfile.TemporaryDirectory() as name:
        for example in EXAMPLES:
            project = drawn(example, Path(name))
            for kind in FORMATS:
                if kind.name in FOLDERS:
                    folder = FOLDER / FOLDERS[kind.name]
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / f"{example.name}{kind.suffixes[0]}"
                    files, result = export_file(project, path, kind)
                    for item in result.diagnostics:
                        print(f"{kind.name}, {example.name}: {item.message}")
                    if kind.name == "Micro-Cap circuit" and any(item.severity is not Severity.INFO for item in result.diagnostics):
                        for file in files:
                            file.unlink()  # not all of the circuit can be written
            for folder in (FOLDER / OWN, FOLDER / MULTISIM):
                folder.mkdir(parents=True, exist_ok=True)
            project.save(FOLDER / OWN / f"{example.name}.osim")
            text = f"** {example.name} **\n*\n* {example.about}\n* Netlist for NI Multisim\n*\n{example.netlist.strip()}\n.end\n"
            (FOLDER / MULTISIM / f"{example.name}.cir").write_text(text, encoding="utf-8")
    for title, (make, _) in SPECIAL.items():
        make().save(FOLDER / OWN / f"{title}.osim")


if __name__ == "__main__":
    main()