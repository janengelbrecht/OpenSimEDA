"""Tests of the waveform viewer, and of series of runs in the main window."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator

import numpy as np
import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QLineEdit
from pytestqt.qtbot import QtBot

from core import parallel
from core.analysis.dataset import Dataset, SignalNames, TableDataset
from core.analysis.expression import parse_expression
from core.engine.session import DigitalEvents, SimulationState
from core.models import Orientation, Point, Rotation, Schematic
from core.symbols import BUILTIN_SYMBOLS as S
from tests.test_analysis import dataset, low_pass
from tests.test_models import divider
from tests.test_ui import click, fill, part, real_window, settings, view_of, wait_state, window  # noqa: F401
from ui.dialogs import ANALYSIS_FORMS, AnalysisDialog, find_directive, write_directive
from ui.main_window import MainWindow
from ui.theme import DARK, LIGHT
from ui.waveform import MAX_TRACES, NYQUIST, SPECTRUM, WaveformPanel

P = Point


@pytest.fixture
def panel(qtbot: QtBot) -> Iterator[WaveformPanel]:
    panel = WaveformPanel(DARK)
    qtbot.addWidget(panel)
    panel.resize(1000, 500)
    panel.show()
    yield panel


def sine(frequency: float = 50, step: dict[str, float] | None = None, scale: float = 1.0) -> Dataset:
    t = np.linspace(0, 0.1, 5001)
    names = SignalNames(currents={"r1": (("@r1[i]", 1),)}, labels={"r1": "R1"})
    data = dataset({"time": t, "a": scale * np.sin(2 * np.pi * frequency * t), "@r1[i]": 1e-3 * t}, names=names)
    data.step = step or {}
    return data


def response() -> Dataset:
    f = np.logspace(0, 5, 101)
    return dataset({"frequency": f, "out": 1 / (1 + 1j * f / 1000)}, ".ac dec 20 1 100k")


# -- the panel by itself --------------------------------------------------------------- #


def test_units_get_their_own_panes(panel: WaveformPanel) -> None:
    panel.set_results([sine()])
    for text in ("V(a)", "I(R1)", "2*V(a)", "V(a)*I(R1)"):
        assert panel.add_trace(text)
    assert list(panel._panes) == ["V", "A", "W"]
    x, y = panel._curves[0].getData()
    assert x[-1] == pytest.approx(0.1) and y.max() == pytest.approx(1, abs=1e-3)
    panel.remove_trace("I(R1)")
    assert list(panel._panes) == ["V", "W"] and [trace.slot for trace in panel.traces] == [0, 2, 3]
    panel.add_trace("I(R1)")
    assert panel.traces[-1].slot == 1, "the others keep their colours"
    panel.clear_traces()
    assert not panel._panes and panel._hint.isVisible()


def test_typing_an_expression(panel: WaveformPanel, qtbot: QtBot) -> None:
    messages: list[str] = []
    panel.message.connect(messages.append)
    panel.set_results([sine()])
    QTest.keyClicks(panel.expression_field, "V(a)")
    QTest.keyClick(panel.expression_field, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: panel.expression_field.text() == "")
    assert [trace.text for trace in panel.traces] == ["V(a)"]
    assert "V(a)" in panel._names.stringList() and "I(R1)" in panel._names.stringList()
    assert not panel.add_trace("V(a")
    assert "missing" in messages[-1]
    assert panel.add_trace("v( a )") and len(panel.traces) == 1 and "already" in messages[-1]
    assert panel.add_trace("V(zz)") and "no signal V(zz)" in messages[-1]
    for index in range(MAX_TRACES - 2):
        assert panel.add_trace(f"V(a)*{index + 2}")
    assert not panel.add_trace("V(a)*99") and "No more than" in messages[-1]


def test_traces_survive_a_new_run(panel: WaveformPanel) -> None:
    panel.set_results([sine()])
    panel.add_trace("V(a)")
    panel.set_results([])
    panel.refresh()
    assert not panel._panes
    panel.set_results([sine(scale=2)])
    panel.refresh()
    assert panel._curves[0].getData()[1].max() == pytest.approx(2, abs=1e-3)


def test_cursors_read_the_data(panel: WaveformPanel) -> None:
    panel.set_results([sine()])
    panel.add_trace("V(a)")
    panel.cursor_box.setChecked(True)
    panel.set_cursor(0, 0.005)
    panel.set_cursor(1, 0.015)
    item = panel.tree.topLevelItem(0)
    assert item is not None
    assert [item.text(column) for column in range(1, 4)] == ["1 V", "-1 V", "-2 V"]
    header = panel.tree.headerItem()
    assert header.text(1) == "5 ms" and header.text(3) == "\u0394 10 ms  (100 Hz)"
    panel._cursor_lines[0][0].setPos(0.025)  # as when dragged
    assert panel.cursors[0] == pytest.approx(0.025)


def test_ac_shows_magnitude_and_phase(panel: WaveformPanel) -> None:
    data = response()
    panel.set_results([data])
    panel.add_trace("V(out)")
    assert list(panel._panes) == ["dB", "\u00b0"] and panel.is_logarithmic
    x, y = panel._curves[0].getData()
    assert x[0] == 0 and x[-1] == pytest.approx(5) and y[-1] == pytest.approx(-40, abs=0.1)
    assert panel._curves[1].getData()[1][-1] == pytest.approx(-90, abs=1)
    (magnitude, phase) = panel.value_at(panel.traces[0], data, 1000)
    assert magnitude == ("dB", pytest.approx(-3.01, abs=0.01)) and phase == ("\u00b0", pytest.approx(-45, abs=0.1))
    axis = panel._panes["\u00b0"].getAxis("bottom")
    assert axis.logTickStrings([3, 6], 1, 1) == ["1k", "1M"]

    panel.mode_field.setCurrentText(NYQUIST)
    panel.refresh()
    x, y = panel._curves[0].getData()
    assert np.hypot(x - 0.5, y) == pytest.approx(0.5), "a half circle"
    assert not panel.is_logarithmic


def test_spectrum(panel: WaveformPanel) -> None:
    panel.set_results([sine(500)])
    panel.add_trace("V(a)")
    panel.mode_field.setCurrentText(SPECTRUM)
    panel.refresh()
    x, y = panel._curves[0].getData()
    assert 10 ** x[y.argmax()] == pytest.approx(500, rel=0.02) and y.max() == pytest.approx(0, abs=0.5)
    assert list(panel._panes) == ["dBV"] and panel.window_field.isVisible()
    panel.set_results([response()])
    panel.refresh()
    assert "transient" in panel.traces[0].error


def test_digital_signals_are_stacked(panel: WaveformPanel) -> None:
    data = sine()
    data.plot.digital = {
        "q": DigitalEvents(np.array([0.0, 0.03]), ("0s", "1s")),
        "clk": DigitalEvents(np.array([0.0]), ("1s",)),
    }
    panel.set_results([data])
    for text in ("dig(q)", "dig(clk)", "V(a)"):
        panel.add_trace(text)
    assert list(panel._panes) == ["digital", "V"]
    x, y = panel._curves[0].getData()
    assert x.tolist() == [0, 0.03, 0.03, pytest.approx(0.1)] and y.tolist() == [0, 0, 0.7, 0.7]
    assert panel._curves[1].getData()[1].tolist() == [1.7, 1.7]
    assert panel.value_at(panel.traces[0], data, 0.05) == [("", 1.0)]


def test_a_family_of_curves(panel: WaveformPanel) -> None:
    panel.set_results([sine(step={"R": r}, scale=r) for r in (1.0, 2.0, 3.0)])
    panel.add_trace("V(a)")
    assert len(panel._curves) == 3 and len({color.name() for color in panel.shades(panel.traces[0], 3)}) == 3
    item = panel.tree.topLevelItem(0)
    assert item is not None and [item.child(row).text(0) for row in range(3)] == ["R=1", "R=2", "R=3"]
    panel.set_results([sine(step={"run": r}, scale=r) for r in range(1, 41)])
    panel.refresh()
    assert len(panel._curves) == 2, "many runs are drawn as one curve, with the nominal one on top"
    x, y = panel._curves[0].getData()
    assert np.isnan(x).sum() == 40 and np.nanmax(y) == pytest.approx(40, rel=0.01)


def test_zooming_brings_out_detail(panel: WaveformPanel) -> None:
    t = np.arange(200_000) / 2e5
    y = np.zeros(len(t))
    y[100_000] = 5
    panel.set_results([dataset({"time": t, "a": y})])
    panel.add_trace("V(a)")
    x, values = panel._curves[0].getData()
    assert len(x) < 5000 and values.max() == 5
    panel.show_range(0.49995, 0.50005)
    x, values = panel._curves[0].getData()
    assert len(x) < 30 and x[values.argmax()] == 0.5
    panel.fit()
    assert panel._curves[0].getData()[0][-1] == t[-1]


def test_theme_and_hidden_traces(panel: WaveformPanel, qtbot: QtBot) -> None:
    panel.set_results([sine()])
    panel.add_trace("V(a)")
    panel.set_theme(LIGHT)
    assert panel.color(panel.traces[0]).name() == LIGHT.series[0]
    item = panel.tree.topLevelItem(0)
    assert item is not None
    item.setCheckState(0, Qt.CheckState.Unchecked)
    qtbot.waitUntil(lambda: not panel._panes)
    item = panel.tree.topLevelItem(0)
    assert item is not None
    item.setSelected(True)
    QTest.keyClick(panel.tree, Qt.Key.Key_Delete)
    assert not panel.traces


def test_tables_and_nested_sweeps(panel: WaveformPanel) -> None:
    panel.set_results([TableDataset("Operating points", "R", [1, 2, 3], {"V(out)": [3, 2, 1]})])
    panel.add_trace("V(out)")
    assert panel._curves[0].getData()[1].tolist() == [3, 2, 1] and list(panel._panes) == ["V"]
    panel.set_results([dataset({"v-sweep": [0, 1, 0, 1], "out": [0, 1, 2, 3]}, ".dc V1 0 1 1 V2 0 1 1")])
    panel.refresh()
    assert np.isnan(panel._curves[0].getData()[0]).tolist() == [False, False, True, False, False]


def test_many_points_are_drawn_quickly(panel: WaveformPanel) -> None:
    """A generous limit, to catch loops in Python rather than slow machines."""
    import time

    t = np.arange(200_000) * 1e-6
    data = dataset({"time": np.zeros(1), "a": np.zeros(1)})
    for row in np.column_stack((t[1:], np.sin(t[1:] * 1e4))):
        data.plot.buffer.slot()[:] = row
        data.plot.buffer.commit()
    panel.set_results([data])
    begin = time.perf_counter()
    panel.add_trace("V(a)")
    for _ in range(5):
        panel.refresh()
    assert time.perf_counter() - begin < 3


# -- the analysis dialog ------------------------------------------------------------------ #


def test_analysis_dialog(qtbot: QtBot) -> None:
    dialog = AnalysisDialog([".tran 1u 7m 0 2u", ".step temp 0 50 25"])
    qtbot.addWidget(dialog)
    stop = dialog.field("Stop time")
    assert isinstance(stop, QLineEdit) and stop.text() == "7m"
    stop.setText("9m")
    start = dialog.field("Start saving at")
    assert isinstance(start, QLineEdit)
    start.clear()
    assert dialog.directive == ".tran 1u 9m 0 2u", "a gap is filled"
    stop.clear()
    assert not dialog._accept.isEnabled()
    for index in range(len(ANALYSIS_FORMS)):
        dialog.type_field.setCurrentIndex(index)
        assert dialog.directive.startswith(dialog.card)
    dialog.type_field.setCurrentText("AC sweep")
    assert dialog.directive == ".ac dec 20 1 1meg"
    assert find_directive(".step", [".step temp 0 50 25"]) is None
    assert find_directive(".step", [".STEP R1 1 2 1"]) == ".STEP R1 1 2 1"


def test_the_analysis_dialog_reads_blocks_of_directives(qtbot: QtBot) -> None:
    """An imported netlist has all its directives in one text; accepting the dialog must not shorten the run."""
    block = ".model D1 D(IS=1n)\n.options plotwinsize=0\n.tran 1u 60m 0 5u\n.meas tran t1 WHEN V(out)=0 RISE=30"
    dialog = AnalysisDialog([block])
    qtbot.addWidget(dialog)
    assert dialog.directive == ".tran 1u 60m 0 5u"


def test_setting_up_an_analysis(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(AnalysisDialog, "exec", lambda _self: QDialog.DialogCode.Accepted)
    sheet = divider()
    view = fill(window, sheet)
    window.setup_action.trigger()
    assert view.schematic.tool.name == "place"
    click(view, 0, 150)
    assert view.schematic.sheet.directives() == [".tran 1u 5m"]
    text = next(iter(view.schematic.sheet.texts.values()))
    view.schematic.update_item(text.id, "x", lambda item: setattr(item, "text", ".op\n.tran 1u 3m"))

    def longer(dialog: AnalysisDialog) -> int:
        dialog.type_field.setCurrentText("Transient")
        field = dialog.field("Stop time")
        assert isinstance(field, QLineEdit)
        field.setText("8m")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AnalysisDialog, "exec", longer)
    window.setup_action.trigger()
    assert view.schematic.sheet.texts[text.id].text == "* .op\n.tran 1u 8m"


def test_a_new_analysis_replaces_the_old_one() -> None:
    texts = [".param r=1k", ".tran 1u 5m\n+ 0 1u\n.meas tran m MAX V(out)"]
    after = write_directive(texts, ".ac", ".ac dec 20 1 1meg", is_alone=True)
    assert after == [".param r=1k", ".ac dec 20 1 1meg\n* .tran 1u 5m\n* + 0 1u\n.meas tran m MAX V(out)"]
    again = write_directive([".ac dec 20 1 1meg\n* .tran 1u 5m"], ".tran", ".tran 1u 7m", is_alone=True)
    assert again == ["* .ac dec 20 1 1meg\n.tran 1u 7m"]
    assert write_directive([".tran 1u 5m"], ".op", ".op") == [".op\n.tran 1u 5m"]
    assert write_directive([".tran 1u 5m"], ".step temp", ".step temp 0 50 25") is None
    assert write_directive([], ".ac", ".ac dec 20 1 1meg", is_alone=True) is None


def test_dialog_remembers_an_analysis_that_is_off(qtbot: QtBot) -> None:
    dialog = AnalysisDialog([".ac dec 20 1 1meg\n* .tran 1u 7m"])
    qtbot.addWidget(dialog)
    assert dialog.card == ".ac" and dialog.others_box.isHidden() and dialog.is_alone
    dialog.type_field.setCurrentText("Transient")
    assert dialog.directive == ".tran 1u 7m" and not dialog.others_box.isHidden()
    dialog.others_box.setChecked(True)
    assert not dialog.is_alone


# -- in the main window ------------------------------------------------------------------------ #


def log(window: MainWindow) -> str:  # noqa: F811
    return window.log.toPlainText()


def divider_with(*directives: str) -> Schematic:
    sheet = divider()
    sheet.add_text("\n".join(directives), P(0, 200))
    return sheet


def run(qtbot: QtBot, window: MainWindow, seconds: int = 20) -> None:  # noqa: F811
    window.log.clear_log()
    window.run()
    qtbot.waitUntil(lambda: window.simulation.is_active or window.simulation.datasets != (), timeout=5000)
    qtbot.waitUntil(lambda: not window.simulation.is_active and window.simulation._job is None, timeout=seconds * 1000)


def test_probing_into_the_viewer(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    sheet = divider()
    sheet.add_text(".tran 10u 1m", P(0, 200))
    view = fill(window, sheet)
    run(qtbot, window)
    window.probe_action.trigger()
    assert view.schematic.tool.name == "probe" and window.probe_action.isChecked()
    click(view, 50, -30)
    click(view, 100, 0)
    assert [trace.text for trace in window.waveforms.traces] == ["V(N001)", "I(R1)"]
    window.probe_action.trigger()
    assert view.schematic.tool.name == "select"
    assert window.simulation.signal_at(view.schematic, QPointF(400, 400)) == ""


@pytest.mark.ngspice
def test_transient_in_the_viewer_with_measurements(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = divider()
    source = sheet.find_component("V1")
    assert source is not None
    source.value = "SIN(0 10 1k)"
    sheet.add_text(".tran 1u 3m\n.meas tran top max V(out)\n.meas tran p avg V(out)*I(R2)\n.four 1k V(out)", P(0, 200))
    fill(window, sheet)
    run(qtbot, window)
    window.plot("V(out)*I(R1)")
    window.waveforms.refresh()
    x, y = window.waveforms._curves[0].getData()
    assert list(window.waveforms._panes) == ["W"] and y.max() == pytest.approx(25e-3, rel=1e-3)
    values = dict(re.findall(r"^(top|p) = (\S+)$", log(window), re.MULTILINE))
    assert float(values["top"]) == pytest.approx(5, rel=1e-3) and float(values["p"]) == pytest.approx(12.5e-3, rel=1e-3)
    assert "THD" in log(window)


@pytest.mark.ngspice
def test_one_analysis_after_another(  # noqa: F811
    qtbot: QtBot, real_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, panel = real_window, real_window.waveforms
    sheet = low_pass()
    sheet.add_text(".tran 10u 5m", P(0, 200))
    fill(window, sheet)
    run(qtbot, window)
    window.plot("V(out)")

    def choose(title: str, together: bool = False, **fields: str) -> None:
        def accept(dialog: AnalysisDialog) -> int:
            dialog.type_field.setCurrentText(title)
            dialog.others_box.setChecked(together)
            for name, value in fields.items():
                field = dialog.field(name)
                assert isinstance(field, QLineEdit)
                field.setText(value)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(AnalysisDialog, "exec", accept)
        window.set_up_analysis()
        run(qtbot, window)
        panel.refresh()

    choose("AC sweep")
    assert [data.kind for data in window.simulation.datasets] == [".ac"] and list(panel._panes) == ["dB", "\u00b0"]
    choose("DC sweep", From="0", To="5", Increment="1")
    assert [data.kind for data in window.simulation.datasets] == [".dc"] and len(panel._curves[0].getData()[0]) == 6
    choose("Noise")
    assert [trace.text for trace in panel.traces if not trace.error] == ["onoise_spectrum"] and panel._curves
    choose("Operating point")
    assert not panel._curves and "single point" in panel._hint.text() and not panel._hint.isHidden()
    choose("Transient")
    assert panel.analysis_field.currentText() == ".tran 10u 5m" and list(panel._panes) == ["V"]
    choose("AC sweep", together=True)
    assert {data.kind for data in window.simulation.datasets} == {".tran", ".ac"}
    assert panel.analysis_field.currentText().startswith(".ac") and "dB" in panel._panes, "the new one is shown"
    window.document.undo_stack.undo()
    assert [text.text for text in window.document.project.root_sheet.texts.values()][0].count("* ") == 4


@pytest.mark.ngspice
def test_an_empty_ac_graph_says_why(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    fill(real_window, divider_with(".ac dec 5 1 1k"))
    run(qtbot, real_window)
    real_window.plot("V(out)")
    assert "AC value" in real_window.waveforms._hint.text() and not real_window.waveforms._hint.isHidden()
    assert "The AC analysis has no signal" in log(real_window)
    assert real_window.waveforms.add_trace("V(nowhere)") and "no signal V(nowhere)" in real_window.waveforms.traces[1].error


@pytest.mark.ngspice
def test_step_and_tables(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = divider()
    sheet.add_text(".op\n.step R2 1k 3k 1k\n.meas op vo max V(out)", P(0, 200))
    fill(window, sheet)
    states: list[SimulationState] = []
    window.simulation.state_changed.connect(states.append)
    run(qtbot, window)
    assert states == [SimulationState.RUNNING, SimulationState.FINISHED], "a series looks like one simulation"
    results = window.simulation.datasets
    assert len(results) == 5 and isinstance(results[3], TableDataset)
    assert results[3].read("V(out)") == pytest.approx([5, 20 / 3, 7.5])
    assert results[4].read("vo") == pytest.approx([5, 20 / 3, 7.5])
    window.waveforms.analysis_field.setCurrentText("Operating points")
    window.plot("V(out)")
    assert window.waveforms._curves[0].getData()[0].tolist() == [1000, 2000, 3000]


@pytest.mark.ngspice
def test_monte_carlo_and_worst_case(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = divider()
    directive = sheet.add_text(".op\n.mc 200\n.meas op vo max V(out)", P(0, 200))
    view = fill(window, sheet)
    window.log.clear_log()
    window.run()
    assert "no component has a tolerance" in log(window)
    for reference in ("R1", "R2"):
        view.schematic.select([part(view, reference).id])
        window.properties.rebuild()
        field = window.properties.field("Tolerance")
        assert isinstance(field, QLineEdit)
        QTest.keyClicks(field, "10%")
        QTest.keyClick(field, Qt.Key.Key_Return)
    assert part(view, "R1").attributes == {"tolerance": "10%"}
    run(qtbot, window)
    assert "vo: min 4." in log(window) and "(201 runs)" in log(window)
    assert window.simulation.voltage("out") == pytest.approx(5), "the sheet shows the nominal values"

    view.schematic.update_item(directive.id, "x", lambda item: setattr(item, "text", ".op\n.wc V(out)"))
    run(qtbot, window)
    assert "Worst case of V(out) (.op): 4.5 to 5.5, nominal 5" in log(window)


@pytest.mark.ngspice
def test_series_can_be_stopped_and_restarted(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = divider()
    sheet.add_text(".tran 1u 2m\n.step R2 1k 500k 1k", P(0, 200))
    fill(window, sheet)
    window.run()
    qtbot.waitUntil(lambda: len(window.simulation.datasets) > 5, timeout=10_000)
    window.run()  # start over at once
    qtbot.waitUntil(lambda: len(window.simulation.datasets) > 5, timeout=10_000)
    assert [data.step["R2"] for data in window.simulation.datasets[:3]] == [1000, 2000, 3000]
    window.stop_action.trigger()
    wait_state(qtbot, window, SimulationState.FINISHED, SimulationState.IDLE)
    qtbot.wait(100)
    count = len(window.simulation.datasets)
    qtbot.wait(100)
    assert not window.simulation.is_active and len(window.simulation.datasets) == count < 500


@pytest.mark.ngspice
def test_runs_are_shared_between_processes(  # noqa: F811
    qtbot: QtBot, real_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENSIMEDA_THREADS", "2")
    monkeypatch.setattr(parallel, "_START_COST", -1.0)
    monkeypatch.setattr(parallel, "_WARM_COST", -1.0)
    fill(real_window, divider_with(".tran 10u 2m", ".step param k 1 8 1", ".meas tran top MAX V(out)"))
    real_window.simulation.may_share = True
    run(qtbot, real_window)
    assert "shared between 2 processes" in log(real_window)
    runs = [data for data in real_window.simulation.datasets if hasattr(data, "plot")]
    assert [data.step["k"] for data in runs] == list(range(1, 9)) and len(real_window.simulation.measured) == 8

    fill(real_window, divider_with(".tran 1u 50m 0 1u", ".step param k 1 60 1"))
    real_window.simulation.run()
    qtbot.waitUntil(lambda: len(real_window.simulation.datasets) > 2, timeout=20_000)
    real_window.simulation.toggle_pause()
    assert real_window.simulation.state is SimulationState.PAUSED
    real_window.simulation.toggle_pause()
    assert real_window.simulation.state is SimulationState.RUNNING
    real_window.simulation.stop()
    assert not real_window.simulation.is_active and 2 < len(real_window.simulation.datasets) < 60


@pytest.mark.ngspice
def test_operating_point_on_the_sheet(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    view = fill(window, divider())
    run(qtbot, window)
    assert not view.annotations
    window.op_action.trigger()
    assert {"10 V", "5 V", "5 mA", "-5 mA"} == {text for _, text in view.annotations}
    view.schematic.update_item(part(view, "R1").id, "Value", lambda c: setattr(c, "value", "3k"))
    assert not view.annotations, "they no longer describe the circuit"


@pytest.mark.ngspice
def test_ac_with_a_component_current(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = low_pass()
    sheet.add_text(".ac dec 20 1 100k", P(0, 200))
    fill(window, sheet)
    run(qtbot, window)
    window.plot("V(in)/I(R1)")
    (magnitude, _) = window.waveforms.value_at(window.waveforms.traces[0], window.simulation.datasets[0], 10e3)
    assert magnitude[1] == pytest.approx(60, abs=0.01), "1 kohm in dB"


@pytest.mark.ngspice
def test_real_time_waveform(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = divider()
    source = sheet.find_component("V1")
    assert source is not None
    source.value = "SIN(0 10 1k)"
    fill(window, sheet)
    window.plot("V(out)")
    window.step_field.setText("20u")
    window.realtime_action.trigger()
    panel = window.waveforms

    def last() -> float:
        return float(panel._curves[0].getData()[0][-1]) if panel._curves else 0.0

    qtbot.waitUntil(lambda: last() > 5e-3, timeout=8000)
    before = last()
    qtbot.waitUntil(lambda: last() > before, timeout=8000)
    window.stop_action.trigger()
    wait_state(qtbot, window, SimulationState.FINISHED)


@pytest.mark.ngspice
def test_digital_probe(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    window = real_window
    sheet = Schematic("gates")
    clock = sheet.place(S["voltage"], P(0, 0), value="PULSE(0 5 1u 1n 1n 1u 2u)")
    sheet.add_label("a", clock.pin_position(1))
    sheet.add_label("0", clock.pin_position(2))
    first, second = (sheet.place(S["inverter"], P(x, 0), orientation=Orientation(Rotation.R0)) for x in (200, 400))
    sheet.add_label("a", first.pin_position(1))
    sheet.add_wire(first.pin_position(2), second.pin_position(1))
    sheet.add_label("b", first.pin_position(2))
    sheet.add_label("c", second.pin_position(2))
    sheet.add_text(".tran 10n 10u", P(0, 200))
    view = fill(window, sheet)
    run(qtbot, window)
    middle = QPointF(300, 0)
    assert window.simulation.signal_at(view.schematic, middle) == "dig(b)"
    window.plot_at(middle)
    window.waveforms.refresh()
    _, y = window.waveforms._curves[0].getData()
    assert set(np.round(y, 2)) == {0, 0.7} and math.isclose(len(y) / 2, 10, abs_tol=1.5)
    assert view_of(window) is view


@pytest.mark.parametrize(("short", "full"), [("vdb(out)", "db(V(out))"), ("VM(out)", "mag(V(out))"), ("vp(out)", "ph(V(out))"),
                                             ("vr(out)", "re(V(out))"), ("vi(out)", "im(V(out))"), ("idb(R1)", "db(I(R1))")])  # fmt: skip
def test_short_names_of_spice_for_complex_signals(short: str, full: str) -> None:
    class Complex:
        x_dimension = (0, 0, -1)

        def read(self, name: str, start: int, stop: int) -> np.ndarray:
            assert name in ("V(out)", "v(out)", "I(R1)", "i(R1)")
            return np.array([3 + 4j, 1j, -2.0])[start:stop]

        def x(self, start: int, stop: int) -> np.ndarray:
            return np.arange(3.0)[start:stop]

    one, two = parse_expression(short), parse_expression(full)
    assert np.allclose(one.evaluate(Complex(), 0, 3), two.evaluate(Complex(), 0, 3))
    assert one.unit(Complex()) == two.unit(Complex())
