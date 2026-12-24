"""Tests of the translation from the SPICE of LTspice, QSPICE and Multisim to that of ngspice.

The expected voltages and currents were calculated by LTspice 26.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.dialect import translate
from core.laplace import LaplaceError, circuit
from core.models import Netlist, NetlistGenerator, Point, Project, Schematic, Severity, TextKind
from core.symbols import BUILTIN_SYMBOLS
from tests.conftest import RunNgspice


def deck(*lines: str) -> Netlist:
    return Netlist("test", translate(lines).lines)


def test_ngspice_netlists_are_left_alone() -> None:
    lines = [
        "* a comment", "R1 a 0 1k tc1=0.001", "C1 a b 1u", "+ IC=2 ; volts", "V1 a 0 DC 0 AC 1 SIN(0 1 1k)", "B1 c 0 V=V(a)**2",
        "E1 d 0 value={V(a)*2}", "D1 a 0 DM", ".model DM D(IS=1f N=1.2)", "A1 a d1 conv", ".model conv adc_bridge(in_low=1)",
        "S1 a 0 b 0 SM", ".model SM SW(Ron=1 Vt=1 Vh=.1)", ".subckt x a b", "R1 a b {r}", ".param r=2", ".ends", ".tran 1u 1m uic",
        ".control", "if 1 & 2", "end", ".endc", "K1 L1 L2 1", "Q1 a b c QM", "X1 a b x",
    ]  # fmt: skip
    result = translate(lines)
    assert result.lines == lines
    assert not result.notes


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("if(V(a)>0.5,3,4)", 3), ("if(V(a),if(V(a)>2,1,7),4)", 7), ("limit(V(a),0,0.5)", 0.5), ("limit(V(a),0.5,0)", 0.5),
        ("table(V(a),0,0,2,10,3,-1)", 5), ("table(5,0,0,2,10)", 10), ("table(-5,0,1,2,10)", 1),
        ("uplim(V(a),0.5,0.1)", 0.4999), ("dnlim(V(a),2,.1)", 2), ("buf(V(a))", 1), ("inv(V(a))", 0),
        ("(V(a)>0.5) & (V(a)<2)", 1), ("(V(a)>5) | (V(a)<2)", 1), ("~(V(a)>2)", 1), ("pwrs(-V(a)*2,3)", -8), ("int(-1.7)", -1),
        ("round(1.7)", 2), ("hypot(3,4)", 5), ("atan2(1,-1)", 2.356194), ("atan2(-1,2)", -0.4636476), ("square(V(a)*3)", 9),
        ("temp", 27), ("{x}+{y}+{z}", 11), ("twice(V(a)*7)", 2),
    ],
)  # fmt: skip
def test_functions(run_ngspice: RunNgspice, formula: str, expected: float) -> None:
    lines = [".param x=if(2>1,3,4) y=limit(5,0,3)", ".param z={table(1,0,0,2,10)}", ".func twice(q) {limit(q,0,2)}"]
    netlist = deck("V1 a 0 1", *lines, f"B1 b 0 V={formula}")
    assert run_ngspice(netlist, "v(b)")["v(b)"] == pytest.approx(expected, rel=2e-3, abs=1e-9)


@pytest.mark.parametrize(
    ("part", "impedance"),
    [
        ("C1 p 0 1u Rser=100 Rpar=1k", 1 / (1 / (100 + 1 / (6.283185e4j * 1e-6)) + 1e-3)),
        ("C1 p 0 1n Rser=100 Lser=1m Cpar=2n", 1 / (1 / (100 + 62.83185j + 1 / 6.283185e-5j) + 6.283185e4j * 2e-9)),
        ("L1 p 0 1m Rser=1k Rpar=1k", 1 / (1 / (1000 + 62.83185j) + 1e-3)),
        ("L1 p 0 1m Rser=10 Cpar=100n Rpar=2k", 1 / (1 / (10 + 62.83185j) + 6.283185e4j * 1e-7 + 5e-4)),
        ("L1 p 0 2m Rser=50 Cpar=10n m=2 Ipk=3 mfg=\"X Y\"", 1 / (1 / (25 + 62.83185j) + 6.283185e4j * 2e-8)),
    ],
)
def test_parasites(run_ngspice: RunNgspice, part: str, impedance: complex) -> None:
    result = run_ngspice(deck("I1 0 p AC 1", "R1 p 0 1e9", part), "vm(p)", analysis="ac lin 1 10k 10k")
    assert result["vm(p)"] == pytest.approx(abs(impedance), rel=1e-4)


def test_parts_keep_their_names_for_probing() -> None:
    lines = translate(["C1 a 0 1u Rser=1 tol=5", "V1 a 0 PULSE(0 1) Rser=2 Cpar=1p", "D1 a 0 X", ".model X D(Ron=1)"]).lines
    names = [line.split()[0] for line in lines]
    assert names == ["C1", "R_C1_rser", "V1", "R_V1_rser", "C_V1_cpar", "V_D1", "B_D1"]


@pytest.mark.parametrize(
    ("model", "voltage", "current"),
    [
        ("Ron=1K Roff=100G Vfwd=-.6 epsilon=.1", 0.1, 6.494e-4),
        ("Ron=1.15K Roff=1G Vfwd=1 Vrev=1 epsilon=1 revepsilon=1", 2, 4.344e-4),
        ("Ron=10 Roff=1Meg Vfwd=.7 Vrev=1 Rrev=100", 1.65, 0.08636),
        ("Ron=400 Roff=400 Vfwd=0 Vrev=0 revilimit=1.15u", -2, -1.15e-6),
        ("Roff=1T Ron=1k Vfwd=0.5 ilimit=1.72m mfg=ON type=silicon", 1.5, 9.001e-4),
    ],
)
def test_ideal_diodes(run_ngspice: RunNgspice, model: str, voltage: float, current: float) -> None:
    # LTspice put 1 ohm in series with each of these.
    netlist = deck(f"V1 a 0 {voltage}", "R1 a b 1", "D1 b 0 DI", f".model DI D({model})")
    assert run_ngspice(netlist, "-i(v1)")["-i(v1)"] == pytest.approx(current, rel=2e-3)


@pytest.mark.parametrize(
    ("model", "control", "voltage", "current"),
    [
        ("Ron=10 Roff=1Meg Vt=.5 Vh=-1", -0.25, 1, 1 / 609.75e3),
        ("Ron=10 Roff=1Meg Vt=.5 Vh=-1 level=2", -3, 1, 1 / 360.63e3),
        ("Ron=10 Roff=1Meg Vt=.5 Vh=-1 Vser=.5 ilimit=100m level=2 epsilon=.1", 5, -3, -0.080027),
        ("Ron=10 Roff=1Meg Vt=.5 Vh=-1 Vser=.5 ilimit=100m level=2 epsilon=.1", 5, 3, 3e-12),
    ],
)
def test_gradual_switches(run_ngspice: RunNgspice, model: str, control: float, voltage: float, current: float) -> None:
    netlist = deck(f"V1 a 0 {voltage}", f"V2 c 0 {control}", "S1 a 0 c 0 SX", f".model SX SW({model})", "B1 i 0 V=1e9*I(S1)")
    assert run_ngspice(netlist, "v(i)")["v(i)"] == pytest.approx(current * 1e9, rel=2e-3)


@pytest.mark.parametrize(
    ("options", "values"),
    [
        ("G=1m Iout=.5m", {0.3: 0.268525, 3: 0.499994, -1: -0.000482}),
        ("G=1m linear", {1: 1.0, 3: 2.000999}),
        ("G=1m Isrc=1m Isink=-2m asym Vhigh=9 Vlow=-9", {1: 0.761594, -1: -0.924234}),
        ("G=1m Isrc=1m Isink=-2m Vhigh=9 Vlow=-9", {0: -0.5, 1: 0.374174}),
        ("table(-1 -1m 0 0 1 2m) Vhigh=9 Vlow=-9", {-0.5: -0.5, 0.5: 1.0, 2: 2.0}),
    ],
)
def test_transconductance_amplifiers(run_ngspice: RunNgspice, options: str, values: dict[float, float]) -> None:
    for voltage, output in values.items():
        netlist = deck(f"V1 x 0 {voltage}", f"A1 0 x 0 0 0 0 o 0 OTA {options}", "R1 o 0 1k")
        assert run_ngspice(netlist, "v(o)")["v(o)"] == pytest.approx(output, rel=2e-3, abs=2e-6)


def test_gates_and_latches(run_ngspice: RunNgspice) -> None:
    netlist = deck(
        "V1 a 0 1", "V2 b 0 0", "V3 ck 0 PULSE(0 1 1u 1n 1n 1u 9u)", "V4 d 0 PULSE(0 1 0 1n 1n 5u 9u)",
        "A1 a b 0 0 0 n1 q1 0 AND", "A2 a b 0 0 0 0 q2 0 OR Vhigh=5 Vlow=-1 Ref=.5", "A3 a b 0 0 0 0 q3 0 XOR",
        "A4 d 0 ck 0 0 n4 q4 0 DFLOP", "A5 a 0 0 0 0 NC_01 q5 0 BUF Td=100n Trise=10n", "A6 a 0 0 0 0 0 q6 0 SCHMITT Vt=2 Vh=.1",
        *(f"R{i} {n} 0 1k" for i, n in enumerate("q1 n1 q2 q3 q4 n4 q5 q6".split())),
    )  # fmt: skip
    names = [f"v({node})[length(v({node}))-1]" for node in "q1 n1 q2 q3 q4 n4 q5 q6".split()]
    result = run_ngspice(netlist, *names, analysis="tran 10n 8u")
    assert list(result.values()) == pytest.approx([0, 1, 5, 1, 1, 0, 1, 0], abs=6e-3)


def test_instances_override_parameters_inside_subcircuits(run_ngspice: RunNgspice) -> None:
    half = [".subckt half a b", "R1 a b {r*scale}", "R2 b 0 1k", ".param r=1k scale=1", ".ends"]
    netlist = deck("V1 in 0 4", "X1 in p half r=3k", "X2 in q half", *half)
    assert run_ngspice(netlist, "v(p)", "v(q)") == pytest.approx({"v(p)": 1, "v(q)": 2})


def test_models_of_the_same_name(run_ngspice: RunNgspice) -> None:
    models = [".model M SW(Ron=1 Roff=1G Vt=.5 Vh=.1)", ".model M D(Is=1e-14)", ".model M D2X"]
    netlist = deck("V1 a 0 1", "S1 a b a 0 M", "D1 b 0 M", "R1 b 0 1", *models[:2])
    assert run_ngspice(netlist, "v(b)")["v(b)"] == pytest.approx(0.5, rel=0.05)


def test_mosfets_do_not_get_the_capacitance_of_ngspice(run_ngspice: RunNgspice) -> None:
    lines = ["V1 g 0 DC 2 AC 1", "R1 g x 1k", "V2 d 0 5", "M1 d x 0 MM", ".model MM VDMOS(Vto=.5 Kp=.1)"]
    assert run_ngspice(deck(*lines), "vm(x)", analysis="ac lin 1 1Meg 1Meg")["vm(x)"] == pytest.approx(1, rel=1e-3)


def test_memory_functions(run_ngspice: RunNgspice) -> None:
    lines = ["V1 a 0 1", "V2 t 0 PULSE(0 1 0 5u 1n 20u 50u)", "B1 i 0 V=idt(V(a)*1e6)", "B2 d 0 V=delay(V(t),1u)"]
    last = [f"v({node})[length(v({node}))-1]" for node in "id"]
    result = run_ngspice(deck(*lines), *last, analysis="tran 10n 4u")
    assert list(result.values()) == pytest.approx([4, 0.6], rel=1e-2)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (".tran 1u 1m 0 1u startup", ".tran 1u 1m 0 1u"),
        (".ac list 10k", ".ac lin 1 10k 10k"),
        (".noise V(out) V1 list 1k", ".noise V(out) V1 lin 1 1k 1k"),
        (".backanno", "* .backanno"),
        ("G1 0 o c 0 1m dir=1 vto=.5", "G1 0 o value={(1m)*max(V(c,0)-(.5),0)*max(V(c,0)-(.5),0)}"),
        ("V1 a 0 PWL REPEAT FOREVER (0 0 1u 1) ENDREPEAT", "V1 a 0 PWL(0 0 1u 1) r=0"),
        ("R1 a 0 2.21/3", "R1 a 0 {2.21/3}"),
        ("R1 a 0 4k7", "R1 a 0 4.7k"),
        ("V1 a 0 SIN(0 3k3 1meg5)", "V1 a 0 SIN(0 3.3k 1.5meg)"),
        ("X1 a 1n5 SUB r=4k7", "X1 a 1n5 SUB r=4.7k"),
        ("R1 a 0 0R22 tc1=1m", "R1 a 0 0.22 tc1=1m"),
        ("R1 a 0 R=1k*V(a)", "R1 a 0 r='1k*V(a)'"),
        (".param x=2*pi", ".param x=2*3.141592653589793"),
        (".model X LPNP(BF=50)", ".model X pnp(BF=50 subs=-1)"),
        ("D1 a b DM N=2", "D1 a D1#1 DM\nD_D1_1 D1#1 b DM"),
    ],
)
def test_lines(line: str, expected: str) -> None:
    assert "\n".join(translate([line]).lines) == expected


def test_foreign_libraries_are_translated(tmp_path: Path) -> None:
    foreign, native, secret = (tmp_path / name for name in ("foreign.lib", "native.lib", "secret.sub"))
    foreign.write_text(".subckt f a\nR1 a 0 1k noiseless\n.ends\n.end\n", "utf-16-le")
    native.write_text(".subckt n a\nR1 a 0 1k\n.ends\n")
    secret.write_bytes(b"\r\n<Binary File>\r\n\r\n\x01\x02")
    result = translate([f'.include "{path}"' for path in (foreign, native, secret)] + ["R1 a 0 1"])
    assert result.lines == [".subckt f a", "R1 a 0 1k", ".ends", f'.include "{native}"', "R1 a 0 1"]
    assert any("secret.sub is encrypted" in note.message for note in result.notes)
    repeated = translate([".subckt n a", "R1 a 0 5", ".ends", f'.include "{native}"'])
    assert repeated.lines == [".subckt n a", "R1 a 0 5", ".ends"], "ngspice cannot cope with two definitions"


def test_what_is_lost_is_reported_at_the_part() -> None:
    sheet = Schematic("Main")
    part = sheet.place(BUILTIN_SYMBOLS["voltage"], Point(0, 0), value="wavefile=a.wav")
    resistor = sheet.place(BUILTIN_SYMBOLS["resistor"], Point(200, 0), value="1k tol=1")
    sheet.add_text(".tran 1u 1m startup", Point(0, 300), TextKind.DIRECTIVE)
    found = {item.component_id: item for item in NetlistGenerator(Project.single(sheet)).generate().diagnostics if item.message}
    assert "wavefile" in found[part.id].message
    assert found[resistor.id].severity is Severity.INFO


def test_unsupported_functions_are_reported() -> None:
    notes = translate(["B1 a 0 V=idtmod(V(b))", "E1 b 0 a 0 Laplace=sqrt(s)", "A1 a 0 0 0 0 0 b 0 COUNTER pseudo=12"]).notes
    assert [note.element for note in notes] == ["B1", "E1", "A1"]
    assert all(note.is_warning for note in notes)


# -- filters, chance and special devices ------------------------------------------------------------ #

SQUARE = "V1 in 0 PULSE(0 1 1u 10n 10n 1u 2.7u)"
SINE = "V1 in 0 SINE(0 1 100k)"
GATE = "V2 c 0 PULSE(0 1 1u 10n 10n 1u 3u)"
TIMES = (1.3, 2.4, 4.6, 6.6, 9.4)  # microseconds


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([SQUARE, ".param R=1k C=1n", "B1 o 0 V=2*V(in) laplace=1/(1+s*R*C)"], (0.511, 0.866, 1.280, 0.561, 0.699)),
        ([SQUARE, "E1 o 0 in 0 laplace=1/(1+1e-7*s+(3e-7*s)**2)"], (0.405, 0.511, 1.384, 0.649, 0.833)),
        ([SQUARE, "E1 o 0 in 0 laplace=exp(-s*1u)/(1+s*2e-7)"], (0, 0.862, 0, 0.012, 0.007)),
        ([SINE, GATE, "A1 in 0 0 c 0 0 o 0 SAMPLEHOLD", "R9 o 0 1meg"], (0.728, 0.953, 0.248, -0.009, -0.947)),
        ([SINE, GATE, "A1 in 0 c 0 0 0 o 0 SAMPLEHOLD", "R9 o 0 1meg"], (0.592, 0.592, 0.582, 0.582, -0.952)),
        (["V1 in 0 PWL(0 0 10u 1)", "A1 in 0 0 0 0 q o 0 MODULATOR mark=500k space=200k", "R9 o 0 1k", "R8 q 0 1k"],
         (0.974, -0.406, 0.996, -0.163, 0.961)),
        (["V1 in 0 PWL(0 0 10u 1)", "V2 am 0 2", "A1 in am 0 0 0 o q 0 MODULATOR mark=500k space=200k", "R9 o 0 1k", "R8 q 0 1k"],
         (-0.441, -1.826, 0.154, 1.971, 0.544)),
        (["V1 a 0 PULSE(0 1 1u 10n 10n 1u 2u)", "V2 b 0 PULSE(0 1 1.5u 10n 10n 1u 2u)",
          "A1 a b 0 0 0 0 o 0 PHASEDET iout=1m", "C9 o 0 10n", "R9 o 0 1meg"], (0.029, 0.050, 0.100, 0.150, 0.240)),
        (["V1 a 0 PULSE(0 1 .5u 10n 10n .5u 1u)", "A1 a 0 0 0 0 q o 0 COUNTER cycles=3 duty=.4", "R9 o 0 1k", "R8 q 0 1k"],
         (0, 0, 0, 0, 0.999)),
        (["V1 a 0 PULSE(0 1 .5u 10n 10n .5u 1u)", "A1 a 0 0 0 0 o q 0 COUNTER cycles=4", "R9 o 0 1k", "R8 q 0 1k"],
         (0, 0.999, 0, 0.999, 0)),
        (["V1 in 0 PWL(0 0 10u 2)", "R1 in o 100", "I1 o 0 10m load"], (0.054, 0.105, 0.224, 0.379, 0.880)),
        (["V1 in 0 PWL(0 0 10u 5)", "R1 in b 10k", "Rc in c 1k", "Q1 c b 0 QQ", ".model QQ NPN(BF=50)", "M1 c b 0 0 NN",
          ".model NN NMOS(vto=.3)", "B1 o 0 V=1k*(Ic(Q1)+Ib(Q1)*10+Id(M1))", "R9 o 0 1k"], (0.010, 1.518, 3.721, 5.710, 8.503)),
    ],
    ids=["low-pass", "resonance", "delay", "follow", "sample", "fm", "am-cos", "phase", "count3", "count4", "load", "currents"],
)  # fmt: skip
def test_transients_agree_with_ltspice(run_ngspice: RunNgspice, lines: list[str], expected: tuple[float, ...]) -> None:
    # The grid makes the time of a point its number.
    names = [f"v(o)[{round(time * 200)}]" for time in TIMES]
    netlist = deck(*lines)
    result = run_ngspice(netlist, *names, analysis="tran 5n 10u 0 5n\nlinearize v(o)")
    assert [result[name] for name in names] == pytest.approx(expected, abs=0.012)


@pytest.mark.parametrize(
    ("transfer", "expected"),
    [
        ("1/(1+s*1u)", 1 / (1 + 6.283185e4j * 1e-6)), ("{k}*s/(s+{w})", 3 * 6.283185e4j / (6.283185e4j + 1e5)), ("s*1u", 6.283185e-2j),
        ("(s/1e5)^2/(1+s/1e5+(s/1e5)^2)", (0.6283185j) ** 2 / (1 + 0.6283185j + (0.6283185j) ** 2)),
        ("5", 5), ("1/(s*1e-5) + 2", 1 / 0.6283185j + 2), ("(1+s*1e-5)**-2", 1 / (1 + 0.6283185j) ** 2),
        ("-sqrt(4)/(1+1e-5*s)*exp(-1e-6*s)", -2 / (1 + 0.6283185j) * (0.998027 - 0.0627905j)),
    ],
)  # fmt: skip
def test_transfer_functions(run_ngspice: RunNgspice, transfer: str, expected: complex) -> None:
    netlist = deck(".param k=3 w=1e5", "V1 a 0 DC 1 AC 1", f"E1 b 0 a 0 laplace={transfer}")
    result = run_ngspice(netlist, "real(v(b))", "imag(v(b))", analysis="ac lin 1 10k 10k")
    assert complex(result["real(v(b))"], result["imag(v(b))"]) == pytest.approx(complex(expected), rel=1e-3, abs=1e-4)


def test_transfer_function_at_the_operating_point(run_ngspice: RunNgspice) -> None:
    netlist = deck("V1 a 0 2", "B1 b 0 V=V(a)+1 laplace=4/(1+s*1u)**3 window=1m nfft=1k", "R1 b 0 1k")
    assert run_ngspice(netlist, "v(b)")["v(b)"] == pytest.approx(12)


@pytest.mark.parametrize("text", ["abs(s)", "1/(1+s", "2**s", "s**0.5", "exp(-s)+1", "1+*s", "1/0/", "sqrt(1+s)"])
def test_other_transfer_functions_are_refused(text: str) -> None:
    with pytest.raises(LaplaceError):
        circuit(text, "E1", "a", "n")


def test_chance_has_the_right_range(run_ngspice: RunNgspice) -> None:
    netlist = deck("B1 a 0 V=rand(time*1e6)", "B2 b 0 V=white(time*1e6)", "B3 c 0 V=random(time*1e6)")
    names = ["vecmin(v(a))", "vecmax(v(a))", "mean(v(a))", "vecmin(v(b))", "vecmax(v(b))", "mean(v(b))", "mean(v(c))"]
    result = run_ngspice(netlist, *names, analysis="tran 50n 300u 0 50n")
    low, high, middle, low_b, high_b, middle_b, middle_c = (result[name] for name in names)
    assert 0 <= low < 0.05 and 0.95 < high <= 1 and middle == pytest.approx(0.5, abs=0.07)
    assert -0.5 <= low_b < -0.4 and 0.4 < high_b <= 0.5 and middle_b == pytest.approx(0, abs=0.07)
    assert middle_c == pytest.approx(0.5, abs=0.07)


def test_igbt_conducts_like_that_of_ltspice(run_ngspice: RunNgspice) -> None:
    lines = ["V1 s 0 100", "R1 s o 10", "V2 g 0 15", "Z1 o g 0 IG", "R2 s p 10", "Z2 p 0 0 IG", ".model IG NIGBT(kp=.38 vt=4.7)"]
    result = run_ngspice(deck(*lines), "v(o)", "v(p)")
    assert 1.2 < result["v(o)"] < 3 and result["v(p)"] == pytest.approx(100, abs=0.1)
    assert "approximation" in translate(lines).notes[0].message


def test_power_is_not_mistaken_for_xor() -> None:
    assert translate(["B1 a 0 V=V(b)^2"]).notes == []
    assert "XOR" in translate(["B1 a 0 V=(V(b)>1)^(V(c)>1)"]).notes[0].message


@pytest.mark.parametrize("line", ["X1 b = 3", "X1", ".subckt; a b", ".subckt", ".param", "Z1 a b", "M1 a thermal"])
def test_damaged_lines_are_passed_on(line: str) -> None:
    lines = translate([line, "V1 a 0 1"]).lines
    assert "V1 a 0 1" in lines and len(lines) >= 2
