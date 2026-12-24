"""Makes SPICE models from the figures in a data sheet.

The curves of these models have no jumps, but they are approximations: they are
right at the points that are given, and typical elsewhere.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from core.models import ModelError, format_spice_value, parse_spice_value

_VT = 0.025865  # volts at 27 degrees


class MakerError(ModelError):
    """Figures that no part can have."""


def _card(name: str, kind: str, values: Mapping[str, float | str]) -> str:
    inside = " ".join(f"{key}={value if isinstance(value, str) else format_spice_value(value, 5)}" for key, value in values.items())
    return f".model {name} {kind}({inside})"


def _check(is_right: bool, message: str) -> None:
    if not is_right:
        raise MakerError(message)


def diode(
    name: str, vf: float, i_f: float, vf_high: float = 0, if_high: float = 0, breakdown: float = 0,
    capacitance: float = 0, recovery: float = 0, emission: float = 0,
) -> str:  # fmt: skip
    """Make a diode from one or two points of its forward curve.

    Args:
        vf, i_f: A point at a low or moderate current.
        vf_high, if_high: A point at a high current, which gives the resistance.
        breakdown: The highest reverse voltage.
        capacitance: At 0 V.
        recovery: The reverse recovery time.
        emission: The ideality factor; guessed from the voltage if 0.
    """
    _check(vf > 0 and i_f > 0, "the forward voltage and current must be positive")
    n = emission or (1.8 if vf > 0.5 else 1.3 if vf > 0.3 else 1.05)
    resistance = 0.05 * vf / i_f
    if vf_high and if_high:
        _check(if_high > i_f and vf_high > vf, "the second point must have a higher voltage and current")
        step = n * _VT * math.log(if_high / i_f)
        if step > vf_high - vf:  # steeper than this ideality allows
            n, step = max(1.0, 0.95 * (vf_high - vf) / (_VT * math.log(if_high / i_f))), 0.0
            step = n * _VT * math.log(if_high / i_f)
        resistance = max((vf_high - vf - step) / (if_high - i_f), 1e-4)
    saturation = i_f / math.expm1((vf - i_f * resistance) / (n * _VT))
    is_schottky = vf < 0.5
    values: dict[str, float | str] = {"IS": saturation, "N": n, "RS": resistance, "CJO": capacitance or 1e-12, "M": 0.4}
    values |= {"VJ": 0.5, "EG": 0.69, "XTI": 2.0} if is_schottky else {"VJ": 0.7}
    if recovery:
        values["TT"] = recovery / math.log(2)  # when forward and reverse current are equal
    if breakdown:
        values |= {"BV": breakdown, "IBV": max(10e-6, 10 * saturation)}
    return _card(name, "D", values)


def zener(name: str, vz: float, iz: float = 5e-3, zz: float = 0, capacitance: float = 0) -> str:
    """Make a Zener diode with the given voltage and slope resistance at ``iz``."""
    _check(vz > 0 and iz > 0, "the Zener voltage and current must be positive")
    zz = zz or max(5.0, 0.4 / iz * abs(vz - 6.5) / vz)
    resistance = min(0.1 * zz, 1.0)
    factor = max(1.0, (zz - resistance) * iz / _VT)
    values: dict[str, float | str] = {
        "IS": 1e-14, "RS": resistance, "CJO": capacitance or 400e-12 / vz**0.7, "BV": vz - iz * resistance, "IBV": iz,
        "NBV": factor,
    }  # fmt: skip
    return _card(name, "D", values)


def varicap(name: str, c1: float, v1: float, c2: float, v2: float, breakdown: float = 30, resistance: float = 0.5) -> str:
    """Make a capacitance diode from two points of its curve."""
    _check(c1 > c2 > 0 and 0 <= v1 < v2, "the capacitance must fall when the reverse voltage rises")
    potential = 0.75
    slope = math.log(c1 / c2) / math.log((1 + v2 / potential) / (1 + v1 / potential))
    while slope > 0.9 and potential > 0.1:  # ngspice takes M up to 0.9
        potential *= 0.9
        slope = math.log(c1 / c2) / math.log((1 + v2 / potential) / (1 + v1 / potential))
    if slope > 0.9:  # a hyperabrupt junction; its capacitance falls exponentially
        rate = math.log(c1 / c2) / (v2 - v1)
        reverse = f"min(max(V(k,a),0),{format_spice_value(breakdown)})"
        return "\n".join((
            f".subckt {name} a k",
            f"R1 a i {format_spice_value(resistance)}",
            f"C1 i k C='{format_spice_value(c1 * math.exp(rate * v1), 5)}*exp(-{format_spice_value(rate, 5)}*{reverse})'",
            "D1 i k JUNCTION",
            f".model JUNCTION D(IS=1e-14 CJO=1f BV={format_spice_value(breakdown)} IBV=10u)",
            ".ends",
        ))  # fmt: skip
    values: dict[str, float | str] = {"IS": 1e-14, "RS": resistance, "CJO": c1 * (1 + v1 / potential) ** slope,
                                      "VJ": potential, "M": slope, "BV": breakdown, "IBV": 10e-6}  # fmt: skip
    return _card(name, "D", values)


def bipolar(
    name: str, kind: str, hfe: float, ft: float, i_max: float, v_max: float, cob: float, cib: float = 0
) -> str:
    """Make a bipolar transistor.

    Args:
        kind: ``NPN`` or ``PNP``.
        hfe: The current gain at a moderate current.
        ft: The transition frequency.
        i_max, v_max: The highest collector current, and voltage to the emitter.
        cob, cib: The capacitance from base to collector at 10 V, and to the emitter at 0.5 V.
    """
    _check(kind.upper() in ("NPN", "PNP"), "the type must be NPN or PNP")
    _check(min(hfe, ft, i_max, v_max, cob) > 0, "all figures must be positive")
    at_zero = cob * (1 + 10 / 0.6) ** 0.35
    emitter = cib * 0.8 if cib else 2.5 * at_zero
    test = i_max / 10
    transit = 1 / (2 * math.pi * ft) - _VT / test * (emitter * 1.5 + cob)
    values: dict[str, float | str] = {
        "IS": max(1e-16, i_max * 1e-13), "BF": hfe * 1.1, "BR": 4, "VAF": max(20.0, min(150.0, 1.5 * v_max)),
        "IKF": 1.5 * i_max, "ISE": max(1e-16, i_max * 1e-13), "NE": 2, "RB": 1 / i_max**0.6 * 1.5, "RE": 0.02 / i_max,
        "RC": 0.05 / i_max, "CJC": at_zero, "VJC": 0.6, "MJC": 0.35, "CJE": emitter, "VJE": 0.7, "MJE": 0.35,
        "TF": max(transit, 0.3 / (2 * math.pi * ft)), "TR": 20 / (2 * math.pi * ft), "XTB": 1.5,
    }  # fmt: skip
    return _card(name, kind.upper(), values)


def jfet(name: str, kind: str, idss: float, vgs_off: float, ciss: float = 5e-12, crss: float = 1.5e-12) -> str:
    """Make a JFET; ``kind`` is ``NJF`` or ``PJF``. The sign of ``vgs_off`` does not matter."""
    _check(kind.upper() in ("NJF", "PJF"), "the type must be NJF or PJF")
    _check(idss > 0 and vgs_off != 0, "the current must be positive, and the cut-off voltage not zero")
    _check(ciss > crss > 0, "Ciss includes Crss, so it must be larger")
    values: dict[str, float | str] = {
        "VTO": -abs(vgs_off), "BETA": idss / vgs_off**2, "LAMBDA": 5e-3, "RD": 1, "RS": 1, "IS": 1e-14, "PB": 1,
        "CGS": (ciss - crss) * 1.6, "CGD": crss * 2.5,
    }  # fmt: skip
    return _card(name, kind.upper(), values)


def mosfet(
    name: str, kind: str, vth: float, rds_on: float, vgs: float, v_max: float,
    ciss: float, coss: float, crss: float, qg: float = 0,
) -> str:  # fmt: skip
    """Make a power MOSFET with its body diode; ``kind`` is ``NMOS`` or ``PMOS``.

    Args:
        vth: The threshold voltage.
        rds_on, vgs: The resistance, and the gate voltage it was measured at.
        v_max: The breakdown voltage.
        ciss, coss, crss: The capacitances at 25 V.
        qg: The total gate charge at 10 V.
    """
    _check(kind.upper() in ("NMOS", "PMOS"), "the type must be NMOS or PMOS")
    vth, vgs = abs(vth), abs(vgs)
    _check(vgs > vth > 0, "the gate voltage for Rds(on) must be above the threshold")
    _check(rds_on > 0 and v_max > 0, "the resistance and the voltage must be positive")
    _check(ciss > crss > 0 and coss > crss, "Ciss and Coss include Crss, so they must be larger")
    channel = 0.4 * rds_on
    # The gate charge that is not explained by Ciss is put into the drain, which moves by 25 V.
    most = max(4 * crss, (qg - (ciss - crss) * 10) / 12) if qg else 6 * crss
    sign = 1 if kind.upper() == "NMOS" else -1
    values: dict[str, float | str] = {
        "VTO": sign * vth, "KP": 1 / (channel * (vgs - vth)), "LAMBDA": 5e-3, "RD": 0.5 * rds_on, "RS": 0.1 * rds_on,
        "RG": 3, "CGS": ciss - crss, "CGDMAX": min(most, 200 * crss), "CGDMIN": 0.6 * crss, "A": 0.5,
        "CJO": (coss - crss) * (1 + 25 / 0.8) ** 0.45, "VJ": 0.8, "M": 0.45, "IS": 1e-12, "RB": 0.3 * rds_on,
        "TT": 50e-9, "BV": v_max, "IBV": 250e-6,
    }  # fmt: skip
    card = _card(name, "VDMOS", values)
    return card if sign > 0 else card.replace("(", "(pchan ", 1)


def opamp(
    name: str, gbw: float, slew: float, gain_db: float = 100, supply_current: float = 1e-3, offset: float = 0,
    bias: float = 0, output_resistance: float = 50, headroom_high: float = 1.5, headroom_low: float = 1.5,
    current_limit: float = 25e-3,
) -> str:  # fmt: skip
    """Make an operational amplifier with one pole; ports are ``inp inn vcc vee out``.

    Args:
        gbw: The gain-bandwidth product.
        slew: The slew rate in volts per second.
        headroom_high, headroom_low: How near the output gets to the supplies.
    """
    _check(min(gbw, slew, output_resistance, current_limit, supply_current) > 0, "all figures must be positive")
    c = 100e-12
    gm, limit = 2 * math.pi * gbw * c, slew * c
    n = {key: format_spice_value(value, 5) for key, value in {
        "gm": gm, "limit": limit, "c": c, "r": 10 ** (gain_db / 20) / gm, "offset": offset, "bias": bias,
        "ro": output_resistance, "top": headroom_high, "low": headroom_low, "iq": supply_current, "io": current_limit,
    }.items()}  # fmt: skip
    clamp = format_spice_value(20 * max(limit, gm), 5)
    return f"""\
.subckt {name} inp inn vcc vee out
Rin inp inn 10meg
Ibp inp vee {n["bias"]}
Ibn inn vee {n["bias"]}
Bgm 0 x I={n["limit"]}*tanh({n["gm"]}*(V(inp,inn)+{n["offset"]})/{n["limit"]})
Rx x 0 {n["r"]}
Cx x 0 {n["c"]}
Bclamp x 0 I={clamp}*(max(V(x)-V(vcc)+{n["top"]},0)+min(V(x)-V(vee)-{n["low"]},0))
Bout 0 o I={n["io"]}*tanh((V(x)-V(o))/({n["ro"]}*{n["io"]}))
Rout o 0 1g
Vout o out 0
Bpos vcc 0 I=max(I(Vout),0)
Bneg 0 vee I=max(-I(Vout),0)
Iq vcc vee {n["iq"]}
.ends"""


# --------------------------------------------------------------------------- #
# For the dialog
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Figure:
    """A figure to ask for."""

    key: str
    title: str
    default: str
    is_optional: bool = False


@dataclass(frozen=True)
class Maker:
    """A kind of part that can be made; ``fixed`` are arguments that are not asked for."""

    title: str
    symbol: str
    make: Callable[..., str]
    figures: tuple[Figure, ...]
    fixed: tuple[str, ...] = ()

    def build(self, name: str, texts: Mapping[str, str]) -> str:
        """Return the model.

        Raises:
            MakerError: if a figure is missing or impossible.
        """
        _check(bool(name) and not any(char in name for char in " \t()=,"), "the part needs a name without spaces")
        values: dict[str, float] = {}
        for figure in self.figures:
            text = texts.get(figure.key, "").strip()
            if not text:
                _check(figure.is_optional, f"{figure.title} is missing")
                continue
            try:
                values[figure.key] = parse_spice_value(text)
            except ValueError as exc:
                raise MakerError(f"{figure.title}: {text!r} is not a number such as 4.7k") from exc
            _check(math.isfinite(values[figure.key]), f"{figure.title}: the number is too large")
        return self.make(name, *self.fixed, **values)


def _figures(*items: tuple[str, str, str]) -> tuple[Figure, ...]:
    """A title that ends in ``?`` is optional."""
    return tuple(Figure(key, title.rstrip("?"), default, title.endswith("?")) for key, title, default in items)


_BIPOLAR = _figures(("hfe", "Current gain hFE", "200"), ("ft", "Transition frequency fT (Hz)", "200meg"),
                    ("i_max", "Highest collector current (A)", "200m"), ("v_max", "Highest voltage VCEO (V)", "40"),
                    ("cob", "Output capacitance Cob (F)", "4p"), ("cib", "Input capacitance Cib (F)?", ""))  # fmt: skip
_JFET = _figures(("idss", "Drain current IDSS (A)", "10m"), ("vgs_off", "Cut-off voltage VGS(off) (V)", "3"),
                 ("ciss", "Input capacitance Ciss (F)", "5p"), ("crss", "Reverse capacitance Crss (F)", "1.5p"))  # fmt: skip
_MOSFET = _figures(("vth", "Threshold voltage VGS(th) (V)", "3"), ("rds_on", "On-resistance RDS(on) (ohm)", "44m"),
                   ("vgs", "at gate voltage (V)", "10"), ("v_max", "Highest voltage VDSS (V)", "100"),
                   ("ciss", "Input capacitance Ciss (F)", "1960p"), ("coss", "Output capacitance Coss (F)", "250p"),
                   ("crss", "Reverse capacitance Crss (F)", "40p"), ("qg", "Total gate charge Qg (C)?", "71n"))  # fmt: skip
MAKERS: tuple[Maker, ...] = (
    Maker("Diode", "diode", diode, _figures(
        ("vf", "Forward voltage VF (V)", "0.62"), ("i_f", "at current (A)", "1m"), ("vf_high", "Second VF (V)?", "1"),
        ("if_high", "at current (A)?", "100m"), ("breakdown", "Highest reverse voltage (V)?", "100"),
        ("capacitance", "Capacitance at 0 V (F)?", "2p"), ("recovery", "Recovery time trr (s)?", "4n"))),
    Maker("Zener diode", "zener", zener, _figures(
        ("vz", "Zener voltage VZ (V)", "5.1"), ("iz", "at current (A)", "5m"), ("zz", "Slope resistance ZZ (ohm)?", "35"),
        ("capacitance", "Capacitance at 0 V (F)?", ""))),
    Maker("Varicap diode", "varicap", varicap, _figures(
        ("c1", "Capacitance (F)", "30p"), ("v1", "at reverse voltage (V)", "3"), ("c2", "Capacitance (F)", "5p"),
        ("v2", "at reverse voltage (V)", "25"), ("breakdown", "Highest reverse voltage (V)?", "30"),
        ("resistance", "Series resistance (ohm)?", "0.5"))),
    Maker("NPN transistor", "npn", bipolar, _BIPOLAR, ("NPN",)),
    Maker("PNP transistor", "pnp", bipolar, _BIPOLAR, ("PNP",)),
    Maker("N-channel JFET", "njf", jfet, _JFET, ("NJF",)),
    Maker("P-channel JFET", "pjf", jfet, _JFET, ("PJF",)),
    Maker("N-channel MOSFET", "nmos", mosfet, _MOSFET, ("NMOS",)),
    Maker("P-channel MOSFET", "pmos", mosfet, _MOSFET, ("PMOS",)),
    Maker("Operational amplifier", "opamp", opamp, _figures(
        ("gbw", "Gain-bandwidth product (Hz)", "3meg"), ("slew", "Slew rate (V/s)", "13meg"),
        ("gain_db", "Open-loop gain (dB)?", "106"), ("supply_current", "Supply current (A)?", "1.4m"),
        ("offset", "Offset voltage (V)?", "0"), ("bias", "Input bias current (A)?", "65p"),
        ("output_resistance", "Output resistance (ohm)?", "50"), ("headroom_high", "Output stays below V+ by (V)?", "1.5"),
        ("headroom_low", "Output stays above V- by (V)?", "1.5"), ("current_limit", "Highest output current (A)?", "25m"))),
)  # fmt: skip