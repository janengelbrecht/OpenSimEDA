"""Curves and measurements as CSV, and zooming to an area."""

from __future__ import annotations

import csv
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

from core.analysis.csv_export import DECIMAL_COMMA, Block, curves, write_curves, write_measurements
from core.analysis.dataset import TableDataset
from core.analysis.deck import AnalysisError
from core.analysis.expression import ExpressionError, parse_expression
from core.api import Circuit, table
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from tests.fake_ngspice import FakeNgspice
from tests.test_api import low_pass
from tests.test_ui import close, fill, make_window, view_of
from ui.main_window import MainWindow
from ui.theme import DARK
from ui.waveform import NYQUIST, SPECTRUM, WaveformPanel

LEFT = Qt.MouseButton.LeftButton


def rows_of(path: Path, separator: str = ",") -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.reader(file, delimiter=separator))


def timed(x: list[float], **columns: list[complex]) -> TableDataset:
    return table("Mine", "time", x, columns)


# -- files --------------------------------------------------------------------------- #


def test_every_point_of_an_expression_is_written(tmp_path: Path) -> None:
    x = np.linspace(0, 1, 70_001)
    data = table("Mine", "time", list(x), {"a": list(x * 2), "b": list(x + 1)})
    path = tmp_path / "a.csv"
    assert write_curves(path, curves([data], [parse_expression("a*b"), parse_expression("integ(a)")])) == 70_001
    rows = rows_of(path)
    assert rows[0][0] == "time [s]" and rows[0][1].startswith("a*b") and len(rows) == 70_002
    numbers = np.array(rows[1:], dtype=float)
    assert numbers[:, 0] == pytest.approx(x) and numbers[:, 1] == pytest.approx(2 * x * (x + 1))
    assert numbers[-1, 2] == pytest.approx(1, rel=1e-6)


def test_runs_share_an_axis_only_if_it_is_the_same(tmp_path: Path) -> None:
    path, a = tmp_path / "a.csv", [parse_expression("a")]
    first, same, other = timed([0, 1, 2], a=[1, 2, 3]), timed([0, 1, 2], a=[4, 5, 6]), timed([0, 5], a=[7, np.nan])
    write_curves(path, curves([first, same], a))
    assert rows_of(path)[1:] == [["0", "1", "4"], ["1", "2", "5"], ["2", "3", "6"]]
    write_curves(path, curves([first, other], a))
    assert rows_of(path)[1:] == [["0", "1", "0", "7"], ["1", "2", "5", ""], ["2", "3", "", ""]]


def test_decimal_comma(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    write_curves(path, curves([timed([0, 0.5], a=[1.25, -2e-9])], [parse_expression("a")]), DECIMAL_COMMA)
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert rows_of(path, ";")[1:] == [["0", "1,25"], ["0,5", "-2e-09"]]
    write_measurements(path, [{"fc": 1.5}, {"x": 2}], DECIMAL_COMMA)
    assert rows_of(path, ";") == [["run", "fc", "x"], ["1", "1,5", ""], ["2", "", "2"]]


def test_complex_values(tmp_path: Path) -> None:
    data = table("Mine", "frequency", [1, 10], {"a": [1j, 0]})
    path, a = tmp_path / "a.csv", [parse_expression("a"), parse_expression("mag(a)")]
    write_curves(path, curves([data], a))
    rows = rows_of(path)
    assert rows[0][1:3] == ["a [dB]", "a [\u00b0]"] and rows[1] == ["1", "0", "90", "1"] and rows[2][1] == ""
    write_curves(path, curves([data], a[:1], is_cartesian=True))
    assert rows_of(path)[0][1:] == ["a [real]", "a [imaginary]"] and rows_of(path)[1] == ["1", "0", "1"]


def test_a_spectrum_shows_its_peak() -> None:
    x = np.arange(1000) / 1000
    data = table("Mine", "time", list(x), {"a": list(2 * np.sin(2 * np.pi * 50 * x))})
    block = curves([data], [parse_expression("a")], "Hann")[0]
    found = block.read(0, block.rows)
    peak = found[found[:, 1].argmax()]
    assert block.titles[0] == "frequency [Hz]" and peak == pytest.approx([50, 6.02], abs=0.6)
    with pytest.raises(AnalysisError):
        curves([table("Mine", "frequency", [1, 2], {"a": [1, 2]})], [parse_expression("a")], "Hann")
    with pytest.raises(ExpressionError):
        curves([data], [parse_expression("V(nowhere)")])


def test_big_results_are_quick(tmp_path: Path) -> None:
    table_of = np.random.default_rng(1).normal(size=(400_000, 3))
    begin = time.perf_counter()
    write_curves(tmp_path / "a.csv", [Block(("x", "a", "b"), len(table_of), lambda start, end: table_of[start:end])])
    assert time.perf_counter() - begin < 8


@pytest.mark.ngspice
def test_a_simulation_agrees_with_theory(tmp_path: Path) -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    circuit = Circuit(low_pass(".ac dec 20 10 1meg"))
    results = circuit.run()
    path = tmp_path / "a.csv"
    write_curves(path, curves(results.runs, [parse_expression("V(out)")]))
    numbers = np.array(rows_of(path)[1:], dtype=float)
    expected = 1 / (1 + 2j * np.pi * numbers[:, 0] * 1e-4)
    assert numbers[:, 1] == pytest.approx(20 * np.log10(abs(expected)), abs=1e-3)
    assert numbers[:, 2] == pytest.approx(np.degrees(np.angle(expected)), abs=1e-2)
    circuit.release()


# -- the graph -------------------------------------------------------------------------- #


@pytest.fixture
def panel(qtbot: QtBot) -> WaveformPanel:
    panel = WaveformPanel(DARK)
    qtbot.addWidget(panel)
    panel.resize(1000, 400)
    panel.show()
    x = np.linspace(0, 1, 500)
    panel.set_results([table("Mine", "time", list(x), {"a": list(np.sin(20 * x)), "b": list(x)})])
    panel.add_trace("a")
    panel.add_trace("b")
    panel.refresh()
    return panel


def drag(panel: WaveformPanel, start: tuple[float, float], end: tuple[float, float]) -> None:
    """Drag between places given as parts of the plot area."""
    box = next(iter(panel._panes.values())).getViewBox()
    area = box.sceneBoundingRect()
    spots = [QPoint(round(area.left() + x * area.width()), round(area.top() + y * area.height())) for x, y in (start, end)]
    target = panel.plots.viewport()
    QTest.mousePress(target, LEFT, pos=spots[0])
    for part in (0.3, 0.6, 1.0):
        QTest.mouseMove(target, spots[0] + (spots[1] - spots[0]) * part)
        QTest.qWait(30)
    QTest.mouseRelease(target, LEFT, pos=spots[1])


def test_a_box_in_the_graph_is_enlarged(panel: WaveformPanel) -> None:
    QTest.qWait(60)
    box = next(iter(panel._panes.values())).getViewBox()
    (x0, x1), (y0, y1) = box.viewRange()
    panel.zoom_button.click()
    drag(panel, (0.25, 0.25), (0.5, 0.75))
    panel.refresh()
    (low, high), (bottom, top) = box.viewRange()
    assert (low, high) == pytest.approx((x0 + 0.25 * (x1 - x0), x0 + 0.5 * (x1 - x0)), abs=0.02)
    assert (bottom, top) == pytest.approx((y0 + 0.25 * (y1 - y0), y0 + 0.75 * (y1 - y0)), abs=0.05)
    panel.fit()
    assert box.viewRange()[0] == pytest.approx((x0, x1), abs=0.02)
    panel.zoom_button.click()
    drag(panel, (0.25, 0.5), (0.5, 0.5))
    (low, high) = box.viewRange()[0]
    assert high - low == pytest.approx(x1 - x0, rel=0.02) and low < x0  # moved, not enlarged


def test_what_is_shown_is_exported(panel: WaveformPanel) -> None:
    panel.show_range(0.1, 0.2)
    block, = panel.curves()
    assert block.rows == 500 and [title[0] for title in block.titles] == ["t", "a", "b"]
    panel.traces[0].visible = False
    assert len(panel.curves()[0].titles) == 2
    panel.mode_field.setCurrentText(SPECTRUM)
    panel.refresh()
    assert "dB" in panel.curves()[0].titles[1]
    panel.mode_field.setCurrentText(NYQUIST)
    panel.refresh()
    assert panel.curves() == []


# -- the window --------------------------------------------------------------------------- #


@pytest.fixture
def window(qtbot: QtBot, tmp_path: Path) -> Iterator[MainWindow]:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


def test_an_area_of_the_sheet_fills_the_view(window: MainWindow) -> None:
    fill(window, low_pass())
    view = view_of(window)
    view.fit()
    before, target = view.zoom, view.viewport()
    start, end = QPoint(100, 100), QPoint(100 + target.width() // 4, 100 + target.height() // 4)
    middle = view.mapToScene((start + end) / 2)
    window.zoom_area_action.trigger()
    QTest.mousePress(target, LEFT, pos=start)
    QTest.mouseMove(target, end)
    target.grab()
    QTest.mouseRelease(target, LEFT, pos=end)
    assert view.zoom == pytest.approx(4 * before, rel=0.05) and not view.is_zooming_area
    center = view.mapToScene(target.rect().center())
    assert (center - middle).manhattanLength() < 5
    assert not view.schematic.selected_ids
    view.zoom_to(QRectF(0, 0, 0.001, 0.001))
    assert view.zoom <= 20.01


def test_the_tool_in_use_is_kept(window: MainWindow) -> None:
    view = view_of(window)
    window.wire_action.trigger()
    tool = view.schematic.tool.name
    view.start_area_zoom()
    QTest.mouseClick(view.viewport(), LEFT, pos=QPoint(50, 50))  # not a box
    assert view.is_zooming_area and not window.document.project.root_sheet.wires
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert not view.is_zooming_area and view.schematic.tool.name == tool != "select"
    assert view.viewport().cursor().shape() is Qt.CursorShape.CrossCursor
    view.schematic.tool.move(QPointF(0, 0))


def test_the_menu_writes_numbers(window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not window.export_data() and not window.export_measurements()
    window.waveforms.set_results([timed([0, 0.5], a=[1, 2.5])])
    window.waveforms.add_trace("a")
    window.simulation.measured = [{"fc": 1.5}]
    comma, point = "CSV with decimal comma (*.csv)", "CSV with decimal point (*.csv)"
    answers = iter([(str(tmp_path / "a"), comma), (str(tmp_path / "b.csv"), point), (str(tmp_path / "no" / "c.csv"), point), ("", ""),
                    (str(tmp_path / "graph.bmp"), "")])  # fmt: skip
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: next(answers))
    warned: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **_k: warned.append(a[2]))
    window.waveforms.data_requested.emit()
    assert rows_of(tmp_path / "a.csv", ";")[2] == ["0,5", "2,5"]
    assert window.export_measurements() and rows_of(tmp_path / "b.csv") == [["run", "fc"], ["1", "1.5"]]
    assert not window.export_data() and "Cannot write" in warned[0]
    assert not window.export_data()
    window.waveforms.picture_requested.emit()
    assert (tmp_path / "graph.bmp").read_bytes().startswith(b"BM")