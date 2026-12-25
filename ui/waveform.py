"""The waveform viewer: traces of expressions, spectra, Nyquist plots, cursors."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
import pyqtgraph as pg
from numpy.typing import NDArray
from PySide6.QtCore import QPointF, QRectF, QSize, QSizeF, QStringListModel, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontDatabase, QIcon, QImage, QKeyEvent, QPainter, QPen, QPixmap, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.analysis.csv_export import Block, curves
from core.analysis.dataset import Dataset, TableDataset, curve, digital_levels, is_monotonic
from core.analysis.deck import AnalysisError
from core.analysis.expression import FUNCTIONS, Expression, ExpressionError, parse_expression
from core.analysis.special import Roots, describe
from core.analysis.spectrum import WINDOWS, spectrum
from core.engine.buffers import RingBuffer
from core.probing import format_quantity
from io_parsers.plt import PlotPage, PlotPane
from ui.items import make_font
from ui.theme import Theme
from ui.view import opengl_available

Array = NDArray[Any]

MAX_TRACES = 8
WAVEFORM, SPECTRUM, NYQUIST = "Waveform", "Spectrum (FFT)", "Nyquist"
_DIGITAL, _PHASE = "digital", "\u00b0"
_LIVE_ROWS = 50_000
_REFRESH_MS = 40
_MAX_SMOOTH = 1500
_PRINT_WIDTH = 1.6  # of curves, in pixels of 1/96 inch
_NOISE_FLOOR = 1e-9  # weaker parts of a spectrum are rounding errors
_MAX_SHADES = 12  # runs of a series that get a colour of their own
_NO_PREFIX = frozenset({"", "dB", _PHASE, _DIGITAL, "V\u00b2", "A\u00b2", "\u00b0C"})
_READ_SECONDS = 0.1  # for each run and trace, before the program answers again
_READ_PAUSE_MS = 10
_TYPICAL = ("onoise_spectrum", "gain", "impedance")
"""What to plot of a noise analysis or a frequency response, if nothing is chosen."""
_ROOTS = "roots"  # the name of the pane with poles and zeros
_SILENT = "All values are zero, which has no level in dB.\nGive the source at the input an AC value, such as AC 1."
_POINT = "These results are a single point, so there is no curve.\nChoose Simulate > Show Operating Point to see the values on the sheet."
_HINT = (
    "Run a simulation, then type a signal such as V(out) above,\n"
    "or use Simulate \u203a Probe and click a wire or a component."
)


@dataclass(eq=False)
class Trace:
    """One expression on display. It keeps its colour as others come and go."""

    expression: Expression
    slot: int
    visible: bool = True
    error: str = ""

    @property
    def text(self) -> str:
        return self.expression.text

    @property
    def digital_node(self) -> str:
        """The node name if this is a plain digital signal."""
        match = re.fullmatch(r"dig\(\s*([^()]+?)\s*\)", self.text, re.IGNORECASE)
        return match.group(1).casefold() if match else ""


@dataclass
class _Line:
    """A curve to be drawn, in display coordinates."""

    pane: str
    x: Array
    y: Array
    color: QColor
    width: float = 2.0


class _Axis(pg.AxisItem):  # type: ignore[misc]
    """Shows decades as 1k, 10k, ... instead of powers of ten."""

    is_printed = False

    def paint(self, painter: QPainter, option: Any, widget: Any) -> None:
        if not self.is_printed:
            super().paint(painter, option, widget)
            return
        # Normally a recording is played, which Qt enlarges by the resolution of a printer or picture.
        painter.save()
        painter.setFont(self.style["tickFont"])
        if (parts := self.generateDrawSpecs(painter)) is not None:
            self.drawPicture(painter, *parts)
        painter.restore()

    def logTickStrings(self, values: Sequence[float], _scale: float, _spacing: float) -> list[str]:
        # Labels at 1, 2 and 5 only; more would run into each other.
        texts = [format_quantity(10.0**value, "").replace(" ", "") for value in values]
        return [text if round(10.0 ** (value % 1), 3) in (1, 2, 5, 10) else "" for value, text in zip(values, texts)]


class _ZoomBox(pg.ViewBox):  # type: ignore[misc]
    """Zooms to a box that is dragged with the mouse, if asked to."""

    def showAxRect(self, area: QRectF, **options: Any) -> None:
        if self.mouseEnabled()[1]:
            super().showAxRect(area, padding=0, **options)
        else:  # the rows of digital signals keep their height
            self.setXRange(area.left(), area.right(), padding=0)
            self.sigRangeChangedManually.emit(self.state["mouseEnabled"])


class _TraceTree(QTreeWidget):
    """The legend, with the values at the cursors."""

    remove_requested = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.remove_requested.emit()
        else:
            super().keyPressEvent(event)


class WaveformPanel(QWidget):
    """Plots expressions of simulation results.

    Quantities with different units go in separate panes with a common
    horizontal axis. Results with several runs give a family of curves.

    Signals:
        message: A hint or an error for the user.
        picture_requested: The graph should be saved as a picture.
        data_requested: The computed curves should be saved as numbers.
    """

    message = Signal(str)
    picture_requested = Signal()
    data_requested = Signal()

    def __init__(self, theme: Theme, parent: QWidget | None = None, use_opengl: bool = True) -> None:
        super().__init__(parent)
        self._theme = theme
        self._uses_opengl = use_opengl and opengl_available()
        self.traces: list[Trace] = []
        self._groups: dict[str, list[Dataset]] = {}
        self._panes: dict[str, pg.PlotItem] = {}
        self._curves: list[pg.PlotCurveItem] = []
        self._x_range: tuple[float, float] | None = None  # None: show everything
        self._layout_key: tuple[object, ...] = ()
        self._cursors = [0.0, 0.0]  # in units of the axis, not logarithms
        self._cursors_placed = False
        self._mouse_x: float | None = None
        self._is_live = False
        self._shown: list[Dataset] = []  # what the present picture was made from
        self._tree_key: object = None
        self._cursor_lines: list[list[pg.InfiniteLine]] = [[], []]
        self._expected: tuple[str, ...] = ()  # analyses of the last simulation
        self._read_seconds = _READ_SECONDS if use_opengl else math.inf  # a copy for print is drawn only once
        self._wanted = ""  # the one to show as soon as it has results
        self._pages: dict[str, PlotPage] = {}  # settings that wait for results of their kind
        self._create_widgets()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timer)
        self.set_theme(theme)

    # -- construction --------------------------------------------------------------- #

    def _create_widgets(self) -> None:
        self.expression_field = QLineEdit()
        self.expression_field.setPlaceholderText("Add a trace, e.g. V(out)*I(R1)")
        self.expression_field.setClearButtonEnabled(True)
        self.expression_field.returnPressed.connect(self._add_typed)
        self._names = QStringListModel(self)
        completer = QCompleter(self._names, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.expression_field.setCompleter(completer)
        self.analysis_field = QComboBox()
        self.analysis_field.setToolTip("Which results to show")
        self.analysis_field.setMinimumWidth(130)
        self.reading_label = QLabel()
        self.reading_label.setToolTip("The results are large. Peaks may be missing in the part that has not been read yet.")
        self.reading_label.hide()
        self.analysis_field.currentIndexChanged.connect(self._on_view_changed)
        self.mode_field = QComboBox()
        self.mode_field.addItems([WAVEFORM, SPECTRUM, NYQUIST])
        self.mode_field.currentIndexChanged.connect(self._on_view_changed)
        self.window_field = QComboBox()
        self.window_field.addItems(list(WINDOWS))
        self.window_field.setToolTip("Window function of the spectrum")
        self.window_field.currentIndexChanged.connect(lambda _index: self.schedule())
        self.cursor_box = QCheckBox("Cursors")
        self.cursor_box.toggled.connect(self._toggle_cursors)
        self.zoom_button = QPushButton("Zoom Area")
        self.zoom_button.setCheckable(True)
        self.zoom_button.setToolTip("Drag a box around what to see. Fit shows everything again.")
        self.zoom_button.toggled.connect(self._set_area_zoom)
        self.export_button = QPushButton("Export")
        self.export_button.setToolTip("Save the graph, or the numbers behind it")
        menu = QMenu(self.export_button)
        menu.addAction("Picture (PNG, BMP, SVG, PDF)\u2026", self.picture_requested.emit)
        menu.addAction("Data (CSV)\u2026", self.data_requested.emit)
        self.export_button.setMenu(menu)
        fit = QPushButton("Fit")
        fit.setToolTip("Show all data")
        fit.clicked.connect(self.fit)
        clear = QPushButton("Clear")
        clear.setToolTip("Remove all traces")
        clear.clicked.connect(self.clear_traces)

        bar = QHBoxLayout()
        bar.setContentsMargins(6, 6, 6, 4)
        bar.addWidget(self.expression_field, 1)
        for widget in (self.analysis_field, self.mode_field, self.window_field, self.cursor_box, self.zoom_button, fit, clear, self.export_button, self.reading_label):
            bar.addWidget(widget)

        self.tree = _TraceTree()
        self.tree.setColumnCount(4)
        self.tree.setToolTip("Clear a box to hide a trace; press Delete to remove it")
        self.tree.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.tree.remove_requested.connect(self._remove_selected)
        self.tree.itemChanged.connect(self._on_item_changed)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.plots = pg.GraphicsLayoutWidget()
        self.plots.setFrameShape(pg.GraphicsLayoutWidget.Shape.NoFrame)
        self.plots.setMinimumHeight(120)
        if self._uses_opengl:
            self.plots.useOpenGL(True)
        self.plots.scene().sigMouseMoved.connect(self._on_mouse_moved)
        self._hint = QLabel(_HINT, self.plots)
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        splitter = QSplitter()
        splitter.addWidget(self.plots)
        splitter.addWidget(self.tree)
        splitter.setSizes([600, 440])
        splitter.setStretchFactor(0, 1)
        splitter.setCollapsible(0, False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(bar)
        layout.addWidget(splitter, 1)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self._theme = theme
        self.plots.setBackground(theme.canvas)
        self._hint.setStyleSheet(f"color: {theme.muted}; background: transparent;")
        self._layout_key = ()
        self.refresh()

    # -- data -------------------------------------------------------------------------- #

    def expect(self, analyses: Sequence[str]) -> None:
        """Get ready for the results of a simulation. An analysis that is new since last time is shown."""
        new = [name for name in analyses if name not in self._expected]
        self._wanted = new[0] if new and self._expected else ""
        self._expected = tuple(analyses)

    def set_results(self, results: Iterable[Dataset]) -> None:
        """Show other results. Those shown before are not used any more."""
        groups: dict[str, list[Dataset]] = {}
        for data in results:
            groups.setdefault(group_name(data), []).append(data)
        old = list(self._groups)
        self._groups = groups
        self._shown = []
        if list(groups) != old and groups:
            chosen = self.analysis_field.currentText()
            self.analysis_field.blockSignals(True)
            self.analysis_field.clear()
            self.analysis_field.addItems(list(groups))
            if self._wanted in groups:
                chosen_now, self._wanted = self._wanted, ""
            else:
                chosen_now = chosen
            self.analysis_field.setCurrentIndex(max(0, self.analysis_field.findText(chosen_now)))
            self.analysis_field.blockSignals(False)
            if self.analysis_field.currentText() != chosen:
                self._x_range, self._cursors_placed = None, False
                self._show_page()
                self._show_typical()
        self.schedule()

    def _show_typical(self) -> None:
        """Plot the noise or the gain if nothing else is: the voltages of other analyses are not there."""
        names = [name for data in self.results if data.kind == ".noise" or isinstance(data, TableDataset) for name in data.names()]
        typical = next((name for name in _TYPICAL if name in names), None)
        if typical is None:
            return
        for trace in self.traces:
            try:
                trace.expression.evaluate(self.results[0], 0, 0)
                return
            except (ExpressionError, AnalysisError):
                continue
        self.add_trace(typical)

    # -- plot settings --------------------------------------------------------------------- #

    def use_pages(self, pages: Iterable[PlotPage]) -> None:
        """Show what plot settings say, now or when there are results of their kind."""
        self._pages = {page.kind: page for page in pages}
        if not self._show_page() and self._pages:
            self._set_traces(next(iter(self._pages.values())).traces)
        self.refresh()

    def _show_page(self) -> bool:
        """Apply the settings for the results on display, once."""
        kind = self.results[0].kind if self.results else ""
        page = self._pages.pop(kind, None)
        if page is None and (page := self._pages.pop("fft", None) if kind == ".tran" else None) is not None:
            self.mode_field.setCurrentText(SPECTRUM)
        if page is None:
            return False
        self._set_traces(page.traces)
        ranges = [pane.x for pane in page.panes if pane.x is not None]
        if ranges and (not self.is_logarithmic or ranges[0][0] > 0):
            self._x_range = self._to_axis(ranges[0][0]), self._to_axis(ranges[0][1])
        return True

    def _set_traces(self, texts: Sequence[str]) -> None:
        self.traces = []
        for text in texts:
            if len(self.traces) >= MAX_TRACES:
                self.message.emit(f"No more than {MAX_TRACES} traces can be told apart, so {len(texts) - MAX_TRACES} are left out.")
                break
            try:
                self.traces.append(Trace(parse_expression(text), len(self.traces)))
            except ExpressionError as exc:
                self.message.emit(f"{text}: {exc}.")

    def page(self) -> PlotPage | None:
        """Return the settings of the graph on display; None if there is nothing to save."""
        shown = [trace for trace in self.traces if trace.visible and not trace.error and not trace.digital_node]
        if not shown or not self._panes or not self.results or self.mode == NYQUIST:
            return None
        kind = "fft" if self.mode == SPECTRUM else self.results[0].kind
        if kind not in (".tran", ".ac", ".dc", ".noise", "fft"):
            return None
        owners: dict[str, list[str]] = {}
        for trace in shown:
            pane = next((name for name, _, _ in self._evaluate(trace, self.results[0], None, 100)), None)
            if pane in self._panes:
                owners.setdefault(str(pane), []).append(trace.text)
        panes = []
        for name, texts in owners.items():
            (x_low, x_high), (low, high) = self._panes[name].getViewBox().viewRange()
            is_decibel = name.startswith("dB")
            y = (10 ** (low / 20), 10 ** (high / 20)) if is_decibel else (low, high)
            panes.append(PlotPane(tuple(texts), (self._from_axis(x_low), self._from_axis(x_high)), y, self.is_logarithmic, is_decibel))
        return PlotPage(kind, tuple(panes)) if panes else None

    def set_live(self, live: bool) -> None:
        """Keep redrawing while a simulation runs."""
        self._is_live = live
        self.schedule()

    @property
    def results(self) -> list[Dataset]:
        """The results on display: the runs of one analysis."""
        return self._groups.get(self.analysis_field.currentText(), [])

    @property
    def mode(self) -> str:
        """The kind of plot that is chosen."""
        return self.mode_field.currentText()

    # -- traces ---------------------------------------------------------------------------- #

    def _add_typed(self) -> None:
        if self.add_trace(self.expression_field.text()):
            self.expression_field.clear()
            # The completer writes its choice into the field after this signal.
            QTimer.singleShot(0, self.expression_field.clear)

    def add_trace(self, text: str) -> bool:
        """Add an expression; returns False, with a message, if it is refused."""
        try:
            expression = parse_expression(text)
        except ExpressionError as exc:
            self.message.emit(f"{text.strip() or 'Trace'}: {exc}.")
            return False
        squeezed = re.sub(r"\s", "", text).casefold()
        if any(re.sub(r"\s", "", trace.text).casefold() == squeezed for trace in self.traces):
            self.message.emit(f"{expression.text} is already shown.")
            return True
        used = {trace.slot for trace in self.traces}
        slot = next((slot for slot in range(MAX_TRACES) if slot not in used), None)
        if slot is None:
            self.message.emit(f"No more than {MAX_TRACES} traces can be told apart. Remove one first.")
            return False
        self.traces.append(Trace(expression, slot))
        self.refresh()
        if self.traces[-1].error and self.results:
            self.message.emit(f"{expression.text}: {self.traces[-1].error}.")
        return True

    def remove_trace(self, text: str) -> None:
        """Remove a trace by its expression."""
        self.traces = [trace for trace in self.traces if trace.text != text]
        self.refresh()

    def clear_traces(self) -> None:
        """Remove all traces."""
        self.traces.clear()
        self.refresh()

    def _remove_selected(self) -> None:
        for item in self.tree.selectedItems():
            trace = item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(trace, Trace):
                self.remove_trace(trace.text)

    def _on_item_changed(self, item: QTreeWidgetItem, _column: int) -> None:
        trace = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(trace, Trace):
            visible = item.checkState(0) is Qt.CheckState.Checked
            if visible != trace.visible:
                trace.visible = visible
                self.schedule()

    # -- view -------------------------------------------------------------------------------- #

    def _on_view_changed(self, _index: int) -> None:
        self._x_range, self._cursors_placed = None, False
        self._show_page()
        self.schedule()

    def _set_area_zoom(self, on: bool) -> None:
        for pane in self._panes.values():
            pane.getViewBox().setMouseMode(pg.ViewBox.RectMode if on else pg.ViewBox.PanMode)
        self.plots.setCursor(Qt.CursorShape.CrossCursor if on else Qt.CursorShape.ArrowCursor)

    # -- export -------------------------------------------------------------------------------- #

    def curves(self) -> list[Block]:
        """Return the visible traces with all their points, for a file.

        Raises:
            ExpressionError, AnalysisError: if they cannot be computed.
        """
        shown = [trace.expression for trace in self.traces if trace.visible and not trace.error]
        results = [data.frozen(len(data)) if _is_ring(data) else data for data in self.results]
        window = self.window_field.currentText() if self.mode == SPECTRUM else None
        return curves(results, shown, window, self.mode == NYQUIST) if shown else []

    # -- copies for print ---------------------------------------------------------------------- #

    def copy_for(self, theme: Theme, size: QSize) -> WaveformPanel:
        """Return the same graph in another theme and size. It is not meant to be shown."""
        copy = WaveformPanel(theme, use_opengl=False)
        copy.plots.setParent(copy)  # out of the layout, which would decide its size; without an owner it would crash
        copy.plots.ci.setGeometry(QRectF(QPointF(0, 0), QSizeF(size)))  # a hidden window does not pass its size on
        copy._groups = {self.analysis_field.currentText(): self.results}
        for field, value in ((copy.analysis_field, self.analysis_field), (copy.mode_field, self.mode_field), (copy.window_field, self.window_field)):
            field.blockSignals(True)
            if field is copy.analysis_field:
                field.addItem(value.currentText())
            field.setCurrentText(value.currentText())
            field.blockSignals(False)
        copy.traces = [replace(trace) for trace in self.traces if trace.visible]
        copy._x_range = self._x_range
        copy.refresh()
        for pane in copy._panes.values():
            for side in ("bottom", "left"):
                axis = pane.getAxis(side)
                axis.is_printed = True
                axis.setTickFont(make_font(8.5))
        for (name, pane), other in zip(copy._panes.items(), self._panes.values()):
            box = other.getViewBox()
            if not box.autoRangeEnabled()[1] and self.mode != NYQUIST and name in self._panes:
                pane.getViewBox().setYRange(*box.viewRange()[1], padding=0)
        # The axes find out how much room their numbers need when they are drawn.
        trial = QImage(size, QImage.Format.Format_RGB32)
        painter = QPainter(trial)
        for _ in range(2):
            copy.paint_plots(painter, QRectF(QPointF(0, 0), QSizeF(size)))
        painter.end()
        copy.plots.ci.layout.activate()
        for pane in copy._panes.values():
            pane.layout.activate()
            for side in ("bottom", "left"):
                pane.getAxis(side).resizeEvent()  # places the title anew
        return copy

    def legend(self) -> list[tuple[str, str]]:
        """Return the visible traces that have data, with their colours."""
        return [(trace.text, self.color(trace).name()) for trace in self.traces if trace.visible and not trace.error]

    @property
    def has_curves(self) -> bool:
        """Whether anything is drawn."""
        return bool(self._curves)

    def paint_plots(self, painter: QPainter, target: QRectF) -> None:
        """Draw the graph of a copy without what is around it."""
        area = self.plots.ci.geometry()
        self.plots.ci.layout.activate()
        # Lines are measured in pixels of the device, and those of a printer are small.
        scale = painter.combinedTransform().m11() * target.width() / area.width()
        for item in self._curves:
            pen = QPen(item.opts["pen"])
            pen.setWidthF(_PRINT_WIDTH * scale)
            item.setPen(pen)
        for pane in self._panes.values():
            for side in ("bottom", "left"):
                pane.getAxis(side).setPen(pg.mkPen(self._theme.muted, width=scale))
        self.plots.scene().render(painter, target, area, Qt.AspectRatioMode.IgnoreAspectRatio)

    def show_group(self, name: str) -> None:
        """Choose which results to show, by the name in the list."""
        self.analysis_field.setCurrentIndex(max(0, self.analysis_field.findText(name)))

    def fit(self) -> None:
        """Show all data."""
        self._x_range = None
        for pane in self._panes.values():
            pane.getViewBox().enableAutoRange(y=True)
        self.refresh()

    def show_range(self, low: float, high: float) -> None:
        """Show part of the horizontal axis, in its own unit."""
        self._x_range = (self._to_axis(low), self._to_axis(high))
        self.refresh()

    def schedule(self) -> None:
        """Redraw soon. Many calls in a row give a single redraw."""
        if not self._timer.isActive():
            self._timer.start(_REFRESH_MS)

    def _on_timer(self) -> None:
        # Following a simulation takes time, which is wasted while nobody looks.
        if self.isVisible() or not self._is_live:
            self.refresh()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.schedule()

    @property
    def is_logarithmic(self) -> bool:
        """Whether the horizontal axis is logarithmic."""
        if self.mode == SPECTRUM:
            return True
        results = self.results
        if self.mode == NYQUIST or not results:
            return False
        if isinstance(results[0], TableDataset):
            return results[0].x_name.casefold() == "frequency"
        if results[0].kind not in (".ac", ".noise"):
            return False
        words = results[0].analysis.lower().split()
        return "lin" not in words

    def _to_axis(self, x: float) -> float:
        return float(np.log10(x)) if self.is_logarithmic and x > 0 else x

    def _from_axis(self, x: float) -> float:
        return float(10.0**x) if self.is_logarithmic else x

    # -- drawing --------------------------------------------------------------------------------- #

    def refresh(self) -> None:
        """Redraw now."""
        begin = time.perf_counter()
        self._timer.stop()
        self.window_field.setVisible(self.mode == SPECTRUM)
        live = [data.frozen(_LIVE_ROWS) if _is_ring(data) else data for data in self.results]
        self._shown = live
        if live and live[0].kind == ".pz":
            self._draw_roots(live)
            return
        for data in live:
            data.unread = 0.0
        lines = self._make_lines(live)
        unread = max((data.unread for data in live), default=0.0)
        self.reading_label.setVisible(unread > 0)
        self.reading_label.setText(f"Reading\u2026 {100 * (1 - unread):.0f} %")
        is_point = bool(live) and not self._is_live and self.mode == WAVEFORM and all(len(data) == 1 for data in live)
        is_silent = bool(lines) and all(line.pane in ("dB", _PHASE) for line in lines) and not any(
            np.isfinite(line.y).any() for line in lines if line.pane == "dB"
        )  # fmt: skip
        if is_point or is_silent:
            lines = []
        digital = [trace for trace in self.traces if trace.visible and trace.digital_node and not trace.error]
        panes = list(dict.fromkeys(line.pane for line in lines))
        x_name, x_unit = self._x_label(live)
        key = (*panes, x_name, self.is_logarithmic, self.mode, *(trace.text for trace in digital), self.cursor_box.isChecked())
        if key != self._layout_key or _ROOTS in self._panes:
            self._build_panes(panes, x_name, x_unit, digital)
            self._layout_key = key
        self._draw(lines)
        errors = [f"{trace.text}: {trace.error}." for trace in self.traces if trace.visible and trace.error]
        if is_silent:
            self._hint.setText(_SILENT)
        elif is_point:
            self._hint.setText("\n".join(describe(live[0])[:14]) or _POINT)
        else:
            self._hint.setText("\n".join(errors[:4]) if errors and live else _HINT)
        self._hint.setVisible(not panes)
        self._hint.setGeometry(self.plots.rect())
        self._update_names(live)
        self._rebuild_tree(live)
        if self._is_live:
            # Leave time for everything else when there is a lot of data.
            self._timer.start(max(_REFRESH_MS, round(3000 * (time.perf_counter() - begin))))
        elif unread:
            self._timer.start(_READ_PAUSE_MS)

    def _draw_roots(self, results: Sequence[Dataset]) -> None:
        """Draw poles as crosses and zeros as circles in the complex plane, in hertz."""
        self.plots.clear()
        self._panes.clear()
        self._curves.clear()
        self._cursor_lines, self._layout_key = [[], []], ()
        pane = self.plots.addPlot(axisItems={side: _Axis(side) for side in ("bottom", "left")}, viewBox=_ZoomBox())
        pane.setMenuEnabled(False)
        pane.hideButtons()
        pane.showGrid(x=True, y=True, alpha=0.18)
        for side, title in (("bottom", "Real part / 2\u03c0"), ("left", "Imaginary part / 2\u03c0")):
            axis = pane.getAxis(side)
            axis.setPen(self._theme.border)
            axis.setTextPen(self._theme.muted)
            axis.setLabel(title, units="Hz")
        for angle in (0, 90):
            pane.addItem(pg.InfiniteLine(angle=angle, pen=pg.mkPen(self._theme.muted, width=1)))
        found = [Roots.of(data) for data in results if len(data)]
        legend = pane.addLegend(offset=(-10, 10), labelTextColor=self._theme.text)
        for title, symbol, slot, parts in (
            ("Poles", "x", 0, [roots.poles for roots in found]), ("Zeros", "o", 1, [roots.zeros for roots in found]),
        ):  # fmt: skip
            values = np.concatenate(parts) / (2 * np.pi) if parts else np.empty(0, complex)
            if len(values):
                color = QColor(self._theme.series[slot])
                pen = pg.mkPen(color, width=2)
                item = pg.ScatterPlotItem(values.real, values.imag, symbol=symbol, size=13, pen=pen, brush=color if symbol == "x" else None)
                item.pane_name = _ROOTS
                pane.addItem(item)
                legend.addItem(item, title)
                self._curves.append(item)
        self._panes[_ROOTS] = pane
        self._set_area_zoom(self.zoom_button.isChecked())
        self._hint.setText("There are no poles or zeros.")
        self._hint.setGeometry(self.plots.rect())
        self._hint.setVisible(not self._curves)
        self._update_names([])
        self._rebuild_tree([])

    def _x_label(self, results: Sequence[Dataset]) -> tuple[str, str]:
        if self.mode == SPECTRUM:
            return "Frequency", "Hz"
        if self.mode == NYQUIST:
            return "Real part", ""
        if not results:
            return "", ""
        name = {"time": "Time", "frequency": "Frequency", "v-sweep": "Voltage", "i-sweep": "Current",
                "temp-sweep": "Temperature", "r-sweep": "Resistance"}  # fmt: skip
        return name.get(results[0].x_name, results[0].x_name), results[0].x_unit

    def _make_lines(self, results: Sequence[Dataset]) -> list[_Line]:
        lines: list[_Line] = []
        window: tuple[float, float] | None = None
        if self._x_range is not None and self.mode == WAVEFORM:
            window = self._from_axis(self._x_range[0]), self._from_axis(self._x_range[1])
        row = 0
        buckets = max(100, 2000 // max(1, len(results) // 4))
        for trace in self.traces:
            trace.error = ""
            family: dict[str, list[tuple[Array, Array]]] = {}
            for data in results:
                try:
                    if trace.digital_node and self.mode == WAVEFORM:
                        parts = [(_DIGITAL, *_digital_steps(trace, data, row))]
                    else:
                        parts = self._evaluate(trace, data, window, buckets)
                except (ExpressionError, AnalysisError) as exc:
                    trace.error = str(exc)
                    continue
                for pane, x, y in parts:
                    family.setdefault(pane, []).append((x, y))
            if not family or not trace.visible:
                continue
            row += _DIGITAL in family
            for pane, runs in family.items():
                lines += self._family(trace, pane, runs)
        return lines

    def _family(self, trace: Trace, pane: str, runs: list[tuple[Array, Array]]) -> list[_Line]:
        """Style the runs of one trace."""
        if len(runs) <= _MAX_SHADES:
            colors = self.shades(trace, len(runs))
            return [_Line(pane, x, y, color) for (x, y), color in zip(runs, colors)]
        # One curve with gaps draws much faster than hundreds of curves.
        gap = np.array([np.nan])
        x = np.concatenate([part for run_x, _ in runs for part in (run_x, gap)])
        y = np.concatenate([part for _, run_y in runs for part in (run_y, gap)])
        faint = self.color(trace)
        faint.setAlpha(110)
        return [_Line(pane, x, y, faint, 1.0), _Line(pane, *runs[0], self.color(trace))]

    def color(self, trace: Trace) -> QColor:
        """Return the colour of a trace in the present theme."""
        return QColor(self._theme.series[trace.slot])

    def shades(self, trace: Trace, count: int) -> list[QColor]:
        """Return colours of one hue, from light to dark, for the runs of a series."""
        base = self.color(trace)
        if count < 2:
            return [base] * count
        shades = []
        for index in range(count):
            position = index / (count - 1) - 0.5  # the trace's own colour is in the middle
            lightness = min(max(base.lightnessF() - 0.4 * position, 0.3), 0.82)
            shades.append(QColor.fromHslF(base.hslHueF(), base.hslSaturationF(), lightness))
        return shades

    def _evaluate(
        self, trace: Trace, data: Dataset, window: tuple[float, float] | None, buckets: int
    ) -> list[tuple[str, Array, Array]]:
        """Return the panes and points of one trace of one run."""
        expression = trace.expression
        if len(data) <= data.first:
            expression.evaluate(data, 0, 0)  # finds unknown names even so
            return []
        unit = expression.unit(data)
        if self.mode == SPECTRUM:
            if data.x_name != "time":
                raise AnalysisError("a spectrum needs a transient analysis")
            rows = data.first, len(data)
            f, amplitude = spectrum(data.x(*rows), np.real(expression.evaluate(data, *rows)), self.window_field.currentText())
            floor = max(float(amplitude.max()) * _NOISE_FLOOR, 1e-15)
            level = 20 * np.log10(np.maximum(amplitude[1:], floor))
            return [(f"dB{unit}", *_thin(np.log10(f[1:]), level, buckets))]
        if data.is_complex:
            window = None  # few points, and the phase must be unwrapped from the start
        low, high = window or (None, None)
        x, y = curve(data, expression, low, high, buckets, self._read_seconds)
        if self.mode == NYQUIST:
            if not np.iscomplexobj(y):
                raise AnalysisError("a Nyquist plot needs an AC analysis")
            return [("Imaginary part", np.real(y), np.imag(y))]
        if self.is_logarithmic:
            keep = x > 0
            x, y = np.log10(x[keep]), y[keep]
        elif not is_monotonic(data):
            x, y = _split_sweeps(x, y)
        if np.iscomplexobj(y):
            with np.errstate(divide="ignore"):
                level = 20 * np.log10(np.abs(y))
            return [("dB", x, np.where(np.isfinite(level), level, np.nan)), (_PHASE, x, np.degrees(np.unwrap(np.angle(y))))]
        return [(unit, x, np.asarray(y, dtype=float))]

    def _build_panes(self, names: list[str], x_name: str, x_unit: str, digital: list[Trace]) -> None:
        self.plots.clear()
        self._panes.clear()
        self._curves.clear()
        for index, name in enumerate(names):
            axes = {side: _Axis(side) for side in ("bottom", "left")}
            pane = self.plots.addPlot(row=index, col=0, axisItems=axes, viewBox=_ZoomBox())
            pane.setMenuEnabled(False)
            pane.hideButtons()
            pane.showGrid(x=True, y=True, alpha=0.18)
            box = pane.getViewBox()
            box.disableAutoRange(pg.ViewBox.XAxis)
            box.enableAutoRange(y=True)
            box.setAutoVisible(y=True)
            box.sigRangeChangedManually.connect(lambda _axes, box=box: self._on_range_changed(box))
            for axis in axes.values():
                axis.setPen(self._theme.border)
                axis.setTextPen(self._theme.muted)
            axes["left"].setWidth(72)
            axes["left"].setLabel(_pane_title(name, self.mode), units=None if name in _NO_PREFIX or name.startswith("dB") else name)
            axes["left"].enableAutoSIPrefix(name not in _NO_PREFIX and not name.startswith("dB") and self.mode != NYQUIST)
            is_last = index == len(names) - 1
            axes["bottom"].setStyle(showValues=is_last)
            if is_last:
                axes["bottom"].setLabel(x_name, units=x_unit or None)
                axes["bottom"].enableAutoSIPrefix(x_unit not in _NO_PREFIX and not self.is_logarithmic)
            if self.is_logarithmic:
                axes["bottom"].setLogMode(True, False)
            if name == _DIGITAL:
                ticks = [(row + 0.35, trace.text[4:-1]) for row, trace in enumerate(digital)]
                axes["left"].setTicks([ticks])
                box.setMouseEnabled(y=False)
                self.plots.ci.layout.setRowMaximumHeight(index, 46 + 26 * len(digital))
            else:
                self.plots.ci.layout.setRowMaximumHeight(index, 10_000)
            if self.mode == NYQUIST:
                box.setAspectLocked(True)
                mark = pg.ScatterPlotItem([-1], [0], symbol="+", size=14, pen=self._theme.text, brush=self._theme.text)
                pane.addItem(mark)
            if self._panes:
                pane.setXLink(next(iter(self._panes.values())))
            self._panes[name] = pane
        self._set_area_zoom(self.zoom_button.isChecked())
        self._cursor_lines = [[], []]
        if self.cursor_box.isChecked() and self.mode != NYQUIST:
            self._add_cursors()

    def _draw(self, lines: list[_Line]) -> None:
        # Reuse the items: during a run, only the data changes.
        if [curve_item.pane_name for curve_item in self._curves] != [line.pane for line in lines]:
            for item in self._curves:
                if item.pane_name in self._panes:
                    self._panes[item.pane_name].removeItem(item)
            self._curves = []
            for line in lines:
                item = pg.PlotCurveItem(antialias=True, connect="finite")
                item.pane_name = line.pane
                self._panes[line.pane].addItem(item)
                self._curves.append(item)
        for item, line in zip(self._curves, lines):
            # Without OpenGL, wide smooth lines take seconds when they are dense.
            is_plain = not opengl_available() and len(line.x) > _MAX_SMOOTH
            pen = pg.mkPen(line.color, width=1 if is_plain else line.width)
            item.setData(line.x, line.y, pen=pen, antialias=not is_plain)
        extents = [(np.nanmin(line.x), np.nanmax(line.x)) for line in lines if len(line.x) and np.isfinite(line.x).any()]
        if not extents or not self._panes:
            return
        first = next(iter(self._panes.values()))
        if self._x_range is not None:
            first.setXRange(*self._x_range, padding=0)
        else:
            low, high = min(low for low, _ in extents), max(high for _, high in extents)
            if self.mode == NYQUIST:
                first.getViewBox().enableAutoRange()
            else:
                first.setXRange(low, high if high > low else low + 1, padding=0.01)
        self._place_cursors()

    def _on_range_changed(self, box: pg.ViewBox) -> None:
        low, high = box.viewRange()[0]
        self._x_range = (float(low), float(high))
        self.schedule()

    # -- cursors ------------------------------------------------------------------------------------- #

    def _toggle_cursors(self, _on: bool) -> None:
        self._cursors_placed = False
        self.refresh()

    def _add_cursors(self) -> None:
        for number in (0, 1):
            for pane in self._panes.values():
                pen = pg.mkPen(self._theme.text, width=1, style=Qt.PenStyle.DashLine if number else Qt.PenStyle.SolidLine)
                is_first = not self._cursor_lines[number]
                options = {"position": 0.94, "color": self._theme.text, "fill": self._theme.raised, "movable": True}
                line = pg.InfiniteLine(
                    angle=90, movable=True, pen=pen, hoverPen=pg.mkPen(self._theme.accent, width=2),
                    label=str(number + 1) if is_first else None, labelOpts=options,
                )  # fmt: skip
                line.setZValue(20)
                line.sigPositionChanged.connect(lambda line, number=number: self._on_cursor_dragged(number, line))
                pane.addItem(line, ignoreBounds=True)
                self._cursor_lines[number].append(line)

    @property
    def cursors(self) -> tuple[float, float]:
        """The positions of the two cursors, in the unit of the axis."""
        return self._cursors[0], self._cursors[1]

    def set_cursor(self, number: int, x: float) -> None:
        """Move cursor 0 or 1."""
        self._cursors[number] = x
        self._cursors_placed = True
        self._place_cursors()
        self._update_values()

    def _place_cursors(self) -> None:
        if not self._panes or not any(self._cursor_lines):
            return
        if not self._cursors_placed:
            low, high = next(iter(self._panes.values())).getViewBox().viewRange()[0]
            self._cursors = [self._from_axis(low + part * (high - low)) for part in (0.25, 0.75)]
            self._cursors_placed = True
        for number, lines in enumerate(self._cursor_lines):
            for line in lines:
                line.blockSignals(True)
                line.setPos(self._to_axis(self._cursors[number]))
                line.blockSignals(False)

    def _on_cursor_dragged(self, number: int, line: pg.InfiniteLine) -> None:
        self.set_cursor(number, self._from_axis(float(line.value())))

    def _on_mouse_moved(self, position: QPointF) -> None:
        self._mouse_x = None
        for pane in self._panes.values():
            if pane.sceneBoundingRect().contains(position) and self.mode != NYQUIST:
                self._mouse_x = self._from_axis(float(pane.getViewBox().mapSceneToView(position).x()))
        if not self.cursor_box.isChecked():
            self._update_values()

    # -- legend ------------------------------------------------------------------------------------------ #

    def _update_names(self, results: Sequence[Dataset]) -> None:
        names = results[0].names() if results else []
        suggestions = [*names, *(f"{name}(" for name in FUNCTIONS)]
        if suggestions != self._names.stringList():
            self._names.setStringList(suggestions)

    def _rebuild_tree(self, results: Sequence[Dataset]) -> None:
        with_children = 1 < len(results) <= _MAX_SHADES
        key = [(trace, trace.visible, trace.error, trace.slot) for trace in self.traces], [
            data.label for data in results
        ] if with_children else len(results) > 1, self._theme.name
        if key != self._tree_key:
            self._tree_key = key
            self.tree.blockSignals(True)
            self.tree.clear()
            for trace in self.traces:
                item = QTreeWidgetItem(self.tree, [trace.text])
                item.setData(0, Qt.ItemDataRole.UserRole, trace)
                item.setIcon(0, _swatch(self.color(trace)))
                item.setCheckState(0, Qt.CheckState.Checked if trace.visible else Qt.CheckState.Unchecked)
                if trace.error:
                    item.setForeground(0, QColor(self._theme.muted))
                    item.setToolTip(0, trace.error)
                if with_children and not trace.error:
                    for data, color in zip(results, self.shades(trace, len(results))):
                        child = QTreeWidgetItem(item, [data.label])
                        child.setIcon(0, _swatch(color))
                item.setExpanded(True)
            self.tree.blockSignals(False)
        self._update_values()

    def _update_values(self) -> None:
        """Fill in the values at the cursors, or at the mouse."""
        results = self._shown
        with_cursors = self.cursor_box.isChecked() and self.mode != NYQUIST and bool(self._panes)
        unit = self._x_label(results)[1]
        positions = self._cursors if with_cursors else [] if self._mouse_x is None else [self._mouse_x]
        headers = ["Trace", *(format_quantity(x, unit) for x in positions)]
        if with_cursors:
            difference = positions[1] - positions[0]
            text = f"\u0394 {format_quantity(difference, unit)}"
            if unit == "s" and difference:
                text += f"  ({format_quantity(1 / abs(difference), 'Hz')})"
            headers.append(text)
        self.tree.setHeaderLabels([*headers, *[""] * (4 - len(headers))])
        self.tree.blockSignals(True)
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            assert item is not None
            trace = item.data(0, Qt.ItemDataRole.UserRole)
            children = [child for row in range(item.childCount()) if (child := item.child(row)) is not None]
            rows = children or [item]
            for row, data in zip(rows, results):
                texts = [] if trace.error or not trace.visible else self._values(trace, data, positions, with_cursors)
                for column in range(1, 4):
                    row.setText(column, texts[column - 1] if column <= len(texts) else "")
        self.tree.blockSignals(False)

    def _values(self, trace: Trace, data: Dataset, positions: Sequence[float], with_difference: bool) -> list[str]:
        found = [self.value_at(trace, data, x) for x in positions]
        texts = ["\u2013" if not pair else "  ".join(_with_unit(y, unit) for unit, y in pair) for pair in found]
        if with_difference and len(found) == 2 and found[0] and found[1]:
            texts.append("  ".join(_with_unit(b[1] - a[1], a[0]) for a, b in zip(found[0], found[1])))
        return texts

    def value_at(self, trace: Trace, data: Dataset, x: float) -> list[tuple[str, float]]:
        """Return units and values of a trace at a position, from the full data."""
        if self.mode == SPECTRUM:
            return self._spectrum_at(trace, data, x)
        try:
            if len(data) <= data.first or not is_monotonic(data):
                return []
            low, high = float(data.x(data.first, data.first + 1)[0]), float(data.x(len(data) - 1, len(data))[0])
            if not low <= x <= high:
                return []
            if trace.digital_node:
                row = int(np.searchsorted(data.x(0, len(data)), x, "right")) - 1
                return [("", float(data.read(trace.text, row, row + 1)[0]))]
            xs, ys = curve(data, trace.expression, x, x, 1 << 30)
        except ExpressionError:
            return []
        if np.iscomplexobj(ys):
            value = complex(np.interp(x, xs, ys.real), np.interp(x, xs, ys.imag))
            level = 20 * np.log10(abs(value)) if value else -np.inf
            return [("dB", float(level)), (_PHASE, float(np.degrees(np.angle(value))))]
        return [(trace.expression.unit(data), float(np.interp(x, xs, ys)))]

    def _spectrum_at(self, trace: Trace, data: Dataset, x: float) -> list[tuple[str, float]]:
        """Read the drawn curve; recomputing a spectrum per mouse move is too slow."""
        visible = [other for other in self.traces if other.visible and not other.error]
        if data is not self._shown[0] or trace not in visible or len(self._shown) > 1:
            return []
        index = visible.index(trace)
        if index >= len(self._curves) or x <= 0:
            return []
        xs, ys = self._curves[index].getData()
        if xs is None or not len(xs):
            return []
        return [(self._curves[index].pane_name, float(np.interp(np.log10(x), xs, ys)))]

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(0, lambda: self._hint.setGeometry(self.plots.rect()))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def group_name(data: Dataset) -> str:
    """Return what a result is listed under."""
    title = data.analysis
    # A noise analysis delivers the spectrum, and then one point with totals.
    if data.kind == ".noise" and data.x_name == "point":
        title += " (total)"
    return f"{data.source}: {title}" if data.source else title


def _is_ring(data: Dataset) -> bool:
    return isinstance(getattr(getattr(data, "plot", None), "buffer", None), RingBuffer)


def _pane_title(name: str, mode: str) -> str:
    titles = {"V": "Voltage", "A": "Current", "W": "Power", "\u03a9": "Impedance", "dB": "Magnitude (dB)",
              _PHASE: "Phase (\u00b0)", "": "Value", _DIGITAL: "", "\u00b0C": "Temperature (\u00b0C)"}  # fmt: skip
    if mode == NYQUIST:
        return name
    return titles.get(name, f"Amplitude ({name})" if name.startswith("dB") else name if name in _NO_PREFIX else "")


def _with_unit(value: float, unit: str) -> str:
    return f"{value:.2f} {unit}" if unit.startswith("dB") or unit == _PHASE else format_quantity(value, unit).rstrip()


def _swatch(color: QColor) -> QIcon:
    pixmap = QPixmap(14, 14)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawRoundedRect(1, 5, 12, 4, 2, 2)
    painter.end()
    return QIcon(pixmap)


def _digital_steps(trace: Trace, data: Dataset, row: int) -> tuple[Array, Array]:
    """Return a logic trace as steps, lifted to its row."""
    events = data.plot.digital.get(trace.digital_node)
    if events is None:
        raise ExpressionError("there is no such digital node, or the simulation has not finished")
    levels = digital_levels(events) * 0.7 + row
    end = float(data.x(len(data) - 1, len(data))[0]) if len(data) else 0.0
    x = np.repeat(np.append(events.times, max(end, events.times[-1] if len(events.times) else 0.0)), 2)[1:-1]
    return x, np.repeat(levels, 2)[: len(x)]


def _split_sweeps(x: Array, y: Array) -> tuple[Array, Array]:
    """Put gaps where an inner sweep starts over."""
    direction = np.sign(x[1] - x[0]) if len(x) > 1 else 1
    breaks = np.flatnonzero(np.diff(x) * direction < 0) + 1
    return np.insert(np.asarray(x, dtype=float), breaks, np.nan), np.insert(np.asarray(y, dtype=float), breaks, np.nan)


def _thin(x: Array, y: Array, buckets: int) -> tuple[Array, Array]:
    """Keep the highest point of each of many equal parts of the axis."""
    if len(x) <= buckets:
        return x, y
    edges = np.linspace(x[0], x[-1], buckets + 1)
    starts = np.unique(np.searchsorted(x, edges[:-1]))
    peaks = np.maximum.reduceat(y, starts)
    owner = np.searchsorted(starts, np.arange(len(x)), side="right") - 1
    positions = np.flatnonzero(y == peaks[owner])
    _, first = np.unique(owner[positions], return_index=True)
    return x[positions[first]], y[positions[first]]
