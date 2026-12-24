"""The logic circuits of the library, written for the XSPICE part of ngspice.

Inputs and outputs are analog and follow the supply, so that the chips work with
any supply voltage. Inside, everything is digital.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Family:
    """The electrical side of a logic family."""

    delay: str
    threshold: str  # of the input voltage; {v} is the supply
    low: str  # thresholds of Schmitt triggers
    high: str
    drop: str  # how far a high output stays below the supply
    resistance: str
    pull: str  # what an open input does


LS = Family("9n", "1.3", "0.8", "1.6", "1.2", "40", "Rin in vcc 20k")
HC = Family("8n", "0.5*{v}", "0.35*{v}", "0.6*{v}", "0", "40", "Rin in gnd 100meg")
CD = Family("60n", "0.5*{v}", "0.4*{v}", "0.6*{v}", "0", "2000/max({v},3)", "Rin in gnd 100meg")


@dataclass
class Chip:
    """Collects the lines of a chip."""

    name: str
    family: Family
    ports: Sequence[str]
    lines: list[str] = field(default_factory=list)
    models: dict[str, str] = field(default_factory=dict)
    count: int = 0

    def add(self, kind: str, nodes: str, settings: str = "") -> None:
        """Add a digital element."""
        self.count += 1
        settings = settings or f"rise_delay={self.family.delay} fall_delay={self.family.delay}"
        name = f"M{len(self.models) + 1}"
        for known, card in self.models.items():
            if card == f"{kind}({settings})":
                name = known
        self.models[name] = f"{kind}({settings})"
        self.lines.append(f"A{self.count} {nodes} {name}")

    def inputs(self, *names: str, schmitt: bool = False) -> None:
        """Read pins; pin ``a`` becomes the digital signal ``a_d``."""
        self.lines += [f"X_{name} {name} {name}_d vcc gnd {'SIN' if schmitt else 'IN'}" for name in names]

    def outputs(self, *names: str, enable: str = "") -> None:
        """Drive pins from the digital signals ``<name>_q``."""
        self.lines += [f"X_{name} {name}_q {enable or 'one'} {name} vcc gnd OUT" for name in names]
        if not enable and "A_one one PULL" not in self.lines:
            self.lines.append("A_one one PULL")

    def gate(self, kind: str, output: str, *inputs: str, fast: bool = False) -> None:
        """Add a gate."""
        nodes = inputs[0] if kind in ("d_inverter", "d_buffer") else f"[{' '.join(inputs)}]"
        self.add(kind, f"{nodes} {output}", "rise_delay=1n fall_delay=1n" if fast else "")

    def flop(self, data: str, clock: str, q: str, inverted: str = "null", set_: str = "null", reset: str = "null") -> None:
        """Add a D flip-flop with set and reset that are active high."""
        delay = self.family.delay
        self.add("d_dff", f"{data} {clock} {set_} {reset} {q} {inverted}",
                 f"clk_delay={delay} set_delay={delay} reset_delay={delay} ic=0 rise_delay=1n fall_delay=1n")  # fmt: skip

    def text(self) -> str:
        """Return the subcircuit."""
        f, v = self.family, "V(vcc,gnd)"
        used = " ".join(self.lines)
        lines = [f".subckt {self.name} {' '.join(self.ports)}", *self.lines]
        lines += [f".model {name} {card}" for name, card in self.models.items()]
        if " IN" in used:
            lines += [".subckt IN in d vcc gnd", f.pull, "Cin in gnd 3p", f"B1 a 0 V=V(in,gnd)-{f.threshold.format(v=v)}",
                      "A1 [a] [d] ADC", ".model ADC adc_bridge(in_low=-20m in_high=20m)", ".ends"]  # fmt: skip
        if " SIN" in used:
            low, high = f.low.format(v=v), f.high.format(v=v)
            lines += [".subckt SIN in d vcc gnd", f.pull, "Cin in gnd 3p",
                      f"B1 h 0 V=V(in,gnd)-(V(a)>0.5 ? {low} : {high})>0 ? 1 : 0", "R1 h a 1k", "C1 a 0 1p",
                      "A1 [a] [d] ADC", ".model ADC adc_bridge(in_low=0.4 in_high=0.6)", ".ends"]  # fmt: skip
        if " OUT" in used:
            r = f.resistance.format(v=v)
            lines += [".model PULL d_pullup(load=1p)", ".subckt OUT d e y vcc gnd", "A1 [d e] [a b] DAC",
                      f"B1 vcc y I=max(V(vcc,y)-{f.drop},-0.5)*V(a)*V(b)/({r})" if f.drop != "0"
                      else f"B1 vcc y I=V(vcc,y)*V(a)*V(b)/({r})",
                      f"B2 y gnd I=V(y,gnd)*(1-V(a))*V(b)/({r})", "R1 y gnd 1g",
                      ".model DAC dac_bridge(out_low=0 out_high=1 out_undef=0.5 t_rise=5n t_fall=5n)", ".ends"]  # fmt: skip
        return "\n".join([*lines, ".ends"])


@dataclass(frozen=True)
class LogicPart:
    """A finished circuit with its symbol."""

    text: str
    symbol: str = ""
    left: tuple[str, ...] = ()
    right: tuple[str, ...] = ()
    order: tuple[int, ...] = ()


def _box(chip: Chip, left: str, right: str) -> LogicPart:
    sides = left.split(), right.split()
    names = [*sides[0], *sides[1]]
    return LogicPart(chip.text(), "", *(tuple(side) for side in sides), order=tuple(names.index(p) + 1 for p in chip.ports))


def gate(name: str, family: Family, kind: str, schmitt: bool = False) -> LogicPart:
    """Return one gate of a chip."""
    single = kind in ("buffer", "inverter")
    chip = Chip(name, family, ["a", "y", "vcc", "gnd"] if single else ["a", "b", "y", "vcc", "gnd"])
    chip.inputs(*(("a",) if single else ("a", "b")), schmitt=schmitt)
    chip.gate(f"d_{kind}", "y_q", *(("a_d",) if single else ("a_d", "b_d")))
    chip.outputs("y")
    return LogicPart(chip.text(), f"logic_{kind}{'_schmitt' if schmitt else ''}")


def flip_flop(name: str, family: Family, active_low: bool) -> LogicPart:
    """Return one D flip-flop with set and reset."""
    names = ("D", "CLK", "PRE", "CLR") if active_low else ("D", "CLK", "SET", "RST")
    chip = Chip(name, family, [*names, "Q", "QN", "vcc", "gnd"])
    chip.inputs(*names)
    force, clear = f"{names[2]}_d", f"{names[3]}_d"
    if active_low:
        chip.gate("d_inverter", "s", force, fast=True)
        chip.gate("d_inverter", "r", clear, fast=True)
        force, clear = "s", "r"
    chip.flop("D_d", "CLK_d", "Q_q", "QN_q", force, clear)
    chip.outputs("Q", "QN")
    return _box(chip, " ".join(names), "vcc Q QN gnd")


def decade_counter(name: str, family: Family) -> LogicPart:
    """Return a 7490: a divider by two and one by five, that count at falling edges."""
    chip = Chip(name, family, ["CKA", "CKB", "R01", "R02", "R91", "R92", "QA", "QB", "QC", "QD", "vcc", "gnd"])
    chip.inputs("CKA", "CKB", "R01", "R02", "R91", "R92")
    chip.gate("d_inverter", "ca", "CKA_d", fast=True)
    chip.gate("d_inverter", "cb", "CKB_d", fast=True)
    chip.gate("d_and", "nine", "R91_d", "R92_d", fast=True)
    chip.gate("d_nand", "not9", "R91_d", "R92_d", fast=True)
    chip.gate("d_and", "zero", "R01_d", "R02_d", "not9", fast=True)
    chip.gate("d_or", "low", "zero", "nine", fast=True)
    chip.gate("d_nor", "nb", "QB_q", "QD_q", fast=True)
    chip.gate("d_xor", "nc", "QB_q", "QC_q", fast=True)
    chip.gate("d_and", "nd", "QB_q", "QC_q", fast=True)
    chip.flop("QAn", "ca", "QA_q", "QAn", "nine", "zero")
    chip.flop("nb", "cb", "QB_q", reset="low")
    chip.flop("nc", "cb", "QC_q", reset="low")
    chip.flop("nd", "cb", "QD_q", set_="nine", reset="zero")
    chip.outputs("QA", "QB", "QC", "QD")
    return _box(chip, "CKA CKB R01 R02 R91 R92", "vcc QA QB QC QD gnd")


def decoder(name: str, family: Family) -> LogicPart:
    """Return a 74138: three lines to eight, of which one is low."""
    outputs = [f"Y{index}" for index in range(8)]
    chip = Chip(name, family, ["A", "B", "C", "G1", "G2A", "G2B", *outputs, "vcc", "gnd"])
    chip.inputs("A", "B", "C", "G1", "G2A", "G2B")
    for pin in ("A", "B", "C", "G2A", "G2B"):
        chip.gate("d_inverter", f"{pin}_n", f"{pin}_d", fast=True)
    for index, output in enumerate(outputs):
        lines = [f"{pin}_{'d' if index >> bit & 1 else 'n'}" for bit, pin in enumerate("ABC")]
        chip.gate("d_nand", f"{output}_q", *lines, "G1_d", "G2A_n", "G2B_n")
    chip.outputs(*outputs)
    return _box(chip, "A B C G1 G2A G2B", f"vcc {' '.join(outputs)} gnd")


def line_driver(name: str, family: Family) -> LogicPart:
    """Return a 74244: two times four buffers with outputs that can be off."""
    inputs = [f"{bank}A{n}" for bank in (1, 2) for n in range(1, 5)]
    outputs = [f"{bank}Y{n}" for bank in (1, 2) for n in range(1, 5)]
    chip = Chip(name, family, ["1G", *inputs[:4], "2G", *inputs[4:], *outputs, "vcc", "gnd"])
    chip.inputs("1G", "2G", *inputs)
    for bank in ("1", "2"):
        chip.gate("d_inverter", f"on{bank}", f"{bank}G_d")
        for n in range(1, 5):
            chip.gate("d_buffer", f"{bank}Y{n}_q", f"{bank}A{n}_d")
        chip.outputs(*(f"{bank}Y{n}" for n in range(1, 5)), enable=f"on{bank}")
    return _box(chip, f"1G {' '.join(inputs[:4])} 2G {' '.join(inputs[4:])}", f"vcc {' '.join(outputs)} gnd")


def shift_register(name: str, family: Family) -> LogicPart:
    """Return a 74595: a shift register of eight bits with a latch."""
    bits = [f"Q{letter}" for letter in "ABCDEFGH"]
    chip = Chip(name, family, ["SER", "SRCLK", "SRCLR", "RCLK", "OE", *bits, "QH1", "vcc", "gnd"])
    chip.inputs("SER", "SRCLK", "SRCLR", "RCLK", "OE")
    chip.gate("d_inverter", "clear", "SRCLR_d", fast=True)
    chip.gate("d_inverter", "on", "OE_d")
    before = "SER_d"
    for index, bit in enumerate(bits):
        chip.flop(before, "SRCLK_d", f"s{index}", reset="clear")
        chip.flop(f"s{index}", "RCLK_d", f"{bit}_q")
        before = f"s{index}"
    chip.gate("d_buffer", "QH1_q", "s7", fast=True)
    chip.outputs(*bits, enable="on")
    chip.outputs("QH1")
    return _box(chip, "SER SRCLK SRCLR RCLK OE", f"vcc {' '.join(bits)} QH1 gnd")


def johnson_counter(name: str, family: Family) -> LogicPart:
    """Return a 4017: a counter with one output for each of ten steps."""
    outputs = [f"Q{index}" for index in range(10)]
    chip = Chip(name, family, ["CLK", "INH", "RST", *outputs, "CO", "vcc", "gnd"])
    chip.inputs("CLK", "INH", "RST")
    chip.gate("d_inverter", "go", "INH_d", fast=True)
    chip.gate("d_and", "clock", "CLK_d", "go", fast=True)
    chip.gate("d_or", "either", "s1", "s2", fast=True)
    chip.gate("d_and", "third", "s2", "either", fast=True)
    for stage, data in enumerate(("n5", "s1", "third", "s3", "s4"), start=1):
        chip.flop(data, "clock", f"s{stage}", f"n{stage}", reset="RST_d")
    pairs = ["n1 n5", "s1 n2", "s2 n3", "s3 n4", "s4 n5", "s1 s5", "n1 s2", "n2 s3", "n3 s4", "n4 s5"]
    for output, pair in zip(outputs, pairs):
        chip.gate("d_and", f"{output}_q", *pair.split())
    chip.gate("d_buffer", "CO_q", "n5")
    chip.outputs(*outputs, "CO")
    return _box(chip, "CLK INH RST", f"vcc {' '.join(outputs)} CO gnd")


def binary_counter(name: str, family: Family) -> LogicPart:
    """Return a 4040: twelve dividers by two in a row, that count at falling edges."""
    outputs = [f"Q{index}" for index in range(1, 13)]
    chip = Chip(name, family, ["CLK", "RST", *outputs, "vcc", "gnd"])
    chip.inputs("CLK", "RST")
    chip.gate("d_inverter", "n0", "CLK_d", fast=True)
    for index, output in enumerate(outputs, start=1):
        chip.flop(f"n{index}", f"n{index - 1}", f"{output}_q", f"n{index}", reset="RST_d")
    chip.outputs(*outputs)
    return _box(chip, "CLK RST", f"vcc {' '.join(outputs)} gnd")


def analog_switch(name: str) -> LogicPart:
    """Return one switch of a 4066."""
    text = f"""\
.subckt {name} A B CTL vcc gnd
R1 CTL gnd 100meg
C1 CTL gnd 5p
B1 g 0 V=0.5+0.5*tanh(20*(V(CTL,gnd)/max(V(vcc,gnd),0.5)-0.5))
R2 g h 1k
C2 h 0 30p
B2 A B I=V(A,B)*(V(h)*max(V(vcc,gnd),0)/1250+1e-10)
C3 A gnd 8p
C4 B gnd 8p
.ends"""
    return LogicPart(text, "", ("A", "CTL", "gnd"), ("B", "vcc"), (1, 4, 2, 5, 3))