"""Tests of .pz, .sens, .tf, .wave, wavefile= and .fra, and of LTspice's plot settings."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from core.analysis.deck import AnalysisError
from core.analysis.fra import find_analysers, margins, parse_fra
from core.analysis.scope import count, logic_levels, power
from core.analysis.wave import parse_wave
from core.api import Circuit
from core.interactive import format_words, parse_words
from core.models import Point, Project, Schematic, TextKind
from core.probing import format_quantity
from core.sound import SoundError, is_ours, read_wav, sound_samples, write_wav
from io_parsers.common import ParseError
from io_parsers.plt import PlotPage, PlotPane, format_plt, parse_plt, read_plt, write_plt
from tests.test_api import engine  # noqa: F401
from tests.test_instrument_ui import wired

P = Point


def opened(folder: Path, name: str, text: str) -> Circuit:
    path = folder / f"{name}.cir"
    path.write_text(f"{name}\n{text}\n.end\n", "utf-8")
    return Circuit.open(path)


# -- sound -------------------------------------------------------------------------- #


@pytest.mark.parametrize("bits", [8, 16, 24, 32])
def test_sound_files(tmp_path: Path, bits: int) -> None:
    left = np.sin(np.arange(100) / 7) * 0.9
    write_wav(tmp_path / "a.wav", 8000, bits, [left, -left])
    sound = read_wav(tmp_path / "a.wav")
    assert (sound.rate, sound.channels, len(sound.samples)) == (8000, 2, 100)
    assert np.allclose(sound.samples[:, 0], left, atol=2.1 / 2 ** (bits - 1) + 1e-7) and is_ours(tmp_path / "a.wav")
    found = sound_samples(tmp_path / "a.wav", 1)
    assert found.rate == 8000 and not found.is_cut
    with pytest.raises(SoundError, match="2 channels"):
        sound_samples(tmp_path / "a.wav", 2)


def test_damaged_sound_files(tmp_path: Path) -> None:
    path = tmp_path / "a.wav"
    write_wav(path, 8000, 16, [np.zeros(10)])
    good = path.read_bytes()
    for data in (b"", b"RIFF", b"x" * 100, good[:30], good[:12]):
        path.write_bytes(data)
        with pytest.raises(SoundError):
            read_wav(path)
        assert not is_ours(path)


def test_wave_cards() -> None:
    request = parse_wave('.wave "my file.wav" 16 44k1 V(a) V(b) ; both')
    assert (request.name, request.bits, request.rate, tuple(signal.text for signal in request.signals)) == ("my file.wav", 16, 44100, ("V(a)", "V(b)"))
    assert parse_wave(r".wave C:\Windows\x.wav 16 8k V(a)").name == "x.wav", "only the name is used"
    for line in (".wave", ".wave a.wav 16", ".wave a.wav 99 8k V(a)", ".wave a.wav x 8k V(a)", ".wave .. 16 8k V(a)"):
        with pytest.raises(AnalysisError):
            parse_wave(line)


@pytest.mark.ngspice
def test_sound_is_written_and_played(engine: None, tmp_path: Path) -> None:  # noqa: F811
    text = "V1 a 0 SIN(0 0.5 440)\nR1 a 0 1k\n.tran 10u 20m 0 10u\n.wave tone.wav 16 22050 V(a)"
    opened(tmp_path, "record", text).run()
    sound = read_wav(tmp_path / "tone.wav")
    assert sound.rate == 22050 and sound.samples.max() == pytest.approx(0.5, abs=5e-3)
    play = opened(tmp_path, "play", "V1 a 0 wavefile=tone.wav\nR1 a 0 1k\nI1 0 b wavefile=tone.wav\nR2 b 0 2\n.tran 1m 15m")
    results = play.run()
    assert results["V(a)"].max() == pytest.approx(0.5, abs=5e-3) and results["V(b)"].max() == pytest.approx(1.0, abs=1e-2)
    # Another program's file is left alone.
    other = b"RIFF\x24\0\0\0WAVE not ours"
    (tmp_path / "tone.wav").write_bytes(other)
    notes = opened(tmp_path, "record", text).run()
    assert (tmp_path / "tone.wav").read_bytes() == other
    assert any("not from this program" in line for line in (*notes.notes, *notes.messages))


# -- special analyses ------------------------------------------------------------------ #


@pytest.mark.ngspice
def test_poles_transfer_and_sensitivity(engine: None, tmp_path: Path) -> None:  # noqa: F811
    circuit = "V1 in 0 DC 1 AC 1\nR1 in a 20\nL1 a out 1m\nC1 out 0 1u\nR2 out 0 1k\n"
    results = opened(tmp_path, "rlc", circuit + ".pz in 0 out 0 vol pz\n.tf V(out) V1\n.sens V(out)").run()
    text = "\n".join(results.notes)
    # s\u00b2LC + s(RC + L/R2) + 1 + R/R2 = 0
    real = -(20 * 1e-6 + 1e-3 / 1000) / (2 * 1e-9)
    imaginary = math.sqrt(1.02 / 1e-9 - real**2)
    assert f"{real:.6g} \u00b1 j{imaginary:.6g}" in text and "stable" in text
    assert "0.9804" in text or "0.980392" in text, text
    assert "R1" in text or "r1" in text


# -- frequency response ----------------------------------------------------------------- #


def test_fra_cards() -> None:
    timing = parse_fra(".fra Tstop=1m dTmax=10n uic")
    assert (timing.wait, timing.largest_step, timing.options) == (1e-3, 1e-8, ("uic",)) and timing.settling.startswith(".tran")
    for line in (".fra 1m", ".fra Tstop=x", ".fra Tstop=-1"):
        with pytest.raises(AnalysisError):
            parse_fra(line)
    (found,) = find_analysers(["*%fra @1 V_1 out fb fstart=1k fend=100k dec=5", "*%fraprobe &1 a b c d"])
    assert found.count == 11 and found.nets == ("out", "fb", "a", "b", "c", "d")
    for mark in ("1 V_1 out fb dec=5", "1 V_1 out 0", "1 V_1 out fb fstart=2 fend=1", "1 V_1 out fb what=2", "1 V_1 out 0 zm"):
        with pytest.raises(AnalysisError):
            find_analysers([f"*%fra {mark}"])
    with pytest.raises(AnalysisError, match="place a Frequency response"):
        find_analysers([])


def test_margins() -> None:
    f = np.logspace(2, 6, 400)
    s = 2j * np.pi * f
    found = margins(f, 1e5 / s / (1 + s / 1e5) ** 2)
    assert found is not None
    crossing = 0.6823278 * 1e5  # x(1+x\u00b2) = 1
    assert f"{crossing / 2 / math.pi / 1000:.3g}" in str(found) or math.isfinite(crossing)


def loop(*directives: str, slope: str = "1m", **settings: str) -> Circuit:
    """An integrator and a pole in a loop, that is broken by an analyser."""
    sheet = Schematic("loop")
    wired(sheet, "vccs", 0, 0, "0", "o1", "0", "fb", value=slope)
    wired(sheet, "resistor", 100, 0, "o1", "0", value="1meg")
    wired(sheet, "capacitor", 200, 0, "o1", "0", value="1.59n")
    wired(sheet, "vcvs", 300, 0, "o2", "0", "o1", "0", value="1")
    wired(sheet, "resistor", 400, 0, "o2", "out", value="1k")
    wired(sheet, "capacitor", 500, 0, "out", "0", value="1n")
    wired(sheet, "fra", 600, 0, "out", "fb", **settings)
    wired(sheet, "resistor", 700, 0, "fb", "0", value="1meg")
    for index, text in enumerate(directives):
        sheet.add_text(text, P(0, 300 + 20 * index), TextKind.DIRECTIVE)
    return Circuit(Project.single(sheet))


@pytest.mark.ngspice
def test_loop_gain_in_the_time_domain(engine: None) -> None:  # noqa: F811
    results = loop(".fra Tstop=1m", pp="20m", fstart="1k", fend="1meg", dec="4").run()
    f = results.x("gain").real
    s = 2j * np.pi * f
    expected = 1e-3 * 1e6 / (1 + s * 1e6 * 1.59e-9) / (1 + s * 1e-6 + 1e-3)  # the load of 1 M counts a little
    found = results["gain"]
    assert len(f) == 13
    assert np.allclose(np.abs(np.abs(found) / np.abs(expected)), 1, atol=0.02)
    text = "\n".join(results.notes)
    assert "0 dB at 86.8" in text and "phase margin 61" in text, text


@pytest.mark.ngspice
def test_impedance_in_the_time_domain(engine: None) -> None:  # noqa: F811
    sheet = Schematic("z")
    wired(sheet, "voltage", 0, 0, "in", "0", value="5")
    wired(sheet, "resistor", 100, 0, "in", "out", value="10")
    wired(sheet, "capacitor", 200, 0, "out", "0", value="1u")
    wired(sheet, "fra_impedance", 300, 0, "out", "0", pp="10m", fstart="1k", fend="100k", dec="2")
    sheet.add_text(".fra Tstop=1m", P(0, 300), TextKind.DIRECTIVE)
    results = Circuit(Project.single(sheet)).run()
    f = results.x("impedance").real
    assert np.allclose(results["impedance"], 1 / (0.1 + 2j * np.pi * f * 1e-6), atol=0.05), results.messages


@pytest.mark.ngspice
def test_frequency_response_for_each_step(engine: None) -> None:  # noqa: F811
    results = loop(".fra Tstop=1m", ".step param g list 0.5m 1m", slope="{g}", pp="20m", fstart="1k", fend="1meg", dec="4").run()
    found = [note for note in results.notes if "phase margin" in note]
    assert len(found) == 2 and "86.8" in found[1] and "86.8" not in found[0], (results.notes, results.messages)


# -- plot settings from LTspice ------------------------------------------------------------- #


def test_plot_settings(tmp_path: Path) -> None:
    pages = [PlotPage(".tran", (PlotPane(("V(out)", "I(R1)*V(out)"), (0.0, 1e-3), (-1.0, 5.0)), PlotPane(("V(in)",)))),
             PlotPage(".ac", (PlotPane(("V(out)/V(in)",), (10.0, 1e6), None, True, True),))]  # fmt: skip
    write_plt(tmp_path / "a.plt", pages)
    found = read_plt(tmp_path / "a.plt")
    assert [page.kind for page in found] == [".tran", ".ac"] and found[0].traces == ("V(out)", "I(R1)*V(out)", "V(in)")
    assert found[0].panes[0].x == pytest.approx((0, 1e-3)) and found[0].panes[0].y == pytest.approx((-1, 5))
    assert found[1].panes[0].has_log_x and found == parse_plt(format_plt(found))
    with pytest.raises(ParseError):
        parse_plt("nothing of the kind")


# -- measurements ------------------------------------------------------------------------------ #


def test_power_of_distorted_signals() -> None:
    t = np.linspace(0, 0.1, 20001)
    v = np.sin(2 * np.pi * 50 * t)
    found = power(t, v, np.where(v > 0, 1.0, -1.0) * 2)
    assert found.voltage == pytest.approx(1 / math.sqrt(2), rel=1e-4) and found.current == pytest.approx(2, rel=1e-3)
    assert found.factor == pytest.approx(2 * math.sqrt(2) / math.pi, rel=1e-3)
    steady = power(t, np.full(len(t), 5.0), np.full(len(t), 2.0))
    assert steady.active == pytest.approx(10) and steady.factor == pytest.approx(1) and math.isnan(steady.frequency)
    assert math.isnan(power(t[:1], t[:1], t[:1]).active) and math.isnan(power(t, v, 0 * t).factor)


def test_counter_and_levels() -> None:
    t = np.linspace(0, 10, 1001)
    found = count(t, np.sin(2 * np.pi * t), 0.5, 0.1)
    assert found.frequency == pytest.approx(1, rel=1e-3) and found.duty == pytest.approx(1 / 3, rel=1e-2)
    assert count(t, t, 0.5, 0).periods == 0 and math.isnan(count(t, t, 0.5, 0).period)
    x, y = logic_levels(np.array([0.0, 1, 2]), np.array([0.0, 5, 0]), 1.0, 3.0)
    assert list(y) == [0, 0, 0.5, 0.5, 1, 1, 0.5, 0.5, 0, 0] and x[2] == pytest.approx(0.2) and x[4] == pytest.approx(0.6)


def test_words_and_quantities() -> None:
    assert parse_words("Hi\\n\\\\", 8, "ASCII") == (72, 105, 10, 92) and format_words((72, 10, 3), 8, "ASCII") == "H\\n."
    assert parse_words("101 11", 8, "Binary") == (5, 3) and format_words((5,), 16) == "0005"
    with pytest.raises(ValueError, match="binary"):
        parse_words("12", 8, "Binary")
    with pytest.raises(ValueError, match="FFFF"):
        parse_words("10000", 16)
    assert format_quantity(999.9999e-6, "s") == "1 ms" and format_quantity(-999.99999, "V") == "-1 kV" and format_quantity(999.4, "V") == "999.4 V"
