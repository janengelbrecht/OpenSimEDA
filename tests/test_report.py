"""Pictures, reports, and the dialog that finds component values."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest
from PySide6.QtCore import QRectF, QSettings, QSize, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtPdf import QPdfDocument
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QComboBox, QDialog, QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

from core.api import table
from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.models import ModelError, Point, Project, Schematic
from core.optimize import GoalKind
from tests.fake_ngspice import FakeNgspice
from tests.test_api import low_pass
from tests.test_models import attenuator_project
from tests.test_ui import close, fill, make_window, view_of
from ui.document import Document
from ui.main_window import MainWindow
from ui.optimize_dialog import OptimizeDialog
from ui.report import Contents, Report, ReportDialog, ReportError, Section, graph_picture, make_report, sheet_picture
from ui.theme import DARK, LIGHT
from ui.waveform import SPECTRUM, WaveformPanel


@pytest.fixture
def window(qtbot: QtBot, tmp_path: Path) -> Iterator[MainWindow]:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    yield window
    close(window)


@pytest.fixture
def panel(qtbot: QtBot) -> WaveformPanel:
    panel = WaveformPanel(DARK)
    qtbot.addWidget(panel)
    panel.resize(700, 300)
    panel.show()
    panel.set_results([table("Mine", "time", [0, 1, 2, 3], {"a": [0, 5, 0, 5], "b": [1, 2, 3, 4], "c": [9, 9, 9, 9]})])
    for name in "abc":
        panel.add_trace(name)
    panel.traces[2].visible = False
    panel.refresh()
    return panel


def colors(image: QImage) -> set[str]:
    return {image.pixelColor(x, y).name() for x in range(0, image.width(), 2) for y in range(0, image.height(), 2)}


# -- pictures ------------------------------------------------------------------------ #


def test_a_sheet_becomes_a_picture_on_white(qtbot: QtBot, tmp_path: Path) -> None:
    picture = sheet_picture(low_pass(".op"), "Main")
    assert picture is not None
    root = ElementTree.fromstring(picture.svg())
    text = "".join(root.itertext())
    assert "R1" in text and "100n" in text and ".op" in text
    for suffix, start in ((".svg", b"<?xml"), (".pdf", b"%PDF"), (".png", b"\x89PNG"), (".bmp", b"BM")):
        path = tmp_path / f"a{suffix}"
        picture.save(path)
        assert path.read_bytes().startswith(start)
    found = colors(QImage(str(tmp_path / "a.png")))
    assert "#ffffff" in found and LIGHT.symbol in found and DARK.canvas not in found
    with pytest.raises(ReportError):
        picture.save(tmp_path / "a.gif")
    assert QImage(str(tmp_path / "a.bmp")).size() == QImage(str(tmp_path / "a.png")).size()
    for suffix in (".svg", ".pdf", ".png", ".bmp"):
        with pytest.raises(ReportError):
            picture.save(tmp_path / "nowhere" / f"a{suffix}")
    assert sheet_picture(Project.single(Schematic("Main")), "Main") is None


def test_a_graph_becomes_a_picture(panel: WaveformPanel, tmp_path: Path) -> None:
    picture = graph_picture(panel)
    assert picture is not None
    text = [part for part in "".join(ElementTree.fromstring(picture.svg()).itertext()).split()]
    assert "a" in text and "b" in text and "c" not in text and "Time" in " ".join(text)
    picture.save(tmp_path / "g.png")
    found = colors(QImage(str(tmp_path / "g.png")))
    assert {"#ffffff", LIGHT.series[0], LIGHT.series[1]} <= found and LIGHT.series[2] not in found
    panel.show_range(0, 1)
    copy = panel.copy_for(LIGHT, panel.size())
    assert copy._x_range == (0, 1) and [trace.text for trace in copy.traces] == ["a", "b"]
    assert len(panel.traces) == 3 and panel.traces[2].text == "c"
    panel.clear_traces()
    assert graph_picture(panel) is None


def test_the_graph_is_the_same_at_every_resolution(panel: WaveformPanel, tmp_path: Path) -> None:
    """The axes were once drawn in another size than the curves."""
    picture = graph_picture(panel)
    assert picture is not None
    size = picture.size.toSize()
    expected = QImage(size, QImage.Format.Format_RGB32)
    expected.fill(Qt.GlobalColor.white)
    painter = QPainter(expected)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    picture.paint(painter, QRectF(0, 0, size.width(), size.height()))
    painter.end()
    found = {}
    for suffix in (".png", ".bmp"):
        picture.save(tmp_path / f"g{suffix}")
        found[suffix] = QImage(str(tmp_path / f"g{suffix}"))
    picture.save(tmp_path / "g.pdf")
    document = QPdfDocument()
    document.load(str(tmp_path / "g.pdf"))
    page = document.render(0, size * 2)
    document.close()
    for suffix, source in ((".pdf", page), (".svg", QSvgRenderer(picture.svg().encode()))):
        image = QImage(size * 2, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        if isinstance(source, QImage):
            painter.drawImage(0, 0, source)
        else:
            source.render(painter)
        painter.end()
        found[suffix] = image
    for suffix, image in found.items():
        print(suffix, difference(image, expected))
        assert difference(image, expected) < (3 if suffix in (".png", ".bmp") else 6), suffix


def test_the_graph_fills_its_picture(panel: WaveformPanel) -> None:
    copy = panel.copy_for(LIGHT, QSize(900, 460))
    whole = QRectF(0, 0, 900, 460)
    image = QImage(900, 460, QImage.Format.Format_RGB32)
    painter = QPainter(image)
    copy.paint_plots(painter, whole)  # as the file is made: the layout may change here
    painter.end()
    for pane in copy._panes.values():
        assert pane.getViewBox().sceneBoundingRect().right() > 870
        for side in ("bottom", "left"):
            label = pane.getAxis(side).label
            text = label.mapRectToScene(label.boundingRect()).adjusted(4, 4, -4, -4)  # has an empty edge
            numbers = pane.getAxis(side).sceneBoundingRect()
            assert whole.contains(text), side
            if side == "bottom":
                assert text.top() > numbers.top() + 14, "the title is drawn over the numbers"


def difference(image: QImage, other: QImage) -> float:
    """Return how much two pictures differ, as the root mean square of coarse blocks."""
    blocks = []
    for item in (image, other):
        small = item.scaled(120, 60, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        small = small.convertToFormat(QImage.Format.Format_Grayscale8)
        blocks.append(np.array([[small.pixelColor(x, y).red() for x in range(120)] for y in range(60)], dtype=float))
    return float(np.sqrt(np.mean((blocks[0] - blocks[1]) ** 2)))


def test_a_spectrum_is_copied_as_one(panel: WaveformPanel) -> None:
    panel.mode_field.setCurrentText(SPECTRUM)
    assert panel.copy_for(LIGHT, panel.size()).mode == SPECTRUM


# -- reports ------------------------------------------------------------------------------ #


def test_a_report_has_what_was_asked_for(panel: WaveformPanel) -> None:
    project = low_pass()
    project.root_sheet.find_component("R1").attributes["tolerance"] = "5%"
    report = make_report(Contents("A <filter>", "Made by me", netlist=True), project, panel, [{"fc": 1591.5}], netlist="V1 in 0 1")
    page = report.html()
    assert [section.title for section in report.sections] == ["Notes", "Schematic", "Results: Mine", "Measurements", "Parts", "Netlist"]
    assert "A &lt;filter&gt;" in page and "1591.5" in page and "5%" in page and page.count("<svg") == 2
    assert "http" not in page.replace("http://www.w3.org", "").replace("https://www.w3.org", "").split("<svg")[0]
    several = make_report(Contents("x", sheets=False, graph=False, parts=False), project, panel, [{"a": 1.0}, {"a": 3.0}], False)
    assert several.sections[0].rows == (("a", "1", "3", "2"),) and "changed after" in several.sections[0].text


def test_every_sheet_is_included(panel: WaveformPanel) -> None:
    report = make_report(Contents("x", graph=False), attenuator_project(), panel, [])
    titles = [section.title for section in report.sections]
    assert len([title for title in titles if title.startswith("Schematic: ")]) == 2
    assert any("/" in row[0] for row in report.sections[-1].rows)


def test_long_reports_go_on_over_pages(tmp_path: Path, qtbot: QtBot) -> None:
    rows = tuple((f"R{number}", "1k", "a description " * 20) for number in range(150))
    report = Report("Long", [Section("Parts", header=("a", "b", "c"), rows=rows), Section("Text", "line\n" * 200, is_code=True)])
    path = tmp_path / "long.pdf"
    report.save(path)
    assert path.read_bytes().count(b"/Type /Page\n") >= 5
    with pytest.raises(ReportError):
        report.save(tmp_path / "long.doc")
    with pytest.raises(ReportError):
        report.save(tmp_path / "nowhere" / "long.pdf")


def test_the_menu_makes_reports_and_pictures(window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([(str(tmp_path / "sheet"), "PDF (*.pdf)"), (str(tmp_path / "report.html"), ""), (str(tmp_path / "no" / "x.svg"), ""), ("", "")])
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: next(answers))
    monkeypatch.setattr(ReportDialog, "exec", lambda _dialog: QDialog.DialogCode.Accepted)
    warned: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **_k: warned.append(a[2]))
    assert not window.export_sheet() and not window.export_graph()
    fill(window, low_pass())
    assert window.export_sheet() and (tmp_path / "sheet.pdf").exists()
    assert window.export_report() and "Schematic" in (tmp_path / "report.html").read_text("utf-8")
    assert not window.export_sheet() and warned
    assert not window.export_sheet()


# -- finding values --------------------------------------------------------------------------- #


def dialog_for(qtbot: QtBot, project: Project, *selected: str) -> OptimizeDialog:
    document = Document()
    document.import_project(project, "test")
    dialog = OptimizeDialog(document, set(selected))
    document.setParent(dialog)
    qtbot.addWidget(dialog)
    return dialog


def test_the_dialog_offers_parts_and_measurements(qtbot: QtBot) -> None:
    dialog = dialog_for(qtbot, low_pass(".param gain=5 other={gain*2}", ".meas ac fc WHEN mag(V(out))=0.7"), "R1")
    names = [dialog.parts_table.item(row, 1).text() for row in range(dialog.parts_table.rowCount())]
    assert names == ["R1", "C1", "gain"]
    variable, = dialog.variables()
    assert (variable.name, variable.low, variable.high, variable.series) == ("R1", 100, 10_000, "E24")
    measure = dialog.goals_table.cellWidget(0, 0)
    assert isinstance(measure, QComboBox) and measure.currentText() == "fc"
    with pytest.raises(ModelError, match="fc"):
        dialog.goals()
    dialog.goals_table.item(0, 2).setText("1k")
    dialog.add_goal("MAX V(out)", GoalKind.MINIMIZE)
    first, second = dialog.goals()
    assert first.target == 1000 and second.kind is GoalKind.MINIMIZE
    dialog._remove_goal()
    assert len(dialog.goals()) == 1
    dialog.parts_table.item(0, 3).setText("x")
    assert not dialog.start() and "R1" in dialog.status.text()
    dialog.parts_table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
    assert not dialog.start() and "Tick" in dialog.status.text()


@pytest.mark.ngspice
def test_found_values_are_written_on_the_sheet(qtbot: QtBot) -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    dialog = dialog_for(qtbot, low_pass(".ac dec 20 10 1meg", ".meas ac fc WHEN mag(V(out))=0.70711"), "R1", "C1")
    document = dialog._document
    dialog.goals_table.item(0, 2).setText("10k")
    dialog.budget_field.setValue(60)
    with qtbot.waitSignal(dialog.process.finished, timeout=30_000):
        assert dialog.start() and dialog.start_button.text() == "Stop"
    assert dialog.apply_button.isEnabled() and "simulations" in dialog.status.text(), dialog.status.text()
    assert float(dialog.goals_table.item(0, 4).text()) == pytest.approx(10e3, rel=0.02)
    assert dialog.apply()
    sheet = document.project.root_sheet
    assert sheet.find_component("R1").value == dialog.parts_table.item(0, 6).text()
    document.undo_stack.undo()
    assert sheet.find_component("R1").value == "1k" and sheet.find_component("C1").value == "100n"


def test_a_search_can_be_stopped_or_fail(qtbot: QtBot) -> None:
    dialog = dialog_for(qtbot, low_pass(".op"), "R1")
    dialog.goals_table.cellWidget(0, 0).setCurrentText("MAX V(nowhere)")
    dialog.goals_table.item(0, 2).setText("1")
    with qtbot.waitSignal(dialog.process.finished, timeout=30_000):
        assert dialog.start()
        dialog.start_button.click()
    assert dialog.status.text() == "Stopped." and not dialog.apply_button.isEnabled()
    dialog.values = {"R1": 5.0}
    with dialog._document.edit("Main", "Edit") as sheet:
        sheet.add_wire(Point(0, 0), Point(0, 500))
    assert not dialog.apply() and "changed" in dialog.status.text()


def test_the_dialog_opens_from_the_window(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    fill(window, low_pass())
    view = view_of(window)
    view.schematic.select([window.document.project.root_sheet.find_component("C1").id])
    seen: list[list[str]] = []
    monkeypatch.setattr(OptimizeDialog, "exec", lambda dialog: seen.append([v.name for v in dialog.variables()]))
    window.optimize()
    assert seen == [["C1"]]