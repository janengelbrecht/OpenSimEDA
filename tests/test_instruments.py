"""Interactive parts and the signal processing of the instruments, without a UI."""

from __future__ import annotations

import io
import json
import math
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest

from core.analysis.bode import Response, bode_deck
from core.analysis.deck import AnalysisError
from core.analysis.scope import Trigger, coupled, cut, decibels, edges, logic_steps, measure, word_at
from core.analysis.spectrum import WINDOWS, distortion, spectrum
from core.engine.background import ANSWER_MARK, parse_answer, serve
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.engine.session import NgspiceSession, RunOptions, SimulationState
from core.engine.waveforms import continued
from core.interactive import (
    SHAPES,
    appearance,
    is_operable,
    meter_reading,
    parse_words,
    template_fields,
    toggled,
    turned,
    wiper_position,
)
from core.live_edit import live_changes
from core.models import (
    Component,
    Netlist,
    NetlistError,
    NetlistGenerator,
    Point,
    Project,
    Schematic,
    symbol_from_dict,
    symbol_to_dict,
)
from core.probing import ProbeMap, evaluate
from core.symbols import BUILTIN_SYMBOLS as S
from tests.fake_ngspice import FakeNgspice

P = Point
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def session() -> Iterator[NgspiceSession]:
    try:
        library = load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    session = NgspiceSession(library)
    yield session
    session.close()


def tied(symbol: str, nets: dict[str, str], value: str | None = None, **params: str) -> tuple[Schematic, Component]:
    """Place a part with a label on each pin."""
    sheet = Schematic("test")
    part = sheet.place(S[symbol], P(0, 0), value=value)
    part.params.update(params)
    for pin, at in part.pin_positions():
        if pin.name in nets:
            sheet.add_label(nets[pin.name], at)
    return sheet, part


def run(session: NgspiceSession, sheet: Schematic, directives: str) -> tuple[Netlist, NgspiceSession]:
    sheet.add_text(directives, P(0, 500))
    netlist = NetlistGenerator(sheet).generate()
    session.load(netlist.lines)
    session.run(RunOptions(save=ProbeMap(sheet, netlist).saved_vectors))
    assert session.wait(20) is SimulationState.FINISHED, session.errors
    return netlist, session


# -- netlist ------------------------------------------------------------------------ #


def test_switch_and_potentiometer_change_only_numbers() -> None:
    sheet, part = tied("switch", {"1": "a", "2": "0"})
    before = NetlistGenerator(sheet).generate()
    part.params = toggled(part)
    changes = live_changes(before, NetlistGenerator(sheet).generate())
    assert changes is not None and [(c.target, c.value) for c in changes] == [("R_S1", 0.01)]

    sheet, part = tied("potentiometer", {"1": "a", "2": "0", "W": "w"}, "20k")
    before = NetlistGenerator(sheet).generate()
    assert "R_RV1_A a w 10000" in before.body
    part.params = turned(part, 0.75)
    changes = live_changes(before, NetlistGenerator(sheet).generate())
    assert changes is not None and [(c.target, c.value) for c in changes] == [("R_RV1_A", 5000), ("R_RV1_B", 15000)]
    assert turned(part, 7)["position"] == "1" and wiper_position(part) == 0.75
    assert is_operable(part) and not is_operable(tied("resistor", {})[1])


@pytest.mark.parametrize("shape", SHAPES)
def test_generator_shape_can_change_live(shape: str) -> None:
    sheet, part = tied("function_generator", {"+": "a", "-": "0"})
    before = NetlistGenerator(sheet).generate()
    part.params["shape"] = shape
    part.params["frequency"] = "2k"
    part.params["offset"] = "0.5"
    changes = live_changes(before, NetlistGenerator(sheet).generate())
    assert changes is not None and {c.parameter for c in changes} == {"sin", "pulse"}
    assert all(c.origin for c in changes)
    numbers = {c.parameter: c.value for c in changes}
    sine, pulse = numbers["sin"], numbers["pulse"]
    assert isinstance(sine, tuple) and isinstance(pulse, tuple)
    assert (sine[1], pulse[1]) == ((1, 0) if shape == "sine" else (0, 1)) and sine[0] == 0.5
    assert pulse[6] == 5e-4 and sum(pulse[3:6]) <= 5e-4 * (1 + 1e-9)


@pytest.mark.parametrize(
    ("symbol", "value", "params", "message"),
    [
        ("function_generator", None, {"shape": "round"}, "shape"),
        ("function_generator", None, {"frequency": "0"}, "frequency"),
        ("potentiometer", "4k7", {}, "4k7"),
        ("multimeter", None, {"mode": "W"}, "mode"),
        ("word_generator", None, {"words": "00 1FF"}, "between"),
        ("word_generator", None, {"words": "xyz"}, "hexadecimal"),
        ("fuse", "-1", {}, "rated current"),
    ],
)
def test_bad_settings_are_reported(symbol: str, value: str | None, params: dict[str, str], message: str) -> None:
    sheet, _ = tied(symbol, {}, value, **params)
    with pytest.raises(NetlistError, match=message):
        NetlistGenerator(sheet).generate()


def test_a_missing_setting_falls_back_to_the_default() -> None:
    sheet, part = tied("multimeter", {})
    part.params.clear()
    assert "R_XMM1 NC_001 NC_002 10000000" in NetlistGenerator(sheet).generate().body
    with pytest.raises(ValueError, match="'mode' is missing"):
        template_fields("multimeter", "", {})


def test_unused_instrument_inputs_give_no_warning() -> None:
    sheet, _ = tied("oscilloscope4", {"A": "x"})
    sheet.place(S["ground"], P(300, 0))
    messages = [item.message for item in NetlistGenerator(sheet).generate().diagnostics]
    assert not [text for text in messages if "XSC1" in text]


def test_appearance_follows_the_setting() -> None:
    _, part = tied("switch", {})
    assert appearance(part) is part.symbol
    part.params = toggled(part)
    closed = appearance(part)
    assert closed is not part.symbol and closed is appearance(part)
    assert len(closed.graphics) == len(part.symbol.graphics) and closed.pins == part.symbol.pins
    _, pot = tied("potentiometer", {})
    pot.params["position"] = "nonsense"
    assert appearance(pot) is pot.symbol


def test_behavior_is_saved_and_optional_in_old_files() -> None:
    data = symbol_to_dict(S["led"])
    assert symbol_from_dict(data) == S["led"]
    del data["behavior"]
    assert symbol_from_dict(data).behavior == ""
    sheet, _ = tied("fuse", {})
    project = Project.from_dict(json.loads(json.dumps(Project.single(sheet).to_dict())))
    assert next(iter(project.root_sheet.components.values())).symbol == S["fuse"]


def test_meter_reading() -> None:
    assert meter_reading("V", 3.0) == 3.0 and meter_reading("A", 2e-3) == pytest.approx(2)
    assert meter_reading("Ohm", 1e-6 * 4700) == pytest.approx(4700, rel=1e-4)
    assert meter_reading("Ohm", 1000.0) == math.inf and meter_reading("Ohm", -1) == math.inf


# -- simulation ------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", [name for name, s in S.items() if s.category in ("Interactive", "Instruments")])
def test_every_part_simulates(session: NgspiceSession, name: str) -> None:
    pins = [pin.name for pin in S[name].ordered_pins]
    sheet, part = tied(name, {pin: "0" if pin == pins[-1] and not name.startswith("word_generator") else f"n{index}" for index, pin in enumerate(pins)})
    add_source(sheet, "n0" if len(pins) > 1 else "x", "DC 1")
    load = sheet.place(S["resistor"], P(200, 100), value="1k")
    sheet.add_label("n1", load.pin_position(1))
    sheet.add_label("0", load.pin_position(2))
    if name in ("function_generator", "word_generator", "word_generator16", "fra"):  # two sources must not be in parallel
        sheet.components.pop(next(c.id for c in sheet.components.values() if c.reference == "V1"))
    run(session, sheet, ".tran 10u 1m")
    assert len(session.plots[-1]) > 10


def add_source(sheet: Schematic, net: str, value: str) -> None:
    source = sheet.place(S["voltage"], P(300, 0), value=value)
    sheet.add_label(net, source.pin_position(1))
    sheet.add_label("0", source.pin_position(2))


def test_fuse_blows_after_a_time_that_depends_on_the_current(session: NgspiceSession) -> None:
    times = []
    for volts in ("0.9", "2", "4"):
        sheet, part = tied("fuse", {"1": "in", "2": "out"})
        add_source(sheet, "in", f"DC {volts}")
        load = sheet.place(S["resistor"], P(200, 100), value="1")
        sheet.add_label("out", load.pin_position(1))
        sheet.add_label("0", load.pin_position(2))
        netlist, _ = run(session, sheet, ".tran 50u 20m")
        plot = session.plots[-1]
        heat, current = plot.read("f1_heat"), plot.read("v_f1#branch")
        terms = ProbeMap(sheet, netlist).pin_current(part.id, 1)
        assert terms == (("v_f1#branch", 1),)
        blown = np.flatnonzero(heat > 0.5)
        times.append(plot.read("time")[blown[0]] if len(blown) else math.inf)
        assert abs(current[-1]) < 1e-6 if len(blown) else current[-1] == pytest.approx(0.9, rel=0.02)
    assert times[0] == math.inf and times[2] < times[1] < 5e-3


@pytest.mark.parametrize("volts", ["1", "24", "325"])
def test_fuse_survives_a_dead_short(session: NgspiceSession, volts: str) -> None:
    sheet, _ = tied("fuse", {"1": "in", "2": "0"})
    add_source(sheet, "in", f"SIN(0 {volts} 50)")
    run(session, sheet, ".tran 50u 40m")
    plot = session.plots[-1]
    assert plot.read("f1_heat")[-1] == pytest.approx(2, abs=0.05) and abs(plot.read("v_f1#branch")[-1]) < 1e-5


def test_generator_gives_the_drawn_waveform(session: NgspiceSession) -> None:
    for shape, rms in (("sine", 2 / math.sqrt(2)), ("square", 2.0), ("triangle", 2 / math.sqrt(3)), ("sawtooth", 2 / math.sqrt(3))):
        sheet, _ = tied("function_generator", {"+": "a", "-": "0"}, shape=shape, amplitude="2", offset="1")
        run(session, sheet, ".tran 2u 5m 0 2u")
        reading = measure(session.plots[-1].read("time"), session.plots[-1].read("a"))
        assert reading.frequency == pytest.approx(1000, rel=1e-3), shape
        assert reading.ac_rms == pytest.approx(rms, rel=0.01) and reading.mean == pytest.approx(1, abs=0.02)


@pytest.mark.parametrize("shape", ["sine", "triangle"])
def test_frequency_changes_without_a_jump(session: NgspiceSession, shape: str) -> None:
    sheet, part = tied("function_generator", {"+": "a", "-": "0"}, shape=shape, frequency="50")
    sheet.add_text(".tran 100u 0.6 0 100u", P(0, 500))
    netlist = NetlistGenerator(sheet).generate()
    session.load(netlist.lines)
    session.run(RunOptions(speed=1))
    for frequency in ("83", "31", "120"):
        time.sleep(0.07)
        part.params["frequency"] = frequency
        previous, netlist = netlist, NetlistGenerator(sheet).generate()
        changes = live_changes(previous, netlist)
        assert changes and session.alter(changes) == []
    assert session.wait(5) is SimulationState.FINISHED
    t, y = session.plots[-1].read("time"), session.plots[-1].read("a")
    slope = 2 * math.pi * 120 if shape == "sine" else 4 * 120
    assert np.max(np.abs(np.diff(y)) - 1.05 * slope * np.diff(t)) < 1e-3, "the signal jumps"
    last = t > t[-1] - 0.1
    assert measure(t[last], y[last]).frequency == pytest.approx(120, rel=1e-3)


def test_word_generator_and_logic_levels(session: NgspiceSession) -> None:
    sheet, _ = tied("word_generator", {f"D{bit}": f"d{bit}" for bit in range(8)} | {"CLK": "clk"}, words="01 82 FF 00")
    sheet.place(S["ground"], P(500, 0))
    run(session, sheet, ".tran 10u 8m")
    plot = session.plots[-1]
    t, lines = plot.read("time"), [plot.read(f"d{bit}") for bit in range(8)]
    words = [word_at(t, lines, 2.5, (slot + 0.5) * 1e-3) for slot in range(8)]
    assert words == [0x01, 0x82, 0xFF, 0x00] * 2
    rises, _ = edges(t, plot.read("clk") - 2.5)
    assert np.allclose(rises, np.arange(8) * 1e-3 + 0.5e-3, atol=2e-6)


def test_multimeter_measures_resistance(session: NgspiceSession) -> None:
    sheet, _ = tied("multimeter", {"+": "a", "-": "0"}, mode="Ohm")
    load = sheet.place(S["resistor"], P(200, 0), value="3.3k")
    sheet.add_label("a", load.pin_position(1))
    sheet.add_label("0", load.pin_position(2))
    run(session, sheet, ".op")
    assert meter_reading("Ohm", float(session.plots[-1].read("a")[-1])) == pytest.approx(3300, rel=1e-4)


@pytest.mark.parametrize(("symbol", "lit"), [("seven_segment", "ab"), ("seven_segment_ca", "cdefgdp")])
def test_segment_currents(session: NgspiceSession, symbol: str, lit: str) -> None:
    nets = {name: "vcc" if name in ("a", "b") else "0" for name in ("a", "b", "c", "d", "e", "f", "g", "dp")}
    sheet, part = tied(symbol, nets | {"COM": "0" if symbol == "seven_segment" else "vcc"})
    add_source(sheet, "vcc", "DC 3.3")
    netlist, _ = run(session, sheet, ".op")
    probe, plot = ProbeMap(sheet, netlist), session.plots[-1]
    for pin in part.symbol.ordered_pins[:8]:
        terms = probe.pin_current(part.id, pin.number)
        assert terms is not None
        current = evaluate(terms, lambda name: float(plot.read(name)[-1]))
        assert (abs(current) > 0.01) == (pin.name in lit), pin.name


def test_digital_nets_can_be_seen_live_by_an_instrument(session: NgspiceSession) -> None:
    sheet, _ = tied("logic_analyzer", {"D0": "q"})
    gate = sheet.place(S["inverter"], P(300, 0))
    sheet.add_label("in", gate.pin_position(1))
    sheet.add_label("q", gate.pin_position(2))
    source = sheet.place(S["voltage"], P(500, 0), value="PULSE(0 5 0 1u 1u 1m 2m)")
    sheet.add_label("in", source.pin_position(1))
    sheet.add_label("0", source.pin_position(2))
    run(session, sheet, ".tran 10u 5m")
    values = session.plots[-1].read("q")
    assert values.min() < 0.1 and values.max() > 3


# -- waveforms ---------------------------------------------------------------------------- #


def test_continued_waveforms() -> None:
    old, new = (0.0, 1.0, 50.0, 0.0, 0.0, 0.0), (0.0, 2.0, 80.0, 0.0, 0.0, 0.0)
    now = 0.0123

    def phase(p: tuple[float, ...]) -> float:
        return (360 * p[2] * now + p[5]) % 360

    first = continued("sin", old, old, new, now)
    assert first[:5] == new[:5] and phase(first) == pytest.approx(phase(old))
    amplitude_only = continued("sin", old, old, (0.0, 3.0, 50.0, 0.0, 0.0, 0.0), now)
    assert amplitude_only == (0.0, 3.0, 50.0, 0.0, 0.0, 0.0)
    turned_phase = continued("sin", new, first, (0.0, 2.0, 80.0, 0.0, 0.0, 90.0), now)
    assert (phase(turned_phase) - phase(old)) % 360 == pytest.approx(90)

    pulse, faster = (0.0, 1.0, 0.0, 1e-6, 1e-6, 1e-3, 2e-3), (0.0, 1.0, 0.0, 1e-6, 1e-6, 1e-4, 2e-4)
    changed = continued("pulse", pulse, pulse, faster, now)
    assert (now - changed[2]) / 2e-4 % 1 == pytest.approx(now / 2e-3 % 1)
    assert continued("pulse", pulse[:5], pulse[:5], faster[:5], now) == faster[:5], "too short to be adjusted"
    assert continued("exp", old, old, new, now) == new


# -- trigger and measurements ----------------------------------------------------------------- #

T = np.linspace(0, 0.1, 20001)
SINE = np.sin(2 * np.pi * 50 * T)


def test_edge_trigger() -> None:
    assert Trigger(0.5).latest(T, SINE, 0.005, 0.005) == pytest.approx(0.08 + 1 / 600, abs=1e-6)
    assert Trigger(0.0, "fall").latest(T, SINE, 0.005, 0.005) == pytest.approx(0.09, abs=1e-6)
    assert len(Trigger(0.0, "either").times(T[:-1], SINE[:-1])) == 9
    assert Trigger(2.0).latest(T, SINE, 0.005, 0.005) is None
    assert Trigger().latest(T, SINE, 0.005, 0.005, since=0.085) is None
    assert Trigger().first(T, SINE, 0.005, 0.005, since=0.03) == pytest.approx(0.04, abs=1e-6)


def test_hysteresis_ignores_noise() -> None:
    noisy = SINE + 0.05 * np.random.default_rng(1).standard_normal(len(T))
    assert len(edges(T, noisy)[0]) > 20
    rises, falls = edges(T, noisy, 0.6)
    assert len(rises) == 5 and len(falls) == 5 or len(rises) == 4 and len(falls) == 5
    assert np.allclose(falls, np.arange(5) * 0.02 + 0.01, atol=5e-4)


def test_pulse_trigger() -> None:
    y = np.zeros(len(T))
    for start, width in ((0.01, 0.002), (0.03, 0.006), (0.06, 0.002)):
        y[(T >= start) & (T < start + width)] = 5
    assert np.allclose(Trigger(2.5, "rise", 0.004, True).times(T, y), [0.036], atol=1e-5)
    assert np.allclose(Trigger(2.5, "rise", 0.004, False).times(T, y), [0.012, 0.062], atol=1e-5)
    assert np.allclose(Trigger(2.5, "fall", 0.02, True).times(T, y), [0.06], atol=1e-5)


def test_measurements() -> None:
    reading = measure(T, 2 + 3 * SINE)
    assert reading.peak_to_peak == pytest.approx(6, rel=1e-4) and reading.mean == pytest.approx(2, abs=1e-6)
    assert reading.rms == pytest.approx(math.sqrt(4 + 4.5), rel=1e-5) and reading.ac_rms == pytest.approx(3 / math.sqrt(2), rel=1e-5)
    assert reading.frequency == pytest.approx(50, rel=1e-6) and reading.duty == pytest.approx(0.5, abs=1e-4)
    square = np.where(T % 0.02 < 0.005, 5.0, 0.0)
    assert measure(T, square).duty == pytest.approx(0.25, abs=2e-3)
    ramp = np.interp(T, [0, 0.01, 0.02, 0.1], [0, 0, 1, 1])
    assert measure(T, ramp).rise_time == pytest.approx(0.008, rel=1e-3)
    flat = measure(T, np.full(len(T), 5.0))
    assert flat.mean == flat.rms == 5 and flat.ac_rms == 0 and math.isnan(flat.frequency)
    assert math.isnan(measure(T[:0], T[:0]).maximum) and measure(T[:1], np.ones(1)).mean == 1


def test_small_ripple_on_a_large_level() -> None:
    assert measure(T, 1000 + 1e-3 * SINE).ac_rms == pytest.approx(1e-3 / math.sqrt(2), rel=1e-4)


def test_coupling_and_helpers() -> None:
    assert abs(coupled(T, 7 + SINE, "AC")[0]) < 1e-3 and not coupled(T, SINE, "GND").any()
    assert coupled(T, SINE, "DC") is SINE
    t, y = cut(T, T, 0.0123456, 0.05)
    assert t[0] == y[0] == 0.0123456 and t[-1] == 0.05
    assert decibels(10) == 20 and decibels(0) == -math.inf
    x, steps = logic_steps(T, SINE, 0.5)
    assert set(steps) == {0, 1} and len(x) == len(steps) == 22 and steps[0] == 0


# -- distortion --------------------------------------------------------------------------------- #


@pytest.mark.parametrize("window", WINDOWS)
def test_distortion_of_a_known_signal(window: str) -> None:
    # A whole number of periods for the rectangular window, which cannot do without.
    f0 = 1000.0 if window == "Rectangular" else 1003.7
    t = np.linspace(0, 0.1, 100001)
    y = 0.4 + np.sin(2 * np.pi * f0 * t) + 0.03 * np.sin(4 * np.pi * f0 * t) + 0.04 * np.sin(6 * np.pi * f0 * t + 1)
    result = distortion(*spectrum(t, y, window, 1 << 16), window)
    assert result.frequency == pytest.approx(f0, rel=2e-3)
    assert result.thd == pytest.approx(0.05, rel=0.02) and result.thd_noise == pytest.approx(0.05, rel=0.03)
    assert result.sinad == pytest.approx(26.02, abs=0.3)
    assert result.harmonics[0] == pytest.approx(1 / math.sqrt(2), rel=0.01)


def test_noise_floor() -> None:
    t = np.linspace(0, 0.1, (1 << 16) + 1)  # sampled where the spectrum wants it, so nothing is interpolated
    y = np.sin(2 * np.pi * 1000 * t) + 1e-3 * np.random.default_rng(3).standard_normal(len(t))
    result = distortion(*spectrum(t, y, "Blackman-Harris", 1 << 16), "Blackman-Harris")
    assert result.thd_noise == pytest.approx(1e-3 * math.sqrt(2), rel=0.05)
    per_bin = 1e-3 / math.sqrt(1 << 15) * math.sqrt(2.0044)
    assert result.noise_floor == pytest.approx(per_bin, rel=0.3)
    with pytest.raises(AnalysisError):
        distortion(*spectrum(t, np.zeros(len(t))))
    with pytest.raises(AnalysisError):
        distortion(np.arange(4.0), np.ones(4))


# -- Bode ------------------------------------------------------------------------------------------- #


def test_bode_deck_drives_one_source() -> None:
    lines = ["t", "V1 in 0 DC 1 AC 2 45 SIN(0 1 1k)", "V2 vcc 0 12", "V3 b 0 AC 1", "R1 in 0 1k", ".step param x 1 2 1",
             ".tran 1u", "+ 1m", ".control", "run", ".endc", ".end"]  # fmt: skip
    deck = bode_deck(lines, "in", 1, 1e6)
    assert deck == ["t", "V1 in 0 AC 1 DC 1 SIN(0 1 1k)", "V2 vcc 0 12", "V3 b 0", "R1 in 0 1k", ".ac dec 50 1 1000000.0", ".end"]
    assert "V1 in 0 AC 1 DC 1 SIN(0 1 1k)" in bode_deck(lines, "elsewhere", 1, 1e6), "the first with an AC value"
    assert "V2 vcc 0 AC 1 12" in bode_deck(lines, "vcc", 1, 1e6)
    inside = ["t", ".subckt x a", "V1 a 0 1", ".ends", "R1 a 0 1", ".end"]
    with pytest.raises(AnalysisError, match="no source"):
        bode_deck(inside, "a", 1, 10)
    with pytest.raises(AnalysisError):
        bode_deck(lines, "in", 10, 1)
    with pytest.raises(AnalysisError):
        bode_deck(lines, "in", 1, 10, 0)


def test_response() -> None:
    f = np.geomspace(1, 1e6, 301)
    response = Response.of(f, 1 / (1 + 1j * f / 1000), np.ones(301))
    assert response.at(1000) == (pytest.approx(-3.01, abs=0.01), pytest.approx(-45, abs=0.1))
    assert response.cutoffs() == [pytest.approx(1000, rel=0.01)]
    third = Response.of(f, 1 / (1 + 1j * f / 1000) ** 3, np.ones(301))
    assert third.phase[-1] == pytest.approx(-270, abs=1), "the phase does not wrap"
    with pytest.raises(AnalysisError):
        Response.of(f, np.ones(301), np.zeros(301))


RC = ["rc", "V1 in 0 DC 0 AC 1", "R1 in out 1k", "C1 out 0 1u", ".ac dec 10 1 10k", ".end"]


def test_background_protocol_with_the_mock() -> None:
    requests = [
        json.dumps({"id": 1, "lines": RC, "vectors": ["out", "frequency"]}),
        "",
        json.dumps({"id": 2, "lines": RC, "vectors": ["nowhere"]}),
        json.dumps({"id": 3, "lines": ["bad", "Z1 a 0", ".end"], "vectors": []}),
    ]
    answers = io.StringIO()
    serve(requests, answers, NgspiceLibrary(FakeNgspice()))
    parsed = [answer for line in answers.getvalue().splitlines() if (answer := parse_answer(line)) is not None]
    assert [answer[0] for answer in parsed] == [1, 2, 3]
    data = parsed[0][1]
    assert np.abs(data["out"]) == pytest.approx(1 / np.sqrt(1 + (2 * np.pi * np.real(data["frequency"]) * 1e-3) ** 2))
    assert "nowhere" in parsed[1][2] and parsed[2][2]
    assert parse_answer("some other output") is None


def test_background_process_with_ngspice() -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    request = json.dumps({"id": 7, "lines": RC, "vectors": ["out", "frequency"]})
    done = subprocess.run([sys.executable, "-m", "core.engine.background"], input=request + "\n", cwd=ROOT,
                          capture_output=True, text=True, timeout=30)  # fmt: skip
    answer = next(line for line in done.stdout.splitlines() if line.startswith(ANSWER_MARK))
    parsed = parse_answer(answer)
    assert parsed is not None and parsed[0] == 7 and not parsed[2]
    assert Response.of(parsed[1]["frequency"], parsed[1]["out"], np.ones(41)).cutoffs() == [pytest.approx(159.15, rel=0.02)]
    assert done.returncode == 0, done.stderr


# -- time window --------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("ring_rows", [None, 500])
def test_window_of_recent_data(ring_rows: int | None) -> None:
    session = NgspiceSession(NgspiceLibrary(FakeNgspice()))
    session.load(["w", "V1 a 0 SIN(0 1 1k)", "R1 a 0 1k", ".tran 1u 2m", ".end"])
    session.run(RunOptions(ring_rows=ring_rows))
    session.wait(20)
    plot = session.plots[-1]
    t, values = plot.window(["a"], 1e-4)
    assert t[-1] == pytest.approx(2e-3, abs=1.1e-6) and t[-1] - t[0] == pytest.approx(1e-4, abs=1.5e-6)
    assert np.allclose(values["a"], np.sin(2 * np.pi * 1000 * t), atol=1e-9)
    t, values = plot.window(["a"], 1e-4, 1.8e-3)
    assert t[0] <= 1.7e-3 and t[-1] >= 1.8e-3 - 1e-9 and len(t) == len(values["a"]) <= 104
    t, _ = plot.window([], 1.0)
    assert len(t) == (ring_rows or len(plot))
    session.close()


def test_parse_words() -> None:
    assert parse_words("0 a FF") == (0, 10, 255)
    with pytest.raises(ValueError):
        parse_words("")
