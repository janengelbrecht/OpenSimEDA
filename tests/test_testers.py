"""GUI tests of the instruments that test a circuit on their own, and of the wattmeter and the counter."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtWidgets import QFileDialog
from pytestqt.qtbot import QtBot

from core.engine.session import SimulationState
from core.logic import parse_logic, table_of
from core.models import Point, Schematic, TextKind
from core.symbols import BUILTIN_SYMBOLS as S
from io_parsers.plt import PlotPage, PlotPane, read_plt, write_plt
from tests.test_instrument_ui import panel_of, start, wired
from tests.test_ui import fill, real_window, settings, window  # noqa: F401
from ui.dialogs import AnalysisDialog
from ui.instruments.generators import WordGenerator
from ui.instruments.logic_analyzer import LogicAnalyzer
from ui.instruments.meters import FrequencyCounter, Wattmeter
from ui.instruments.testers import IVAnalyzer, LogicConverter, NetworkAnalyzer
from ui.main_window import MainWindow

P = Point
VT = 0.025852


def run(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    """Simulate the sheet that is open."""
    window.run()
    qtbot.waitUntil(lambda: window.simulation.state is SimulationState.FINISHED and window.simulation.has_valid_results, timeout=20000)


def load_of(sheet: Schematic, inductance: str = "", capacitance: str = "") -> None:
    """230 V, 50 Hz over 100 ohm and a coil or a capacitor in series, with a wattmeter."""
    wired(sheet, "voltage", 0, 0, "in", "0", value="SIN(0 325.269 50)")
    wired(sheet, "wattmeter", 200, 0, "in", "0", "in", "a")
    wired(sheet, "resistor", 400, 0, "a", "b", value="100")
    wired(sheet, "inductor" if inductance else "capacitor", 500, 0, "b", "0", value=inductance or capacitance)
    sheet.add_text(".tran 50u 0.4 0 50u", P(0, 300), TextKind.DIRECTIVE)


@pytest.mark.parametrize(("inductance", "capacitance", "x"), [("0.2", "", 2 * math.pi * 50 * 0.2), ("", "20u", -1 / (2 * math.pi * 50 * 20e-6))])
def test_wattmeter(qtbot: QtBot, real_window: MainWindow, inductance: str, capacitance: str, x: float) -> None:  # noqa: F811
    sheet = Schematic("power")
    load_of(sheet, inductance, capacitance)
    fill(real_window, sheet)
    meter = panel_of(real_window, "XWM1")
    assert isinstance(meter, Wattmeter) and meter.display.text() == "- - -"
    start(qtbot, real_window, sheet)
    meter = panel_of(real_window, "XWM1")
    assert isinstance(meter, Wattmeter)
    found, z = meter.read(), math.hypot(100, x)
    assert found is not None
    assert found.active == pytest.approx(230**2 / z**2 * 100, rel=2e-3)
    assert found.factor == pytest.approx(100 / z, abs=2e-3)
    assert found.reactive == pytest.approx(230**2 / z**2 * x, rel=5e-3)
    assert found.frequency == pytest.approx(50, rel=1e-4)
    assert ("leading" if x < 0 else "lagging") in meter.factor.text() and "W" in meter.display.text()


def test_frequency_counter_ignores_noise(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("count")
    wired(sheet, "voltage", 0, 0, "x", "0", value="PULSE(0 5 0 1u 1u 0.249m 1m)")
    wired(sheet, "voltage", 100, 0, "in", "x", value="SIN(0 0.4 41.7k)")
    wired(sheet, "frequency_counter", 200, 0, "in")
    sheet.add_text(".tran 1u 60m 0 2u", P(0, 300), TextKind.DIRECTIVE)
    start(qtbot, real_window, sheet)
    counter = panel_of(real_window, "XFC1")
    assert isinstance(counter, FrequencyCounter)
    assert counter.result.frequency == pytest.approx(1000, rel=1e-3) and counter.result.width == pytest.approx(0.25e-3, rel=0.02)
    assert "1 kHz" in counter.display.text() and "25" in counter.values.text()
    counter.store(auto=0, level=0.2, hysteresis=0.0)
    assert counter.result.frequency > 5000, "without hysteresis the noise is counted"
    counter.store(level=2.5, hysteresis=1.5)
    assert counter.result.frequency == pytest.approx(1000, rel=1e-2)
    counter.store(level=9.0)
    assert counter.result.periods == 0 and "does not pass" in counter.values.text()


def iv(qtbot: QtBot, window: MainWindow, sheet: Schematic) -> IVAnalyzer:  # noqa: F811
    window.instruments.close_all()
    fill(window, sheet)
    panel = panel_of(window, "XIV1")
    assert isinstance(panel, IVAnalyzer)
    qtbot.waitUntil(lambda: bool(panel.curves) or bool(panel.readout.text()), timeout=15000)
    return panel


def test_iv_analyzer_with_a_diode(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("iv")
    wired(sheet, "iv_analyzer", 0, 0, "a", "k")
    wired(sheet, "diode", 200, 0, "a", "k", value="DX")
    sheet.add_text(".model DX D(IS=1e-14 N=1)", P(0, 200), TextKind.DIRECTIVE)
    wired(sheet, "voltage", 400, 0, "other", "0", value="5")  # has nothing to do with it
    wired(sheet, "resistor", 500, 0, "other", "0")
    sheet.place(S["ground"], P(0, 300))
    panel = iv(qtbot, real_window, sheet)
    assert panel.kind == "Diode" and len(panel.curves) == 1, panel.readout.text()
    x, y = panel.curves[0]
    assert np.interp(0.6, x, y) == pytest.approx(1e-14 * (math.exp(0.6 / VT) - 1), rel=0.02)
    panel.store(cursor=0.6)
    assert "A" in panel.readout.text() and panel.csv_blocks()[0].rows == 201
    panel.grab()


def test_iv_analyzer_with_transistors(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    for symbol, kind, model, check in (
        ("npn", "NPN", ".model T NPN(IS=1e-15 BF=100)", lambda i: i == pytest.approx(3e-3, rel=0.01)),
        ("pnp", "PNP", ".model T PNP(IS=1e-15 BF=100)", lambda i: i == pytest.approx(-3e-3, rel=0.01)),
        ("nmos", "NMOS", ".model T NMOS(VTO=1 KP=2m)", lambda i: i == pytest.approx(0.5 * 2e-3 * 4, rel=0.01)),
    ):
        sheet = Schematic("iv")
        wired(sheet, "iv_analyzer", 0, 0, "c", "b", "e")
        names = {"C": "c", "B": "b", "E": "e", "D": "c", "G": "b", "S": "e"}
        nets = [names.get(pin.name.upper()[:1], "e") for pin in S[symbol].ordered_pins]
        if len(nets) == 4:
            nets[3] = "e"
        wired(sheet, symbol, 200, 0, *nets, value="T")
        sheet.add_text(model, P(0, 200), TextKind.DIRECTIVE)
        sheet.place(S["ground"], P(0, 300))
        panel = iv(qtbot, real_window, sheet)
        assert panel.kind == kind and len(panel.curves) == 5, (symbol, panel.readout.text())
        x, y = panel.curves[2]
        assert check(float(y[len(y) // 2])), (symbol, y[len(y) // 2])
        assert (x[-1] < 0) == (symbol == "pnp") and ("IB" in panel.labels[2]) == (kind in ("NPN", "PNP"))
    panel.store(control_count=3)
    qtbot.waitUntil(lambda: len(panel.curves) == 3, timeout=8000)
    panel.store(main_stop=0.0)
    qtbot.waitUntil(lambda: "two different" in panel.readout.text(), timeout=8000)
    assert not panel.curves and not panel.csv_blocks()


def test_iv_analyzer_without_a_part(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("iv")
    wired(sheet, "iv_analyzer", 0, 0, "a", "k")
    sheet.place(S["ground"], P(0, 300))
    assert "Connect a diode" in iv(qtbot, real_window, sheet).readout.text()


def test_network_analyzer(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("filter")
    wired(sheet, "network_analyzer", 0, 0, "a", "b")
    wired(sheet, "inductor", 200, 0, "a", "b", value="1u")
    wired(sheet, "capacitor", 300, 0, "b", "0", value="400p")
    fill(real_window, sheet)
    panel = panel_of(real_window, "XNA1")
    assert isinstance(panel, NetworkAnalyzer)
    qtbot.waitUntil(lambda: panel.network is not None or bool(panel.readout.text()), timeout=15000)
    assert panel.network is not None, panel.readout.text()
    f = 5e6
    values, w = panel.network.at(f), 2 * math.pi * f
    zl, yc = 1j * w * 1e-6, 1j * w * 400e-12
    a, b, c, d = 1 + zl * yc, zl, yc, 1
    total = a + b / 50 + c * 50 + d
    assert values["S21"] == pytest.approx(2 / total, abs=1e-3)
    assert values["S11"] == pytest.approx((a + b / 50 - c * 50 - d) / total, abs=1e-3)
    assert abs(values["S12"] - values["S21"]) < 1e-9
    panel.store(cursor=f, view="Polar")
    assert "VSWR" in panel.readout.text() and "S21" in panel.readout.text()
    panel.store(S21=0)
    assert panel.csv_blocks()[0].titles[0] == "frequency [Hz]"
    panel.grab()
    panel.store(start=1e10)
    qtbot.waitUntil(lambda: panel.network is None, timeout=8000)


def test_logic_converter_there_and_back(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("logic")
    wired(sheet, "logic_converter", 0, 0, "x", "y", "z", *[""] * 5, "q")
    wired(sheet, "and", 200, 0, "x", "y", "m")
    wired(sheet, "xor", 400, 0, "m", "z", "q")
    sheet.place(S["ground"], P(0, 300))
    fill(real_window, sheet)
    panel = panel_of(real_window, "XLC1")
    assert isinstance(panel, LogicConverter)
    panel.buttons["table"].click()
    qtbot.waitUntil(lambda: panel.note.text() != "Working\u2026", timeout=15000)
    assert panel.names == "ABC" and panel.outputs == "01010110", panel.note.text()
    assert table_of(parse_logic(panel.expression.text()), "ABC") == [mark == "1" for mark in panel.outputs]
    panel._on_clicked(0, 3)
    panel._on_clicked(2, 3)
    panel._on_clicked(2, 3)
    assert panel.outputs == "11X10110"
    panel.buttons["simplify"].click()
    assert panel.expression.text() == "A' + B'C + BC'" or len(panel.expression.text()) <= 14
    panel.expression.setText("A nand (B + C'")
    panel.buttons["fill"].click()
    assert "missing" in panel.note.text()
    for button, kinds in (("gates", {"and", "xor", "or", "inverter"}), ("nand", {"nand"})):
        panel.expression.setText("(A ^ B)C' + AB")
        before = set(sheet.components)
        count = real_window.document.undo_stack.count()
        panel.buttons[button].click()
        root = real_window.document.project.root_sheet
        added = {part.symbol.name for key, part in root.components.items() if key not in before}
        assert added <= kinds and added, added
        assert real_window.document.undo_stack.count() > count
        root.normalize_wires()
        names = {label.name for label in root.labels.values()}
        suffix = "" if button == "gates" else "_2"
        assert {f"A{suffix}", f"OUT{suffix}"} <= names
        # Now measure what was drawn.
        for name, number in (("A", 1), ("B", 2), ("C", 3), ("OUT", 9)):
            at = next(label for label in root.labels.values() if label.name == name + suffix).position
            ref = next(ref for ref in root.connectivity().net_at(at).pins if ref.component_id != panel.component_id)
            panel.attach_probe(number, ref.component_id, ref.pin_number)
        panel.note.setText("")
        panel.buttons["table"].click()
        qtbot.waitUntil(lambda: "memory" in panel.note.text() or "\n" in panel.note.text(), timeout=15000)
        assert panel.names == "ABC"
        assert panel.outputs == "".join("01"[v] for v in table_of(parse_logic("(A ^ B)C' + AB"), "ABC"))
        sheet = root
    panel.grab()


def test_sixteen_channels(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("digital")
    lines = [f"d{bit}" for bit in range(16)]
    wired(sheet, "word_generator16", 0, 0, *lines)
    wired(sheet, "logic_analyzer16", 300, 0, *lines)
    sheet.place(S["ground"], P(150, 300))
    sheet.add_text(".tran 10u 10m", P(0, 400), TextKind.DIRECTIVE)
    fill(real_window, sheet)
    generator = panel_of(real_window, "XWG1")
    assert isinstance(generator, WordGenerator)
    generator.words.setPlainText("A53C 0f0f")
    generator.apply()
    assert generator.part.params["words"] == "A53C 0F0F" and generator.bits.text().count("\n") == 15
    generator.form.choose("Binary")
    assert generator.words.toPlainText() == "1010010100111100 0000111100001111"
    generator.form.choose("ASCII")
    generator.words.setPlainText("Hi\\n")
    generator.apply()
    assert generator.part.params["words"] == "0048 0069 000A" and generator.words.toPlainText() == "Hi\\n"
    generator.form.choose("Hexadecimal")
    generator.words.setPlainText("A53C 0F0F")
    generator.apply()
    run(qtbot, real_window)
    analyzer = panel_of(real_window, "XLA1")
    assert isinstance(analyzer, LogicAnalyzer)
    analyzer.store(cursor1=2.5, cursor2=3.5)
    assert (analyzer.value_at(0), analyzer.value_at(1)) == (0xA53C, 0x0F0F)
    generator.level.changed.emit(3.0)
    run(qtbot, real_window)
    analyzer.family.choose("TTL")
    assert analyzer.value_at(0) == 0xA53C, "3 V is a one for TTL"
    analyzer.family.choose("CMOS 5 V")
    assert analyzer.text_at(0) == "x0x00x0x00xxxx00", "but neither for CMOS at 5 V"
    block = analyzer.csv_blocks()[0]
    assert len(block.titles) == 17 and np.isnan(block.read(0, block.rows)).any()


def test_instruments_are_saved_as_csv(qtbot: QtBot, real_window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    sheet = Schematic("csv")
    wired(sheet, "voltage", 0, 0, "in", "0", value="SIN(0 1 1k)")
    wired(sheet, "resistor", 100, 0, "in", "out", value="1k")
    wired(sheet, "capacitor", 200, 0, "out", "0", value="100n")
    names = {"oscilloscope2": "XSC1", "bode_plotter": "XBP1", "distortion_analyzer": "XSA1", "logic_analyzer": "XLA1"}
    for index, name in enumerate(names):
        wired(sheet, name, 200 * index, 300, "in", "out")
    sheet.add_text(".tran 5u 20m", P(0, 600), TextKind.DIRECTIVE)
    fill(real_window, sheet)
    scope = panel_of(real_window, "XSC1")
    assert not scope.export(), "there is nothing yet"
    run(qtbot, real_window)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(tmp_path / "x.csv"), "CSV with decimal point (*.csv)"))
    for reference in names.values():
        panel = panel_of(real_window, reference)
        qtbot.waitUntil(lambda panel=panel: bool(panel.csv_blocks()), timeout=15000)
        assert panel.export()
        lines = (tmp_path / "x.csv").read_text("utf-8").splitlines()
        assert len(lines) > 1 and lines[0].startswith(("time", "frequency")) and "," in lines[1], reference

def test_poles_are_drawn(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("pz")
    wired(sheet, "resistor", 0, 0, "in", "out", value="1k")
    wired(sheet, "capacitor", 100, 0, "out", "0", value="1u")
    wired(sheet, "voltage", 200, 0, "in", "0", value="DC 1 AC 1")
    sheet.add_text(".pz in 0 out 0 vol pz", P(0, 300), TextKind.DIRECTIVE)
    fill(real_window, sheet)
    run(qtbot, real_window)
    assert "-1000 rad/s" in real_window.log.toPlainText() and "stable" in real_window.log.toPlainText()
    real_window.waveforms.grab()


def test_plot_settings_in_the_window(qtbot: QtBot, real_window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    sheet = Schematic("plt")
    wired(sheet, "voltage", 0, 0, "in", "0", value="SIN(0 1 1k)")
    wired(sheet, "resistor", 100, 0, "in", "out", value="1k")
    wired(sheet, "capacitor", 200, 0, "out", "0", value="100n")
    sheet.add_text(".tran 5u 5m", P(0, 300), TextKind.DIRECTIVE)
    fill(real_window, sheet)
    assert not real_window.save_plot_settings(), "there is no graph yet"
    run(qtbot, real_window)
    write_plt(tmp_path / "in.plt", [PlotPage(".tran", (PlotPane(("V(out)", "V(in)*2"), (0.0, 2e-3)),))])
    assert real_window.load_plot_settings(tmp_path / "in.plt")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(tmp_path / "out.plt"), "Plot settings for LTspice (*.plt)"))
    assert real_window.save_plot_settings()
    (page,) = read_plt(tmp_path / "out.plt")
    assert page.kind == ".tran" and set(page.traces) == {"V(out)", "V(in)*2"}
    assert page.panes[0].x == pytest.approx((0, 2e-3), rel=0.1, abs=1e-4)


@pytest.mark.parametrize("card", [".pz in 0 out 0 vol pz", ".sens V(out)", ".tf V(out) V1", ".fra Tstop=1m", ".wave a.wav 16 44100 V(out)"])
def test_forms_for_the_new_analyses(window: MainWindow, card: str) -> None:  # noqa: F811
    dialog = AnalysisDialog([card], window)
    assert dialog.directive.split() == card.split()
    dialog.close()
