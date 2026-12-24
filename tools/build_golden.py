"""Makes ``tests/golden``: circuits, and what LTspice and QSPICE say about them.

Run ``python -m tools.build_golden`` on a computer with both programs. The
tests only need the files that it writes. Never correct those by hand.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from core.analysis.expression import parse_expression
from core.analysis.raw_file import read_raw

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "tests" / "golden"
LTSPICE = Path(r"C:\Program Files\ADI\LTspice\LTspice.exe")
QSPICE = Path(r"C:\Program Files\QSPICE\QSPICE64.exe")
POINTS = 101  # how many places on the axis are compared

# As exact as the three programs can be, so that the models are what is compared.
_EXACT = ".options reltol=1e-6 abstol=1e-13 vntol=1e-8 chgtol=1e-16"

_D = ".model D1N D(Is=2.52n Rs=.568 N=1.752 Cjo=4p M=.4 tt=20n)"
_NPN = ".model QN NPN(Is=14.34f Bf=200 Vaf=74 Ikf=.28 Ise=14.34f Ne=1.307 Br=6 Rb=10 Rc=1 Cje=22p Cjc=7.3p Tf=411p Tr=46n)"
_PNP = ".model QP PNP(Is=650f Bf=180 Vaf=115 Ikf=1 Br=3.5 Rb=10 Rc=.7 Cje=20p Cjc=14p Tf=600p Tr=111n)"
_NMOS = ".model MN NMOS(Level=1 Vto=1 Kp=200u Lambda=.01 Gamma=.4 Phi=.7 Cgso=.2n Cgdo=.2n)"
_PMOS = ".model MP PMOS(Level=1 Vto=-1 Kp=80u Lambda=.02 Gamma=.4 Phi=.7 Cgso=.2n Cgdo=.2n)"
_OPAMP = """.subckt OA p n out
Rin p n 2Meg
G1 0 a p n 1m
R1 a 0 100Meg
C1 a 0 159.155p
E1 b 0 a 0 1
Ro b out 50
.ends"""


@dataclass(frozen=True)
class Golden:
    """A circuit, and what to compare."""

    name: str
    body: str
    signals: tuple[str, ...]
    note: str = ""  # why QSPICE is left out


def _golden(name: str, signals: str, body: str, note: str = "") -> Golden:
    return Golden(name, body.strip(), tuple(signals.split()), note)


CIRCUITS = (
    # Passive parts
    _golden("rc_step", "V(out) I(V1)", "V1 in 0 PULSE(0 5 10u 1u 1u 1 2)\nR1 in out 1k\nC1 out 0 100n\n.tran 0 1m 0 .5u"),
    _golden("rc_sine", "V(out)", "V1 in 0 SINE(1 2 1k)\nR1 in out 1.5k\nC1 out 0 100n\n.tran 0 3m 0 1u"),
    _golden("rc_ac", "V(out)", "V1 in 0 AC 1\nR1 in out 1k\nC1 out 0 100n\n.ac dec 50 10 1Meg"),
    _golden("rl_step", "V(b) I(L1)", "V1 a 0 PULSE(0 10 10u 1u 1u 1 2)\nR1 a b 1k\nL1 b 0 100m\n.tran 0 1m 0 .5u"),
    _golden("rlc_ringing", "V(out)", "V1 a 0 PULSE(0 1 10u 1u 1u 1 2)\nR1 a b 100\nL1 b out 10m\nC1 out 0 100n\n.tran 0 1m 0 .2u"),
    _golden("rlc_ac", "V(out)", "V1 a 0 AC 1\nR1 a b 100\nL1 b out 10m\nC1 out 0 100n\n.ac dec 100 100 100k"),
    _golden("twin_t", "V(out)", "V1 a 0 AC 1\nR1 a b 10k\nR2 b out 10k\nC3 b 0 32n\nC1 a c 16n\nC2 c out 16n\nR3 c 0 5k\nRL out 0 1Meg\n.ac dec 100 10 100k"),
    _golden("butterworth5", "V(out)", "V1 a 0 AC 1\nRs a b 1k\nC1 b 0 98.36n\nL1 b c 257.5m\nC2 c 0 318.3n\nL2 c out 257.5m\nC3 out 0 98.36n\nRL out 0 1k\n.ac dec 50 10 20k"),
    _golden("transformer", "V(sec) I(L1)", "V1 a 0 SINE(0 10 1k)\nR1 a p 50\nL1 p 0 10m\nL2 sec 0 40m\nK1 L1 L2 .98\nRL sec 0 1k\n.tran 0 3m 0 1u"),
    _golden("line_mismatch", "V(far)", "V1 a 0 PULSE(0 2 5n 6n 6n 40n 1)\nRs a near 50\nT1 near 0 far 0 Z0=50 Td=10n\nRL far 0 150\n.tran 0 100n 0 .02n"),
    _golden("initial_charge", "V(c)", "C1 c 0 1u IC=5\nR1 c 0 1k\n.tran 0 5m 0 5u uic"),
    # Operating point and sweeps
    _golden("bridge_dc", "V(l) V(r)", "V1 a 0 0\nR1 a l 1k\nR2 l 0 2k\nR3 a r 3k\nR4 r 0 1.5k\nR5 l r 470\n.dc V1 -10 10 .1"),
    _golden("diode_dc", "V(d) I(V1)", f"V1 a 0 0\nR1 a d 100\nD1 d 0 D1N\n{_D}\n.dc V1 -5 5 .05"),
    _golden("diode_cold", "V(d)", f"V1 a 0 0\nR1 a d 100\nD1 d 0 D1N\n{_D}\n.temp -40\n.dc V1 0 5 .05"),
    _golden("diode_hot", "V(d)", f"V1 a 0 0\nR1 a d 100\nD1 d 0 D1N\n{_D}\n.temp 125\n.dc V1 0 5 .05"),
    _golden("zener_dc", "V(z)", "V1 a 0 0\nR1 a z 470\nD1 0 z DZ\n.model DZ D(Is=1f Rs=2 Bv=5.1 Ibv=5m)\n.dc V1 0 20 .2"),
    _golden("bjt_transfer", "V(c) I(Vcc)", f"Vcc p 0 10\nVb b 0 0\nRb b x 10k\nRc p c 1k\nQ1 c x 0 QN\n{_NPN}\n.dc Vb 0 3 .02"),
    _golden("bjt_output", "I(Vc)", f"Vc c 0 0\nIb 0 b 20u\nQ1 c b 0 QN\n{_NPN}\n.dc Vc .1 12 .1"),
    _golden("mos_transfer", "V(d)", f"Vdd p 0 5\nVg g 0 0\nRd p d 10k\nM1 d g 0 0 MN W=10u L=1u\n{_NMOS}\n.dc Vg 0 5 .05"),
    _golden("mos_output", "I(Vd)", f"Vd d 0 0\nVg g 0 3\nM1 d g 0 0 MN W=10u L=1u\n{_NMOS}\n.dc Vd 0 5 .05"),
    _golden("jfet_transfer", "I(Vd)", "Vd d 0 10\nVg g 0 0\nJ1 d g 0 JN\n.model JN NJF(Vto=-3 Beta=1.3m Lambda=2m Is=33f)\n.dc Vg -4 0 .05"),
    _golden("cmos_vtc", "V(out)", f"Vdd p 0 5\nVi in 0 0\nM1 out in 0 0 MN W=10u L=1u\nM2 out in p p MP W=25u L=1u\nRL out 0 10Meg\n{_NMOS}\n{_PMOS}\n.dc Vi 0 5 .05"),
    # Diodes
    _golden("half_wave", "V(out)", f"V1 a 0 SINE(0 10 1k)\nD1 a out D1N\nR1 out 0 1k\n{_D}\n.tran 0 3m 0 .5u"),
    _golden("bridge_rectifier", "V(p,n)", f"V1 a b SINE(0 15 50)\nD1 a p D1N\nD2 b p D1N\nD3 n a D1N\nD4 n b D1N\nC1 p n 47u\nRL p n 1k\nRg n 0 1Meg\n{_D}\n.tran 0 60m 0 10u"),
    _golden("clipper", "V(out)", f"V1 a 0 SINE(0 5 1k)\nR1 a out 2.2k\nD1 out 0 D1N\nD2 0 out D1N\n{_D}\n.tran 0 2m 0 .5u"),
    _golden("clamp", "V(out)", f"V1 a 0 SINE(0 5 1k)\nC1 a out 1u\nD1 0 out D1N\nR1 out 0 100k\n{_D}\n.tran 0 5m 0 1u"),
    _golden("doubler", "V(out)", f"V1 a 0 SINE(0 5 10k)\nC1 a b 1u\nD1 0 b D1N\nD2 b out D1N\nC2 out 0 1u\nRL out 0 10k\n{_D}\n.tran 0 2m 0 .2u"),
    _golden("diode_recovery", "V(d)", f"V1 a 0 PULSE(5 -5 .5u 50n 50n 1 2)\nR1 a d 5k\nD1 d 0 DT\n.model DT D(Is=2.52n Rs=.568 N=1.752 Cjo=40p M=.4 tt=500n)\n.tran 0 5u 0 1n",
            "the diodes of QSPICE recover a little differently from those of LTspice and ngspice"),
    # Transistors
    _golden("ce_amplifier", "V(out)", f"Vcc p 0 12\nV1 in 0 SINE(0 10m 1k)\nC1 in b 10u\nR1 p b 47k\nR2 b 0 10k\nRc p c 4.7k\nRe e 0 1k\nCe e 0 100u\nQ1 c b e QN\nC2 c out 1u\nRL out 0 47k\n{_NPN}\n.tran 0 5m 0 2u"),
    _golden("ce_amplifier_ac", "V(out)", f"Vcc p 0 12\nV1 in 0 AC 1\nC1 in b 10u\nR1 p b 47k\nR2 b 0 10k\nRc p c 4.7k\nRe e 0 1k\nCe e 0 100u\nQ1 c b e QN\nC2 c out 1u\nRL out 0 47k\n{_NPN}\n.ac dec 30 1 100Meg"),
    _golden("push_pull", "V(out)", f"Vp p 0 12\nVn n 0 -12\nV1 in 0 SINE(0 5 1k)\nQ1 p in out QN\nQ2 n in out QP\nRL out 0 100\n{_NPN}\n{_PNP}\n.tran 0 2m 0 .5u"),
    _golden("differential_pair", "V(c1) V(c2)", f"Vp p 0 12\nVn n 0 -12\nV1 b1 0 0\nR1 p c1 10k\nR2 p c2 10k\nQ1 c1 b1 e QN\nQ2 c2 0 e QN\nRt e n 11k\n{_NPN}\n.dc V1 -.2 .2 .002"),
    _golden("current_mirror", "I(Vo)", f"Vp p 0 10\nVo o 0 5\nR1 p b 9.3k\nQ1 b b 0 QN\nQ2 o b 0 QN\n{_NPN}\n.dc Vo .3 10 .1"),
    _golden("bjt_switch", "V(c)", f"Vcc p 0 5\nV1 a 0 PULSE(0 5 .2u 10n 10n 1u 3u)\nR1 a b 4.7k\nRc p c 1k\nQ1 c b 0 QN\n{_NPN}\n.tran 0 3u 0 1n"),
    _golden("source_follower", "V(s)", f"Vdd p 0 10\nV1 g 0 SINE(5 1 10k)\nM1 p g s s MN W=100u L=1u\nRs s 0 2.2k\n{_NMOS}\n.tran 0 300u 0 .1u"),
    _golden("cmos_inverter", "V(out)", f"Vdd p 0 5\nV1 in 0 PULSE(0 5 5n 2n 2n 20n 50n)\nM1 out in 0 0 MN W=10u L=1u\nM2 out in p p MP W=25u L=1u\nCL out 0 1p\n{_NMOS}\n{_PMOS}\n.tran 0 50n 0 .02n"),
    _golden("mos_amplifier_ac", "V(d)", f"Vdd p 0 10\nVg g 0 2 AC 1\nRg g x 10k\nRd p d 5k\nM1 d x 0 0 MN W=10u L=1u\n{_NMOS}\n.ac dec 30 1k 1G"),
    _golden("jfet_amplifier", "V(d)", "Vdd p 0 15\nV1 g 0 SINE(0 .1 1k)\nRd p d 2.2k\nRs s 0 470\nCs s 0 100u\nJ1 d g s JN\n.model JN NJF(Vto=-3 Beta=1.3m Lambda=2m Is=33f Cgs=3p Cgd=1.6p)\n.tran 0 4m 0 1u"),
    # Amplifiers
    _golden("inverting", "V(out)", f"V1 in 0 SINE(0 .1 10k)\nR1 in n 1k\nR2 n out 10k\nX1 0 n out OA\n{_OPAMP}\n.tran 0 300u 0 .1u"),
    _golden("inverting_ac", "V(out)", f"V1 in 0 AC 1\nR1 in n 1k\nR2 n out 10k\nX1 0 n out OA\n{_OPAMP}\n.ac dec 30 10 10Meg"),
    _golden("sallen_key", "V(out)", f"V1 in 0 AC 1\nR1 in a 10k\nR2 a p 10k\nC1 a out 2.2n\nC2 p 0 1n\nX1 p out out OA\n{_OPAMP}\n.ac dec 50 100 1Meg"),
    _golden("integrator", "V(out)", f"V1 in 0 PULSE(-1 1 0 1u 1u 499u 1m)\nR1 in n 10k\nC1 n out 100n\nRf n out 1Meg\nX1 0 n out OA\n{_OPAMP}\n.tran 0 3m 0 1u"),
    # Sources
    _golden("source_pwl", "V(out)", "V1 a 0 PWL(0 0 1m 5 2m -2 3m -2 4m 0)\nR1 a out 1k\nC1 out 0 10n\n.tran 0 5m 0 2u"),
    _golden("source_exp", "V(a)", "V1 a 0 EXP(0 5 .1m .2m 1m .3m)\nR1 a 0 1k\n.tran 0 3m 0 .1u",
            "the EXP source of QSPICE does not follow the usual formula, which LTspice and ngspice do"),
    _golden("source_sffm", "V(a)", "V1 a 0 SFFM(0 1 10k 5 1k)\nR1 a 0 1k\n.tran 0 1m 0 .1u"),
    _golden("source_damped_sine", "V(a)", "V1 a 0 SINE(0 1 1k .5m 500)\nR1 a 0 1k\n.tran 0 5m 0 1u"),
    _golden("current_pulse", "V(a)", "I1 0 a PULSE(0 1m 10u 1u 1u 200u 500u)\nR1 a 0 1k\nC1 a 0 10n\n.tran 0 1m 0 .5u"),
    _golden("controlled_sources", "V(e) V(g) V(f) V(h)", "V1 a 0 SINE(0 1 1k)\nVs a b 0\nR1 b 0 1k\nE1 e 0 a 0 2\nRe e 0 1k\nG1 0 g a 0 1m\nRg g 0 2k\nF1 0 f Vs 3\nRf f 0 1k\nH1 h 0 Vs 500\nRh h 0 1k\n.tran 0 2m 0 1u"),
    _golden("behavioral", "V(m) V(q)", "V1 a 0 SINE(0 2 1k)\nV2 b 0 SINE(1 1 5k)\nR1 a 0 1k\nR2 b 0 1k\nB1 m 0 V=V(a)*V(b)\nRm m 0 1k\nB2 q 0 V=tanh(V(a))*exp(-abs(V(b)))+sqrt(4+V(a))\nRq q 0 1k\n.tran 0 2m 0 .5u"),
    # Parameters and subcircuits
    _golden("parameters", "V(out)", ".param f=2k R={1/(2*pi*f*10n)}\nV1 in 0 SINE(0 1 {f})\nR1 in out {R}\nC1 out 0 10n\n.tran 0 2m 0 .5u"),
    _golden("nested_subcircuits", "V(out)", "V1 in 0 AC 1\nX1 in out two PARAMS: r=2k\n.subckt two a b PARAMS: r=1k\nX1 a m one PARAMS: r={r}\nX2 m b one PARAMS: r={r*10}\n.ends\n.subckt one a b PARAMS: r=1k\nR1 a b {r}\nC1 b 0 10n\n.ends\n.ac dec 30 10 1Meg"),
    # Power supplies
    _golden("buck_averaged", "V(out) I(L1)", "V1 in 0 PULSE(0 12 0 50n 50n 4.95u 10u)\nL1 in out 100u\nC1 out x 47u\nResr x 0 50m\nRL out 0 5\n.tran 0 1m 0 .05u"),
    _golden("buck_diode", "V(out) I(L1)", f"V1 in 0 12\nVg g 0 PULSE(0 1 0 100n 100n 3.9u 10u)\nBs in sw I=V(in,sw)*(1u+10*V(g))\nD1 0 sw DS\nL1 sw out 100u\nC1 out 0 47u\nRL out 0 5\n.model DS D(Is=1u Rs=20m N=1.05 Cjo=200p)\n.tran 0 1m 0 .02u"),
    _golden("emitter_follower_regulator", "V(out)", f"V1 in 0 SINE(15 2 100)\nR1 in z 1k\nD1 0 z DZ\nQ1 in z out QN\nRL out 0 220\n.model DZ D(Is=1f Rs=5 Bv=9.1 Ibv=5m)\n{_NPN}\n.tran 0 20m 0 5u"),
)  # fmt: skip


def deck(circuit: Golden) -> str:
    """Return the file that all three programs read."""
    return f"* {circuit.name}\n{circuit.body}\n{_EXACT}\n.end\n"


def sample(path: Path, signals: tuple[str, ...], axis: np.ndarray[Any, Any] | None = None) -> tuple[Any, dict[str, Any]]:
    """Return the axis and the signals of a result file, at ``POINTS`` places."""
    data = max(read_raw(path), key=len)
    x = np.asarray(data.x(data.first, len(data)), dtype=float)
    if axis is None:
        is_ac = data.analysis.lower().startswith(".ac") or data.x_name.lower().startswith("freq")
        if is_ac:
            axis = np.geomspace(x[0], x[-1], POINTS)
        elif data.x_name.lower() == "time":  # not where a source has a corner, which are at round numbers
            axis = x[0] + (x[-1] - x[0]) * (np.arange(POINTS) + 0.37) / POINTS
        else:
            axis = np.linspace(x[0], x[-1], POINTS)
    return axis, {name: at(axis, x, np.asarray(parse_expression(name).evaluate(data, data.first, len(data)))) for name in signals}


def at(axis: np.ndarray[Any, Any], x: np.ndarray[Any, Any], y: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    """Return a signal at other places on the axis."""
    if np.iscomplexobj(y):  # a frequency response is smooth in decibels and in phase
        at_log = np.log(axis)
        return np.asarray(np.exp(np.interp(at_log, np.log(x), np.log(np.abs(y))) + 1j * np.interp(at_log, np.log(x), np.unwrap(np.angle(y)))))
    return np.asarray(np.interp(axis, x, y))


def deviation(found: np.ndarray[Any, Any], expected: np.ndarray[Any, Any]) -> float:
    """Return the largest difference, as a part of the largest value; for a frequency response at each frequency by itself."""
    if np.iscomplexobj(expected):
        # Below a millionth of the largest there is only rounding.
        return float(np.max(np.abs(found - expected) / np.maximum(np.abs(expected), 1e-6 * np.abs(expected).max())))
    return float(np.max(np.abs(found - expected)) / np.abs(expected).max())


def _ltspice(folder: Path, circuit: Golden) -> Path:
    path = folder / f"{circuit.name}.cir"
    path.write_text(deck(circuit).replace(".end\n", ".options plotwinsize=0 numdgt=15\n.end\n").replace(".ends", ".ENDS"), "utf-8")
    subprocess.run([str(LTSPICE), "-b", path.name], cwd=folder, timeout=60, check=False)
    return path.with_suffix(".raw")


def _qspice(folder: Path, circuit: Golden) -> Path:
    path = folder / f"{circuit.name}_q.cir"
    path.write_text(deck(circuit), "utf-8")
    raw = path.with_suffix(".qraw")
    subprocess.run([str(QSPICE), path.name, "-r", raw.name], cwd=folder, timeout=60, check=False, capture_output=True)
    return raw


def _pack(values: np.ndarray[Any, Any]) -> list[Any]:
    if np.iscomplexobj(values):
        return [[float(f"{v.real:.9g}"), float(f"{v.imag:.9g}")] for v in values]
    return [float(f"{v:.9g}") for v in values]


def _facit(folder: Path, circuit: Golden) -> dict[str, Any]:
    result: dict[str, Any] = {"signals": list(circuit.signals)}
    axis = None
    if circuit.note:
        result["note"] = circuit.note
    for name, run in (("ltspice", _ltspice), ("qspice", _qspice)):
        if name == "qspice" and circuit.note:
            continue
        try:
            axis, values = sample(run(folder, circuit), circuit.signals, axis)
        except Exception as exc:  # noqa: BLE001 - told, and the other program may do
            print(f"{circuit.name}: {name}: {exc}", file=sys.stderr)
            continue
        result["x"] = [float(f"{v:.12g}") for v in axis]
        result[name] = {signal: _pack(value) for signal, value in values.items()}
    return result


def main() -> int:
    """Write the files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="*", default=[], help="names of circuits")
    chosen = [item for item in CIRCUITS if not (only := parser.parse_args().only) or item.name in only]
    FOLDER.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(4) as pool:
        for circuit, facit in zip(chosen, pool.map(lambda item: _facit(Path(folder), item), chosen)):
            (FOLDER / f"{circuit.name}.cir").write_text(deck(circuit), "utf-8", newline="\n")
            (FOLDER / f"{circuit.name}.json").write_text(json.dumps(facit, separators=(",", ":")) + "\n", "utf-8", newline="\n")
    print(f"{len(chosen)} circuits in {FOLDER}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
