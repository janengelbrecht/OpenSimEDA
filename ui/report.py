"""Pictures of sheets and graphs for print, and reports made of them.

Everything is drawn with the light theme on white, whatever the window uses,
and as vectors.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QMarginsF, QMimeData, QRectF, QSize, QSizeF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QPageLayout, QPageSize, QPainter, QPdfWriter, QPen
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtSvg import QSvgGenerator
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.models import Project, SymbolKind
from ui.document import Document
from ui.items import SchematicItem, make_font
from ui.scene import SchematicScene
from ui.theme import LIGHT
from ui.waveform import WaveformPanel

PICTURE_SUFFIXES = (".svg", ".pdf", ".png", ".bmp")
_MARGIN = 20.0
_PNG_SCALE = 3.0
_GRAPH = QSizeF(900, 460)
_DPI = 96
_LINE = 15.0


class ReportError(Exception):
    """A picture or report that could not be made."""


@dataclass(frozen=True)
class Picture:
    """Something to draw, at any size.

    Attributes:
        size: Its natural size, in pixels of 1/96 inch.
        paint: Draws it in a rectangle.
    """

    size: QSizeF
    paint: Callable[[QPainter, QRectF], None]

    def save(self, path: Path) -> None:
        """Write a file of the kind its suffix tells.

        Raises:
            ReportError: if the kind is unknown or the file cannot be written.
        """
        suffix = path.suffix.lower()
        size = QSize(round(self.size.width()), round(self.size.height()))
        if suffix == ".svg":
            _write(path, self.svg().encode())
        elif suffix in (".png", ".bmp"):
            if not self.image(path).save(str(path)):
                raise ReportError(f"cannot write {path}")
        elif suffix == ".pdf":
            writer = QPdfWriter(str(path))
            writer.setResolution(_DPI * 10)
            page = QPageSize(QSizeF(size) * 72 / _DPI, QPageSize.Unit.Point, "", QPageSize.SizeMatchPolicy.ExactMatch)
            writer.setPageLayout(QPageLayout(page, QPageLayout.Orientation.Portrait, QMarginsF()))
            painter = _begin(writer, path)
            painter.scale(10, 10)
            self.paint(painter, QRectF(0, 0, size.width(), size.height()))
            painter.end()
        else:
            raise ReportError(f"pictures can be written as {', '.join(PICTURE_SUFFIXES)}")

    def image(self, path: Path | None = None) -> QImage:
        """Return the picture in dots, on white."""
        size = QSize(round(self.size.width()), round(self.size.height()))
        image = QImage(size * _PNG_SCALE, QImage.Format.Format_RGB32)
        image.setDotsPerMeterX(round(_DPI * _PNG_SCALE / 0.0254))
        image.setDotsPerMeterY(round(_DPI * _PNG_SCALE / 0.0254))
        image.fill(Qt.GlobalColor.white)
        painter = _begin(image, path)
        painter.scale(_PNG_SCALE, _PNG_SCALE)
        self.paint(painter, QRectF(0, 0, size.width(), size.height()))
        painter.end()
        return image

    def for_clipboard(self) -> QMimeData:
        """Return the picture both as vectors and as dots; the program that pastes chooses."""
        data = QMimeData()
        data.setData("image/svg+xml", self.svg().encode())
        data.setImageData(self.image())
        return data

    def print_on(self, printer: QPrinter) -> None:
        """Print it in the middle of a page, as large as fits, but no more than twice its natural size.

        Raises:
            ReportError: if the printer does not answer.
        """
        painter = _begin(printer, None)
        page = QRectF(painter.viewport())
        scale = min(page.width() / self.size.width(), page.height() / self.size.height(), 2 * printer.resolution() / _DPI)
        painter.translate((page.width() - scale * self.size.width()) / 2, (page.height() - scale * self.size.height()) / 2)
        painter.scale(scale, scale)
        self.paint(painter, QRectF(0, 0, self.size.width(), self.size.height()))
        painter.end()

    def svg(self) -> str:
        """Return the picture as SVG."""
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        generator = QSvgGenerator()
        generator.setOutputDevice(buffer)
        generator.setResolution(_DPI)
        size = QSize(round(self.size.width()), round(self.size.height()))
        generator.setSize(size)
        generator.setViewBox(QRectF(0, 0, size.width(), size.height()))
        painter = _begin(generator, None)
        self.paint(painter, QRectF(0, 0, size.width(), size.height()))
        painter.end()
        return bytes(buffer.data().data()).decode("utf-8")


def _begin(device: QImage | QPdfWriter | QPrinter | QSvgGenerator, path: Path | None) -> QPainter:
    painter = QPainter()
    if not painter.begin(device):
        raise ReportError(f"cannot write {path}" if path is not None else "the picture could not be drawn")
    painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
    return painter


def _write(path: Path, data: bytes) -> None:
    try:
        path.write_bytes(data)
    except OSError as exc:
        raise ReportError(f"cannot write {path}: {exc.strerror}") from exc


def sheet_picture(project: Project, name: str) -> Picture | None:
    """Return a picture of a sheet; None if it is empty."""
    document = Document()  # of its own, so that nothing in the window notices
    document.project = project
    scene = SchematicScene(document, name, LIGHT, document)
    area = QRectF()
    for item in scene.items():
        if isinstance(item, SchematicItem):
            area = area.united(item.sceneBoundingRect())
    if area.isEmpty() and not project.sheets[name].components:
        return None
    area = area.adjusted(-_MARGIN, -_MARGIN, _MARGIN, _MARGIN)

    def paint(painter: QPainter, target: QRectF) -> None:
        assert document is not None  # keeps the scene alive
        scene.render(painter, target, area)

    return Picture(area.size(), paint)


def graph_picture(panel: WaveformPanel) -> Picture | None:
    """Return a picture of the graph on display, with a legend; None if there are no curves."""
    names = panel.legend()
    if not names or not panel.results:
        return None
    copy = panel.copy_for(LIGHT, QSize(round(_GRAPH.width()), round(_GRAPH.height())))
    if not copy.has_curves:
        return None
    colors = copy.legend()
    metrics = QFontMetricsF(make_font(8.5))
    rows: list[list[tuple[str, str, float]]] = [[]]
    left = 0.0
    for text, color in colors:
        width = metrics.horizontalAdvance(text) + 40
        if rows[-1] and left + width > _GRAPH.width() - 80:
            rows.append([])
            left = 0.0
        rows[-1].append((text, color, left))
        left += width
    below = 20.0 * len(rows) + 6
    whole = QSizeF(_GRAPH.width(), _GRAPH.height() + below)

    def paint(painter: QPainter, target: QRectF) -> None:
        painter.save()
        painter.translate(target.topLeft())
        painter.scale(target.width() / whole.width(), target.height() / whole.height())
        copy.paint_plots(painter, QRectF(0, 0, _GRAPH.width(), _GRAPH.height()))
        painter.setFont(make_font(8.5))
        for number, row in enumerate(rows):
            y = _GRAPH.height() + 13 + 20 * number
            for text, color, x in row:
                painter.setPen(QPen(QColor(color), 3))
                painter.drawLine(int(76 + x), int(y), int(94 + x), int(y))
                painter.setPen(LIGHT.color("text"))
                painter.drawText(QRectF(100 + x, y - 10, 900, 20), Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()

    return Picture(whole, paint)


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Section:
    """A part of a report: a heading, with a picture, a table or text below it."""

    title: str
    text: str = ""
    is_code: bool = False
    picture: Picture | None = None
    header: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()


@dataclass
class Report:
    """A document about a circuit."""

    title: str
    sections: list[Section] = field(default_factory=list)
    date: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M"))

    def save(self, path: Path) -> None:
        """Write the report as HTML or PDF, by the suffix.

        Raises:
            ReportError: if the kind is unknown or the file cannot be written.
        """
        if path.suffix.lower() in (".html", ".htm"):
            _write(path, self.html().encode())
        elif path.suffix.lower() == ".pdf":
            _PdfPages(path, self).write()
        else:
            raise ReportError("reports can be written as .pdf or .html")

    def html(self) -> str:
        """Return the report as a page that needs no other files."""
        parts = [f"<h1>{html.escape(self.title)}</h1><p class=date>{html.escape(self.date)}</p>"]
        for section in self.sections:
            parts.append(f"<h2>{html.escape(section.title)}</h2>")
            if section.text:
                text = html.escape(section.text)
                parts.append(f"<pre>{text}</pre>" if section.is_code else f"<p class=text>{text}</p>")
            if section.picture is not None:
                svg = section.picture.svg()
                parts.append(f"<figure>{_scalable(svg[svg.index('<svg') :])}</figure>")
            if section.rows:
                head = "".join(f"<th>{html.escape(cell)}</th>" for cell in section.header)
                body = "".join("<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in row) + "</tr>" for row in section.rows)
                parts.append(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")
        return _PAGE.replace("$title", html.escape(self.title)).replace("$body", "\n".join(parts))


def _scalable(svg: str) -> str:
    """Let the width of the page decide, but never enlarge the picture."""
    return re.sub(r'<svg width="[^"]*" height="[^"]*"', "<svg", svg, count=1).replace("<svg", '<svg style="max-width:100%"', 1)


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>$title</title>
<style>
body { font: 15px/1.5 "Segoe UI", sans-serif; color: #1f2730; max-width: 960px; margin: 40px auto; padding: 0 20px; }
h1 { margin-bottom: 0; } h2 { margin-top: 36px; border-bottom: 1px solid #c5ccd5; padding-bottom: 4px; }
.date { color: #66717e; margin-top: 4px; } .text { white-space: pre-wrap; } figure { margin: 0; } figure svg { width: 100%; height: auto; }
pre { background: #f4f6f8; padding: 12px; overflow-x: auto; } table { border-collapse: collapse; }
th, td { text-align: left; padding: 4px 18px 4px 0; border-bottom: 1px solid #e3e7ec; } th { color: #66717e; }
@media print { h2 { break-after: avoid; } figure, tr { break-inside: avoid; } }
</style></head><body>
$body
</body></html>
"""


class _PdfPages:
    """Lays a report out on A4 pages. Lengths are in pixels of 1/96 inch."""

    def __init__(self, path: Path, report: Report) -> None:
        self._path, self._report = path, report
        self._writer = QPdfWriter(str(path))
        self._writer.setTitle(report.title)
        self._writer.setResolution(_DPI * 10)
        layout = QPageLayout(QPageSize(QPageSize.PageSizeId.A4), QPageLayout.Orientation.Portrait, QMarginsF(18, 18, 18, 18),
                             QPageLayout.Unit.Millimeter)  # fmt: skip
        self._writer.setPageLayout(layout)
        self._width, self._height = self._writer.width() / 10, self._writer.height() / 10 - 24
        self._y = 0.0
        self._page = 1

    def write(self) -> None:
        """Draw all pages."""
        self._painter = painter = _begin(self._writer, self._path)
        painter.scale(10, 10)
        self._text(self._report.title, 17, "text", bold=True)
        self._text(self._report.date, 8.5, "muted")
        self._foot()
        for section in self._report.sections:
            self._y += 18
            height = 0.0
            if section.picture is not None:
                size = section.picture.size
                scale = min(self._width / size.width(), 0.62 * self._height / size.height(), 1.6)
                height = size.height() * scale
            self._reserve(26 + max(height, 3 * _LINE))
            self._text(section.title, 12, "text", bold=True)
            self._y += 4
            if section.text:
                for line in section.text.splitlines():
                    self._text(line or " ", 7 if section.is_code else 9.5, "text", mono=section.is_code)
            if section.picture is not None:
                width = section.picture.size.width() * height / section.picture.size.height()
                section.picture.paint(painter, QRectF((self._width - width) / 2, self._y, width, height))
                self._y += height
            if section.rows:
                self._table(section.header, section.rows)
        painter.end()

    def _reserve(self, height: float) -> None:
        """Start a new page if there is not enough room."""
        if self._y > 0 and self._y + height > self._height:
            self._writer.newPage()
            self._y = 0.0
            self._page += 1
            self._foot()

    def _foot(self) -> None:
        self._painter.setFont(make_font(8))
        self._painter.setPen(LIGHT.color("muted"))
        area = QRectF(0, self._height + 6, self._width, 18)
        self._painter.drawText(area, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(self._page))

    def _text(self, text: str, points: float, role: str, bold: bool = False, mono: bool = False) -> None:
        font = make_font(points, bold, mono)
        wrap = Qt.TextFlag.TextWrapAnywhere if mono else Qt.TextFlag.TextWordWrap
        needed = QFontMetricsF(font).boundingRect(QRectF(0, 0, self._width, 1e5), int(wrap.value), text).height()
        self._reserve(needed)
        self._painter.setFont(font)
        self._painter.setPen(LIGHT.color(role))
        self._painter.drawText(QRectF(0, self._y, self._width, needed + 4), int(wrap.value), text)
        self._y += needed

    def _table(self, header: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
        font, bold = make_font(8.5), make_font(8.5, bold=True)
        metrics = QFontMetricsF(bold)
        widths = [min(max(metrics.horizontalAdvance(row[column]) for row in (header, *rows)) + 16, 0.6 * self._width)
                  for column in range(len(header))]  # fmt: skip
        shrink = min(1.0, self._width / sum(widths))
        widths = [width * shrink for width in widths]

        def draw(cells: Iterable[str], role: str, is_head: bool) -> None:
            self._painter.setFont(bold if is_head else font)
            self._painter.setPen(LIGHT.color(role))
            x = 0.0
            for cell, width in zip(cells, widths):
                shown = metrics.elidedText(cell, Qt.TextElideMode.ElideRight, width - 8)
                self._painter.drawText(QRectF(x, self._y, width, _LINE), Qt.AlignmentFlag.AlignVCenter, shown)
                x += width
            self._y += _LINE
            self._painter.setPen(QPen(LIGHT.color("border"), 0.5))
            self._painter.drawLine(0, round(self._y), round(sum(widths)), round(self._y))
            self._y += 2

        draw(header, "muted", True)
        for row in rows:
            page = self._page
            self._reserve(_LINE + 2)
            if self._page != page:
                draw(header, "muted", True)
            draw(row, "text", False)


@dataclass(frozen=True)
class Contents:
    """What a report should have."""

    title: str
    notes: str = ""
    sheets: bool = True
    graph: bool = True
    measurements: bool = True
    parts: bool = True
    netlist: bool = False


def make_report(
    contents: Contents, project: Project, waveforms: WaveformPanel, measured: Sequence[Mapping[str, float]],
    is_current: bool = True, netlist: str = "",
) -> Report:  # fmt: skip
    """Put a report together.

    Args:
        measured: The figures of each run, by name.
        is_current: Whether the results belong to the circuit as it is drawn.
        netlist: The text of the netlist, if it is wanted.
    """
    report = Report(contents.title)
    if contents.notes.strip():
        report.sections.append(Section("Notes", contents.notes.strip()))
    if contents.sheets:
        for name in sorted(project.sheets, key=lambda name: name != project.root):
            if (picture := sheet_picture(project, name)) is not None:
                report.sections.append(Section(f"Schematic: {name}" if len(project.sheets) > 1 else "Schematic", picture=picture))
    warning = "" if is_current else "The circuit was changed after this simulation."
    if contents.graph and (graph := graph_picture(waveforms)) is not None:
        report.sections.append(Section(f"Results: {waveforms.analysis_field.currentText()}", warning, picture=graph))
    names = list(dict.fromkeys(name for values in measured for name in values))
    if contents.measurements and names:
        header: tuple[str, ...] = ("Measurement", "Value")
        rows: list[tuple[str, ...]] = []
        for name in names:
            figures = [values[name] for values in measured if name in values]
            if len(measured) == 1:
                rows.append((name, f"{figures[0]:.6g}"))
            else:
                header = ("Measurement", "Smallest", "Largest", "Runs")
                rows.append((name, f"{min(figures):.6g}", f"{max(figures):.6g}", str(len(figures))))
        report.sections.append(Section("Measurements", warning, header=header, rows=tuple(rows)))
    if contents.parts and (parts := _parts(project)):
        report.sections.append(Section("Parts", header=("Part", "Value", "Tolerance", "Description"), rows=tuple(parts)))
    if netlist:
        report.sections.append(Section("Netlist", netlist, is_code=True))
    return report


def _parts(project: Project) -> list[tuple[str, ...]]:
    found = []
    for name, sheet in project.sheets.items():
        for part in sheet.components.values():
            if part.symbol.kind is SymbolKind.DEVICE:
                where = part.reference if name == project.root else f"{name}/{part.reference}"
                about = part.symbol.description or part.symbol.name
                found.append((where, " ".join(part.value.split()), part.attributes.get("tolerance", ""), about))
    return sorted(found, key=lambda row: [(int(t) if t.isdigit() else 0, t) for t in re.findall(r"\d+|\D+", row[0])])


class ReportDialog(QDialog):
    """Asks what a report should contain."""

    def __init__(self, title: str, has_graph: bool, has_measurements: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Export Report")
        self.resize(460, 400)
        self.title_field, self.notes_field = QLineEdit(title), QPlainTextEdit()
        self.notes_field.setPlaceholderText("Optional: what the circuit is for, who made it")
        self.sheets_box, self.graph_box = QCheckBox("Schematic of every sheet"), QCheckBox("Graph on display")
        self.measurements_box, self.parts_box = QCheckBox("Measurements"), QCheckBox("List of parts")
        self.netlist_box = QCheckBox("Netlist")
        for box, is_available in ((self.sheets_box, True), (self.graph_box, has_graph), (self.measurements_box, has_measurements), (self.parts_box, True)):  # fmt: skip
            box.setChecked(is_available)
            box.setEnabled(is_available)
        if not has_graph:
            self.graph_box.setText("Graph on display (add a trace in the waveform viewer first)")
        if not has_measurements:
            self.measurements_box.setText("Measurements (there are no results of .meas directives)")
        form = QFormLayout()
        form.addRow("Title", self.title_field)
        form.addRow("Notes", self.notes_field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        for box in (self.sheets_box, self.graph_box, self.measurements_box, self.parts_box, self.netlist_box):
            layout.addWidget(box)
        layout.addWidget(buttons)

    @property
    def contents(self) -> Contents:
        """What the user has chosen."""
        return Contents(
            self.title_field.text().strip() or "Circuit", self.notes_field.toPlainText(), self.sheets_box.isChecked(),
            self.graph_box.isChecked(), self.measurements_box.isChecked(), self.parts_box.isChecked(), self.netlist_box.isChecked(),
        )  # fmt: skip
