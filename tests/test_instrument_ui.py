"""GUI tests of the front panels and of the parts that can be operated."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QDropEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from core.engine.session import SimulationState
from core.interactive import SHAPES, is_closed, wiper_position
from core.models import Component, Point, Project, Schematic, TextKind
from core.symbols import BUILTIN_SYMBOLS as S
from tests.test_ui import at, click, drag, fill, part, real_window, settings, view_of, window  # noqa: F401
from ui.background import BackgroundAnalysis
from ui.document import Document
from ui.instruments.base import InstrumentPanel
from ui.instruments.bode_plotter import BodePlotter
from ui.instruments.generators import FunctionGenerator, WordGenerator
from ui.instruments.logic_analyzer import LogicAnalyzer
from ui.instruments.meters import DistortionAnalyzer, Multimeter
from ui.instruments.oscilloscope import Oscilloscope
from ui.instruments.widgets import Knob, QuantityField, decade_steps, quantity
from ui.items import ComponentItem
from ui.main_window import MainWindow
from ui.scene import SchematicScene
from ui.theme import DARK, LIGHT
from ui.view import PROBE_FORMAT

P = Point


def wired(sheet: Schematic, symbol: str, x: int, y: int, *nets: str, value: str | None = None, **params: str) -> Component:
    """Place a part with a label on each pin; "" leaves a pin open."""
    component = sheet.place(S[symbol], P(x, y), value=value)
    component.params.update(params)
    for (_, place), net in zip(component.pin_positions(), nets):
        if net:
            sheet.add_label(net, place)
    return component


def bench(*instruments: str, source: str = "SIN(0 1 1k)", directive: str = ".tran 5u 20m") -> Schematic:
    """A low-pass filter with a potentiometer, and instruments on "in" and "out"."""
    sheet = Schematic("bench")
    wired(sheet, "voltage", 0, 0, "in", "0", value=source)
    wired(sheet, "potentiometer", 150, 0, "in", "out", "out", value="1k", position="0")
    wired(sheet, "capacitor", 300, 0, "out", "0", value="100n")
    for index, name in enumerate(instruments):
        wired(sheet, name, index * 200, 300, "in", "out")
    if directive:
        sheet.add_text(directive, P(0, 600), TextKind.DIRECTIVE)
    return sheet


def start(qtbot: QtBot, window: MainWindow, sheet: Schematic) -> None:
    fill(window, sheet)
    window.run()
    qtbot.waitUntil(lambda: window.simulation.state is SimulationState.FINISHED, timeout=20000)


def panel_of(window: MainWindow, reference: str) -> InstrumentPanel:
    component = part(view_of(window), reference)
    panel = window.instruments.open(window.document.project.root, component.id)
    assert panel is not None
    return panel


def scope_of(window: MainWindow, reference: str = "XSC1") -> Oscilloscope:
    panel = panel_of(window, reference)
    assert isinstance(panel, Oscilloscope)
    return panel


def curve(scope: Oscilloscope, number: int) -> tuple[np.ndarray, np.ndarray]:
    x, y = scope._curves[number].getOriginalDataset()
    return (np.empty(0), np.empty(0)) if x is None else (x, y)


# -- controls ------------------------------------------------------------------------ #


def test_knob(qtbot: QtBot) -> None:
    knob = Knob("Time/div", decade_steps(1e-6, 1), "s", 1e-3)
    qtbot.addWidget(knob)
    knob.show()
    seen: list[float] = []
    knob.changed.connect(seen.append)
    knob.turn(1)
    QTest.keyClick(knob, Qt.Key.Key_Down)
    QTest.keyClick(knob, Qt.Key.Key_Down)
    assert seen == [2e-3, 1e-3, 5e-4]
    wheel = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, 240), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)  # fmt: skip
    QApplication.sendEvent(knob, wheel)
    assert knob.value == 2e-3
    QTest.mousePress(knob, Qt.MouseButton.LeftButton, pos=QPoint(30, 40))
    QTest.mouseMove(knob, QPoint(30, 24))
    QTest.mouseRelease(knob, Qt.MouseButton.LeftButton, pos=QPoint(30, 24))
    assert knob.value == 0.01, "8 pixels per position"
    QTest.mouseDClick(knob, Qt.MouseButton.LeftButton, pos=QPoint(30, 40))
    assert knob.value == 1e-3
    count = len(seen)
    knob.set_value(7e-4)
    assert knob.value == 7e-4 and len(seen) == count, "setting it from outside gives no signal"
    knob.turn(100)
    assert knob.value == 1


def test_decade_steps() -> None:
    assert decade_steps(1e-3, 0.02) == [1e-3, 2e-3, 5e-3, 0.01, 0.02]
    assert quantity(math.nan, "V") == "\u2013" and quantity(-math.inf, "V") == "\u2212\u221e"


@pytest.mark.parametrize(
    ("text", "value"), [("4.7k", 4700), ("2 MHz", 2e6), ("10 kHz", 1e4), ("3u", 3e-6), ("1meg", 1e6), ("abc", 50), ("-5", 1)]
)
def test_quantity_field(qtbot: QtBot, text: str, value: float) -> None:
    field = QuantityField(50, "Hz", low=1e-6)
    qtbot.addWidget(field)
    field.selectAll()
    QTest.keyClicks(field, text)
    QTest.keyClick(field, Qt.Key.Key_Return)
    assert field.value == pytest.approx(value if value != 1 else 1e-6)


def test_quantity_field_accepts_its_own_text(qtbot: QtBot) -> None:
    for value, unit in ((2.2e-6, "s"), (0.5, "V"), (3.3e6, "Hz"), (5e-3, "V"), (47.0, "%")):
        field = QuantityField(value, unit)
        qtbot.addWidget(field)
        text = field.text()
        field.selectAll()
        QTest.keyClicks(field, text)
        QTest.keyClick(field, Qt.Key.Key_Return)
        assert field.value == pytest.approx(value), text


# -- operating parts --------------------------------------------------------------------- #


def interactive_sheet() -> Schematic:
    sheet = Schematic("parts")
    wired(sheet, "switch", 0, 0, "a", "b")
    wired(sheet, "button", 0, 100, "c", "d")
    wired(sheet, "potentiometer", 150, 0, "e", "f", "g", value="10k")
    return sheet


def test_parts_are_operated_with_the_mouse_while_live(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, interactive_sheet())
    switch, button, pot = (part(view, name) for name in ("S1", "S2", "RV1"))
    click(view, 0, 0)
    assert not is_closed(switch.params), "a click only selects while nothing is running"
    view.schematic.is_live = True
    click(view, 0, 0)
    assert is_closed(switch.params) and view.schematic.selected_ids == [switch.id]
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=at(view, 0, 100))
    assert is_closed(button.params)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=at(view, 0, 100))
    assert not is_closed(button.params)
    drag(view, (150, 0), (150, -17))
    assert wiper_position(pot) == pytest.approx(0.75, abs=0.03)
    assert pot.position == P(150, 0)
    window.document.undo_stack.undo()
    assert wiper_position(pot) == 0.5, "one drag is one undo step"


def test_parts_are_operated_with_keys(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, interactive_sheet())
    switch, pot = part(view, "S1"), part(view, "RV1")
    view.setFocus()
    view.schematic.select([switch.id])
    QTest.keyClick(view.viewport(), Qt.Key.Key_Space)
    assert is_closed(switch.params)
    view.schematic.select([pot.id])
    view.schematic.is_live = True
    QTest.keyClick(view.viewport(), Qt.Key.Key_Up)
    QTest.keyClick(view.viewport(), Qt.Key.Key_Up, Qt.KeyboardModifier.ShiftModifier)
    assert wiper_position(pot) == pytest.approx(0.61)
    view.schematic.is_live = False
    QTest.keyClick(view.viewport(), Qt.Key.Key_Up)
    assert pot.position == P(150, -10) and wiper_position(pot) == pytest.approx(0.61), "the arrows move parts again"


def test_tuning_merges_undo_steps_and_saves(qtbot: QtBot, tmp_path: Path) -> None:
    document = Document()
    sheet = document.project.root_sheet
    pot = sheet.place(S["potentiometer"], P(0, 0))
    seen: list[bool] = []
    document.component_tuned.connect(lambda _sheet, _id, electrical: seen.append(electrical))
    for position in ("0.6", "0.7", "0.8"):
        document.tune(document.project.root, pot.id, params={**pot.params, "position": position})
    document.tune(document.project.root, pot.id, attributes={"note": "x"})
    assert seen == [True, True, True, False] and document.undo_stack.count() == 2
    document.tune(document.project.root, pot.id, attributes={"note": "x", "other": "y"})
    assert document.undo_stack.count() == 3, "another setting is another step"
    document.undo_stack.undo()
    document.undo_stack.undo()
    document.undo_stack.undo()
    assert pot.params["position"] == "0.5" and pot.attributes == {}


def test_led_and_display_light_up(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("lights")
    wired(sheet, "voltage", 0, 0, "vcc", "0", value="DC 5")
    wired(sheet, "switch", 100, 0, "vcc", "a")
    wired(sheet, "resistor", 200, 0, "a", "b", value="150")
    wired(sheet, "led", 300, 0, "b", "0")
    wired(sheet, "seven_segment", 450, 0, "vcc", "", "vcc", "", "", "", "", "", "common")
    wired(sheet, "resistor", 600, 0, "common", "0", value="100")
    view = fill(real_window, sheet)
    led, display = part(view, "LED1"), part(view, "DS1")

    def levels(component: Component) -> dict[str, float]:
        item = view.schematic.item_for(component.id)
        assert isinstance(item, ComponentItem)
        return item.levels

    real_window.simulation.start_realtime(1e-4, 1.0)
    qtbot.waitUntil(lambda: levels(display).get("a", 0) > 0.5, timeout=8000)
    assert view.schematic.is_live
    assert levels(display)["c"] > 0.5 and levels(display)["b"] < 0.05 and levels(led)["light"] < 0.05
    click(view, 100, 0)
    qtbot.waitUntil(lambda: levels(led)["light"] > 0.5, timeout=5000)
    assert real_window.simulation.state is SimulationState.RUNNING, "it was not restarted"
    view.viewport().grab()
    real_window.simulation.stop()


def test_a_blown_fuse_is_shown_and_reported_once(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("fuse")
    wired(sheet, "voltage", 0, 0, "vcc", "0", value="DC 5")
    fuse = wired(sheet, "fuse", 100, 0, "vcc", "out", value="1")
    wired(sheet, "resistor", 200, 0, "out", "0", value="1")
    sheet.add_text(".tran 10u 10m", P(0, 200))
    start(qtbot, real_window, sheet)
    item = view_of(real_window).schematic.item_for(fuse.id)
    assert isinstance(item, ComponentItem) and item.levels == {"blown": 1.0}
    assert real_window.log.toPlainText().count("F1 has blown") == 1
    real_window.live_display.update()
    assert real_window.log.toPlainText().count("F1 has blown") == 1
    fuse.value = "10"
    real_window.document.sheet_changed.emit(sheet.name)
    assert real_window.live_display.levels(fuse) == {}, "nothing is known after a change"


# -- windows ----------------------------------------------------------------------------------- #

ALL = ("oscilloscope2", "oscilloscope4", "function_generator", "multimeter", "bode_plotter", "distortion_analyzer",
       "logic_analyzer", "word_generator")  # fmt: skip


def test_every_instrument_opens_by_double_click_in_both_themes(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("all")
    parts = [sheet.place(S[name], P(200 * (index % 4), 250 * (index // 4))) for index, name in enumerate(ALL)]
    view = fill(window, sheet)
    view.fit()
    for component in parts:
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=at(view, component.position.x, component.position.y))
        assert component.id in window.instruments.panels, component.reference
        dock = window.instruments.dock(component.id)
        assert dock.isFloating() and dock.windowTitle().startswith(component.reference)
    for theme in (LIGHT, DARK):
        window.set_theme(theme)
        for panel in window.instruments.panels.values():
            assert panel.bench.theme is theme
            panel.grab()
    first = parts[0].id
    panel = window.instruments.panels[first]
    window._activate_item(first)
    assert window.instruments.panels[first] is panel, "it is not opened twice"
    dock = window.instruments.dock(first)
    dock.setFloating(False)
    assert not dock.isFloating()
    dock.close()
    assert first not in window.instruments.panels
    view.schematic.select([parts[1].id])
    view.schematic.delete_selection()
    assert parts[1].id not in window.instruments.panels, "the panel goes with the part"
    window.document._replace(Project.single(Schematic("other")), None)
    assert not window.instruments.panels


def test_instruments_only_work_on_the_top_level(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    sheet = bench("oscilloscope2")
    fill(window, sheet)
    with qtbot.waitSignal(window.instruments.message):
        assert window.instruments.open("elsewhere", part(view_of(window), "XSC1").id) is None


def test_a_failing_panel_is_not_retried(window: MainWindow, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    fill(window, bench("multimeter"))
    panel = panel_of(window, "XMM1")
    calls: list[int] = []

    def fail() -> None:
        calls.append(1)
        raise RuntimeError("broken")

    panel.refresh = fail  # type: ignore[method-assign]
    window.instruments._refresh_all()
    window.instruments._refresh_all()
    assert len(calls) == 1 and "an instrument failed" in caplog.text


# -- oscilloscope ----------------------------------------------------------------------------------- #


def test_scope_shows_and_measures(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    start(qtbot, window, bench("oscilloscope2"))
    scope = scope_of(window)
    scope.timebase.turn(-1)  # 0.5 ms/div: five periods
    x, y = curve(scope, 1)
    assert x[0] <= -5 and x[-1] >= 5 and len(x) > 900
    assert scope.capture.triggered
    assert np.interp(0, x, y) == pytest.approx(0, abs=0.02) and np.interp(0.25, x, y) > 0.6, "a rising edge in the middle"
    texts = [scope.table.item(0, column).text() for column in range(9)]
    assert texts[0].startswith("2") and texts[6] == "1 kHz" and texts[7] == "50.0 %"
    scope.volts[1].turn(-1)
    assert curve(scope, 1)[1].max() == pytest.approx(2, rel=0.01), "0.5 V/div doubles the height"
    scope.offsets[1].turn(10)
    assert curve(scope, 1)[1].max() == pytest.approx(3, rel=0.01)
    scope.channel_boxes[2].click()
    assert len(curve(scope, 2)[0]) == 0
    assert part(view_of(window), "XSC1").attributes["volts1"] == "0.5"


def test_scope_trigger_settings(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    start(qtbot, window, bench("oscilloscope2", source="SIN(2 1 1k)"))
    scope = scope_of(window)
    assert not scope.capture.triggered, "in Auto the signal is shown without a trigger"
    assert len(curve(scope, 1)[0])
    before = scope.capture
    scope.mode.choose("Normal")
    scope.timebase.turn(-1)
    assert scope.capture is before, "in Normal the old picture stays"
    scope.couplings[1].choose("AC")
    assert scope.capture.triggered
    scope.couplings[1].choose("DC")
    scope.store(level=2.5)
    assert scope.capture.triggered
    scope.slope.choose("Falling")
    x, y = curve(scope, 1)
    assert np.interp(-0.1, x, y) > 2.5 > np.interp(0.1, x, y)
    scope.kind.choose("Pulse")
    assert scope.width_field.isEnabled() and scope.trigger.width == 1e-3
    scope.store(width=1e-4)
    assert scope.capture.triggered, "each dip below 2.5 V lasts longer than 0.1 ms"
    scope._level_line.setValue(1.5)
    scope._level_line.sigDragged.emit(scope._level_line)
    assert scope.level.value == 1.5


def test_scope_scrolls_through_a_recording(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    start(qtbot, window, bench("oscilloscope2", source="SIN(5 1 1k)"))
    scope = scope_of(window)
    scope.timebase.turn(-1)
    assert scope.capture.origin == pytest.approx(0.0175, rel=0.01)
    scope.slider.setValue(0)
    assert scope.capture.origin == pytest.approx(0.0025, rel=0.01)


def test_scope_xy_and_cursors(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    start(qtbot, window, bench("oscilloscope4"))
    scope = scope_of(window)
    scope.cursor_box.click()
    assert scope._cursor_lines[0].isVisible()
    assert "1/\u0394T = 250 Hz" in scope.time_readout.text() and scope.table.item(0, 11).text()
    scope.xy_box.click()
    x, y = curve(scope, 1)
    assert len(x) and x.min() == pytest.approx(-1, abs=0.01) and x.max() == pytest.approx(1, abs=0.01)
    assert y.max() == pytest.approx(1 / math.hypot(1, 2 * math.pi * 0.1), rel=0.02), "B is the filtered signal"
    assert not scope._cursor_lines[0].isVisible() and len(curve(scope, 2)[0]) == 0
    scope.grab()


def test_probe_is_dropped_on_a_wire(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    sheet = bench("oscilloscope2")
    wire = sheet.add_wire(P(0, -30), P(0, -80))
    start(qtbot, window, sheet)
    scope, view = scope_of(window), view_of(window)
    source = part(view, "V1")
    capacitor = part(view, "C1")
    target = capacitor.pin_position(1)
    mime = QMimeData()
    mime.setData(PROBE_FORMAT, json.dumps({"component": scope.component_id, "pin": 1}).encode())

    def drop(x: float, y: float) -> None:
        view.dropEvent(QDropEvent(QPointF(at(view, x, y)), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                                  Qt.KeyboardModifier.NoModifier))  # fmt: skip

    assert scope.net(1) == "in"
    drop(target.x, target.y)
    assert scope.net(1) == "out" and "\u2192" in scope.handles[1].text()
    assert curve(scope, 1)[1].max() < 0.9
    assert any("XSC1 A" in text for _, text in window._annotations(view.schematic))
    drop(wire.start.x, wire.start.y - 25)
    assert scope.net(1) == "in" and scope.part.attributes["probe1"].partition(":")[0] != scope.component_id
    drop(700, 700)
    assert scope.net(1) == "in", "nothing there"
    scope.handles[2].detached.emit()
    drop(target.x, target.y)
    QTest.mouseDClick(scope.handles[1], Qt.MouseButton.LeftButton)
    assert scope.net(1) == "in" and "probe1" not in scope.part.attributes
    assert source.id != capacitor.id


def test_single_sweep_while_running(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    fill(real_window, bench("oscilloscope2", source="SIN(0 1 50)", directive=""))
    scope = scope_of(real_window)
    scope.store(timebase=2e-3)
    real_window.simulation.start_realtime(1e-4, 1.0)
    qtbot.waitUntil(lambda: scope.capture.triggered, timeout=8000)
    scope.arm_single()
    assert "Waiting" in scope.status.text()
    qtbot.waitUntil(lambda: not scope.is_running, timeout=5000)
    frozen = scope.capture
    qtbot.wait(150)
    assert scope.capture is frozen and frozen.triggered
    scope.run_button.click()
    qtbot.waitUntil(lambda: scope.capture is not frozen, timeout=3000)
    real_window.simulation.stop()


def test_frame_rate(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    fill(real_window, bench("oscilloscope4", source="SIN(0 1 200)", directive=""))
    scope = scope_of(real_window)
    real_window.simulation.start_realtime(1e-5, 0.2)
    qtbot.waitUntil(lambda: scope.capture.triggered, timeout=8000)
    frames: list[float] = []
    original = scope.draw

    def draw() -> None:
        original()
        scope.plot.viewport().repaint()
        frames.append(time.perf_counter())

    scope.draw = draw  # type: ignore[method-assign]
    qtbot.wait(1500)
    real_window.simulation.stop()
    rate = (len(frames) - 1) / (frames[-1] - frames[0])
    print(f"{rate:.0f} frames per second")
    assert rate >= 30


# -- generators ---------------------------------------------------------------------------------------- #


def test_function_generator_panel(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("fg")
    wired(sheet, "function_generator", 0, 0, "a", "0")
    fill(window, sheet)
    panel = panel_of(window, "XFG1")
    assert isinstance(panel, FunctionGenerator)
    for shape in SHAPES:
        panel.shapes[shape].click()
        assert panel.part.params["shape"] == shape
        assert panel.knobs["duty"].isEnabled() == (shape in ("square", "triangle"))
    panel.knobs["frequency"].turn(1)
    assert panel.part.params["frequency"] == "1100" and "1.1 kHz" in panel.display.text()
    panel.fields["amplitude"].selectAll()
    QTest.keyClicks(panel.fields["amplitude"], "250m")
    QTest.keyClick(panel.fields["amplitude"], Qt.Key.Key_Return)
    assert panel.part.params["amplitude"] == "0.25" and panel.knobs["amplitude"].value == 0.25
    window.document.undo_stack.undo()
    assert panel.knobs["amplitude"].value != 0.25, "the panel follows undo"
    panel.part.params["frequency"] = "junk"
    panel.reload()
    assert panel.knobs["frequency"].value == 1000


def test_generator_is_turned_live(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("live")
    wired(sheet, "function_generator", 0, 0, "a", "0", frequency="100")
    wired(sheet, "oscilloscope2", 200, 0, "a")
    fill(real_window, sheet)
    generator, scope = panel_of(real_window, "XFG1"), scope_of(real_window)
    assert isinstance(generator, FunctionGenerator)
    scope.store(timebase=5e-3)
    real_window.simulation.start_realtime(5e-5, 1.0)
    qtbot.waitUntil(lambda: scope.capture.triggered, timeout=8000)
    generator.shapes["square"].click()
    generator.fields["frequency"].changed.emit(200.0)

    def seen() -> bool:
        scope.update_table()
        return scope.table.item(0, 6).text().startswith("200") and scope.table.item(0, 5).text().startswith(("1 V", "999", "99"))

    qtbot.waitUntil(seen, timeout=5000)
    assert real_window.simulation.state is SimulationState.RUNNING
    real_window.simulation.stop()


def test_word_generator_panel(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("digital")
    lines = [f"d{bit}" for bit in range(8)]
    wired(sheet, "word_generator", 0, 0, *lines)
    wired(sheet, "logic_analyzer", 300, 0, *lines)
    sheet.place(S["ground"], P(150, 300))
    sheet.add_text(".tran 10u 10m", P(0, 400))
    fill(real_window, sheet)
    panel = panel_of(real_window, "XWG1")
    assert isinstance(panel, WordGenerator)
    panel.words.setPlainText("12 zz")
    panel.apply()
    assert panel.note.text() and panel.part.params["words"] != "12 zz"
    panel.words.setPlainText("a5 3c")
    panel.apply()
    assert panel.part.params["words"] == "A5 3C" and panel.bits.text().count("\n") == 7
    panel.restart_button.click()
    qtbot.waitUntil(lambda: real_window.simulation.state is SimulationState.FINISHED, timeout=20000)
    analyzer = panel_of(real_window, "XLA1")
    assert isinstance(analyzer, LogicAnalyzer)
    # Cursors at 3.5 and 4.5 ms: the fourth and the fifth word.
    analyzer.store(cursor1=3.5, cursor2=4.5)
    assert (analyzer.value_at(0), analyzer.value_at(1)) == (0x3C, 0xA5)
    assert "3C hex" in analyzer.values.text()
    analyzer.store(timebase=5e-4, source="D0")
    x, y = analyzer._curves[1].getOriginalDataset()
    assert np.interp(0.9, x, y) < np.interp(1.1, x, y), "D0 rises one division from the left"
    panel.pattern_buttons["Count to FF"].click()
    assert panel.part.params["words"].split()[-1] == "FF"
    analyzer.run_button.click()
    assert not analyzer.is_running
    analyzer.grab()


# -- meters ------------------------------------------------------------------------------------------------ #


def test_multimeter(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("dmm")
    wired(sheet, "voltage", 0, 0, "a", "0", value="SIN(2 1 1k)")
    wired(sheet, "multimeter", 200, 0, "a", "0")
    sheet.add_text(".tran 5u 200m", P(0, 300))
    fill(real_window, sheet)
    meter = panel_of(real_window, "XMM1")
    assert isinstance(meter, Multimeter) and meter.read() == "- - -"
    real_window.run()
    qtbot.waitUntil(lambda: real_window.simulation.state is SimulationState.FINISHED, timeout=20000)
    assert meter.display.text() == "2 V"
    meter.couplings["AC"].click()
    assert meter.display.text().startswith("707")
    meter.modes["dB"].click()
    assert meter.part.params["mode"] == "dB" and meter.display.text() == "-3.01 dB", "dB measures like V, so it stays valid"
    meter.reference.changed.emit(0.7071)
    assert meter.display.text() in ("0.00 dB", "-0.00 dB")
    meter.modes["A"].click()
    assert meter.display.text() == "- - -", "another resistance: the old results no longer hold"


def test_multimeter_ohms_and_amperes(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("dmm")
    wired(sheet, "resistor", 0, 0, "a", "0", value="4.7k")
    wired(sheet, "multimeter", 200, 0, "a", "0", mode="Ohm")
    wired(sheet, "voltage", 0, 200, "b", "0", value="DC 10")
    wired(sheet, "multimeter", 200, 200, "b", "c", mode="A")
    wired(sheet, "resistor", 400, 200, "c", "0", value="1k")
    wired(sheet, "multimeter", 400, 0, "x", "0", mode="Ohm")
    start(qtbot, real_window, sheet)
    texts = []
    for reference in ("XMM1", "XMM2", "XMM3"):
        meter = panel_of(real_window, reference)
        assert isinstance(meter, Multimeter)
        texts.append(meter.read())
    assert texts == ["4.7 k\u03a9", "10 mA", "OL"]


def test_distortion_analyzer(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("thd")
    wired(sheet, "voltage", 0, 0, "a", "0", value="SIN(0 1 1k)")
    wired(sheet, "bvoltage", 200, 0, "b", "0", value="V=V(a)+0.1*V(a)**3")
    wired(sheet, "distortion_analyzer", 400, 0, "b")
    sheet.add_text(".tran 1u 40m 0 1u", P(0, 300))
    start(qtbot, real_window, sheet)
    analyzer = panel_of(real_window, "XSA1")
    assert isinstance(analyzer, DistortionAnalyzer)
    # sin + 0.1 sin^3 = 1.075 sin(x) - 0.025 sin(3x)
    for window_name in ("Hann", "Blackman-Harris", "Rectangular"):
        analyzer.window_box.choose(window_name)
        assert analyzer.result is not None, analyzer.values.text()
        assert analyzer.result.thd == pytest.approx(0.025 / 1.075, rel=0.01), window_name
        assert analyzer.result.frequency == pytest.approx(1000, rel=1e-3)
    assert "dB" in analyzer.values.text() and analyzer.thd.text() == "2.33 %"
    analyzer.scale_box.choose("Linear")
    analyzer.span_box.choose("32 periods")
    assert analyzer.result is not None
    analyzer.grab()


# -- Bode ------------------------------------------------------------------------------------------------------- #


def test_bode_follows_the_potentiometer(qtbot: QtBot, real_window: MainWindow) -> None:  # noqa: F811
    fill(real_window, bench("bode_plotter", directive=""))
    plotter = panel_of(real_window, "XBP1")
    assert isinstance(plotter, BodePlotter)

    def cutoff() -> float:
        found = plotter.response.cutoffs() if plotter.response is not None else []
        return found[0] if found else math.nan

    # The potentiometer has 1 kohm from end to end, with the wiper tied to pin 2.
    qtbot.waitUntil(lambda: not math.isnan(cutoff()), timeout=20000)
    first = cutoff()
    pot = part(view_of(real_window), "RV1")
    for position in np.linspace(0.05, 0.5, 20):
        view_of(real_window).schematic.tune(pot.id, {**pot.params, "position": f"{position:.3f}"})
        qtbot.wait(5)
    qtbot.waitUntil(lambda: abs(math.log2(cutoff() / first)) == pytest.approx(1, abs=0.05), timeout=8000)
    assert real_window.simulation.state is SimulationState.IDLE, "no simulation is needed"
    assert "Hz" in plotter.summary.text() and "dB" in plotter.readout.text()
    plotter.store(start=1000.0, stop=100.0)
    qtbot.waitUntil(lambda: plotter.response is None, timeout=5000)
    assert plotter.summary.text()
    plotter.grab()


def test_bode_without_a_source_explains_itself(qtbot: QtBot, window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("none")
    wired(sheet, "resistor", 0, 0, "in", "0", value="1k")
    wired(sheet, "bode_plotter", 200, 0, "in", "in")
    fill(window, sheet)
    plotter = panel_of(window, "XBP1")
    assert isinstance(plotter, BodePlotter)
    qtbot.waitUntil(lambda: "source" in plotter.summary.text(), timeout=3000)


def test_background_analysis_reports_a_process_that_fails(qtbot: QtBot) -> None:
    for command in (("no-such-program-at-all",), ("cmd", "/c", "exit", "3")):
        background = BackgroundAnalysis(command=command)
        errors: list[str] = []
        background.request("a", ["t", ".end"], [], lambda _data, error: errors.append(error))
        qtbot.waitUntil(lambda: bool(errors), timeout=5000)
        assert "stopped" in errors[0] and not background.is_busy
        background.close()


def test_scene_type(window: MainWindow) -> None:  # noqa: F811
    assert isinstance(view_of(window).schematic, SchematicScene) and not view_of(window).schematic.is_live
