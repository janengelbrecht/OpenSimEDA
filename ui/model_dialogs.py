"""Dialogs that bring models into the library: from files, and from data-sheet figures."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QThread, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.library import Definition, LibraryError, Part, accepts_model, match_pins, part_from, suggest_symbol
from core.model_index import ModelIndex
from core.model_maker import MAKERS, MakerError
from core.models import Orientation, SymbolDef
from core.symbols import BUILTIN_SYMBOLS
from ui.items import LINE_WIDTH, make_font, symbol_shape
from ui.theme import Theme

_BOX = "Box with named pins"
_OWN_CATEGORY = "My parts"


class PinPreview(QWidget):
    """Draws a symbol with the node that each pin stands for.

    Signals:
        pin_clicked: The number of a pin.
    """

    pin_clicked = Signal(int)

    def __init__(self, theme: Theme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.symbol: SymbolDef | None = None
        self.names: dict[int, str] = {}
        self.chosen = 0
        self.setMinimumSize(240, 200)

    def show_symbol(self, symbol: SymbolDef | None, names: dict[int, str], chosen: int = 0) -> None:
        """Draw a symbol; ``names`` has the text for each pin number."""
        self.symbol, self.names, self.chosen = symbol, names, chosen
        self.update()

    def _placing(self) -> tuple[float, QPointF]:
        """Return the scale, and where the origin of the symbol is."""
        assert self.symbol is not None
        bounds = symbol_shape(self.symbol, Orientation()).bounds.adjusted(-45, -15, 45, 15)
        scale = min(self.width() / bounds.width(), self.height() / bounds.height(), 3.0)
        middle = QPointF(self.width() / 2, self.height() / 2)
        return scale, middle - bounds.center() * scale

    def pin_place(self, number: int) -> QPointF:
        """Return where a pin is drawn."""
        assert self.symbol is not None
        scale, origin = self._placing()
        position = next(pin.position for pin in self.symbol.pins if pin.number == number)
        return origin + QPointF(position.x, position.y) * scale

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), self._theme.color("canvas"))
        if self.symbol is None:
            return
        scale, origin = self._placing()
        painter.save()
        painter.translate(origin)
        painter.scale(scale, scale)
        symbol_shape(self.symbol, Orientation()).paint(
            painter, QPen(self._theme.color("symbol"), LINE_WIDTH), self._theme, with_text=True
        )
        painter.restore()
        painter.setFont(make_font(9, bold=True))
        for pin in self.symbol.pins:
            place = self.pin_place(pin.number)
            painter.setPen(QPen(self._theme.color("selection" if pin.number == self.chosen else "accent"), 2))
            painter.drawEllipse(place, 5, 5)
            side = -1 if pin.position.x < 0 else 1
            box = QRectF(place.x() + (8 if side > 0 else -108), place.y() - 9, 100, 18)
            if pin.position.x == 0:  # above or below, beside the lead
                box.moveLeft(place.x() + 8)
                side = 1
            align = Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if side > 0 else Qt.AlignmentFlag.AlignRight)
            painter.drawText(box, align, self.names.get(pin.number, ""))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.symbol is None:
            return
        near = min(self.symbol.pins, key=lambda pin: (self.pin_place(pin.number) - event.position()).manhattanLength())
        if (self.pin_place(near.number) - event.position()).manhattanLength() < 30:
            self.pin_clicked.emit(near.number)


class ImportModelDialog(QDialog):
    """Lets the user choose a model of a file, its symbol, and which pin is which.

    Args:
        found: The definitions in the file.
        text: The whole text of the file.
        source: The name of the file.
        chosen: The name of the definition to show first.
    """

    def __init__(
        self, found: list[Definition], text: str, source: str, theme: Theme, chosen: str = "", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Import Model from {source}")
        self.resize(820, 560)
        self._found, self._text, self._source = found, text, source
        self._order: list[int] = []
        self._base: SymbolDef | None = None
        self.filter_field = QLineEdit()
        self.filter_field.setPlaceholderText("Search models")
        self.list = QListWidget()
        self.list.addItems([f"{item.name}  ({'subcircuit' if item.is_subcircuit else item.kind})" for item in found])
        self.name_field, self.symbol_field = QLineEdit(), QComboBox()
        self.category_field = QLineEdit(_OWN_CATEGORY)
        self.pin_table = QTableWidget(0, 2)
        self.pin_table.setHorizontalHeaderLabels(["Node of the model", "Pin of the symbol"])
        self.pin_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.pin_table.verticalHeader().hide()
        self.preview = PinPreview(theme)
        self.text_view = QPlainTextEdit()
        self.text_view.setReadOnly(True)
        self.text_view.setFont(make_font(8, mono=True))
        self.text_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.keep_field = QCheckBox("Add to my library")
        self.keep_field.setChecked(True)
        self.problem = QLabel()
        self.problem.setWordWrap(True)

        left, right, columns = QVBoxLayout(), QVBoxLayout(), QHBoxLayout()
        left.addWidget(self.filter_field)
        left.addWidget(self.list)
        form = QFormLayout()
        form.addRow("Name", self.name_field)
        form.addRow("Symbol", self.symbol_field)
        form.addRow("Category", self.category_field)
        right.addLayout(form)
        drawing = QHBoxLayout()
        drawing.addWidget(self.pin_table, 1)
        drawing.addWidget(self.preview, 1)
        right.addLayout(drawing, 2)
        right.addWidget(self.text_view, 1)
        columns.addLayout(left, 1)
        columns.addLayout(right, 3)
        layout = QVBoxLayout(self)
        layout.addLayout(columns)
        layout.addWidget(self.problem)
        layout.addWidget(self.keep_field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept.setText("Place")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.filter_field.textChanged.connect(self._filter)
        self.list.currentRowChanged.connect(self._show_definition)
        self.symbol_field.currentIndexChanged.connect(lambda _index: self._show_symbol())
        self.name_field.textChanged.connect(lambda _text: self._check())
        self.pin_table.currentCellChanged.connect(lambda *_cells: self._draw())
        self.preview.pin_clicked.connect(self._assign_clicked)
        names = [item.name.casefold() for item in found]
        self.list.setCurrentRow(names.index(chosen.casefold()) if chosen.casefold() in names else 0)

    @property
    def definition(self) -> Definition:
        """The chosen model."""
        return self._found[max(0, self.list.currentRow())]

    @property
    def part(self) -> Part:
        """What the user has put together."""
        item = self.definition
        guess = part_from(item, self._text, self.category_field.text().strip() or _OWN_CATEGORY)
        symbol = self.symbol_field.currentData() or ""
        order = tuple(self._order) if item.is_subcircuit and symbol else ()
        return Part(
            self.name_field.text().strip(), guess.category, guess.text, symbol, item.name, order=order,
            note=f"From {self._source}",
        )  # fmt: skip

    @property
    def keeps(self) -> bool:
        """Whether the part should go into the user's library."""
        return self.keep_field.isChecked()

    @property
    def order(self) -> tuple[int, ...]:
        """The number of the symbol's pin for each node."""
        return tuple(self._order)

    def _filter(self, text: str) -> None:
        for row in range(self.list.count()):
            item = self.list.item(row)
            item.setHidden(text.strip().casefold() not in item.text().casefold())

    def _show_definition(self, _row: int) -> None:
        item = self.definition
        self.text_view.setPlainText(item.text)
        self.name_field.setText(item.name)
        self.symbol_field.blockSignals(True)
        self.symbol_field.clear()
        for name, symbol in BUILTIN_SYMBOLS.items():
            if not accepts_model(symbol) or symbol.category == "Custom models":
                continue
            fits = len(symbol.pins) == len(item.ports) if item.is_subcircuit else symbol.prefix == _letter(item)
            if fits:
                self.symbol_field.addItem(symbol.description or name, name)
        if item.is_subcircuit:
            self.symbol_field.addItem(_BOX, "")
        self.symbol_field.setCurrentIndex(max(0, self.symbol_field.findData(suggest_symbol(item))))
        self.symbol_field.blockSignals(False)
        self._show_symbol()

    def _show_symbol(self) -> None:
        item = self.definition
        self._base = BUILTIN_SYMBOLS.get(self.symbol_field.currentData() or "")
        has_choice = item.is_subcircuit and self._base is not None
        self._order = list(match_pins(self._base, item.ports) or ()) if has_choice and self._base is not None else []
        self.pin_table.setRowCount(len(self._order))
        for row in range(len(self._order)):
            assert self._base is not None
            node = QTableWidgetItem(item.ports[row])
            node.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.pin_table.setItem(row, 0, node)
            field = QComboBox()
            for pin in self._base.ordered_pins:
                field.addItem(pin.name, pin.number)
            field.activated.connect(lambda _index, row=row, field=field: self.assign(row, int(field.currentData())))
            self.pin_table.setCellWidget(row, 1, field)
        self._update_pins()
        self._check()

    def assign(self, row: int, pin: int) -> None:
        """Connect a node to a pin. The node that had the pin gets the other one."""
        other = self._order.index(pin)
        self._order[row], self._order[other] = self._order[other], self._order[row]
        self._update_pins()
        self._check()

    def _assign_clicked(self, pin: int) -> None:
        if self._order:
            self.assign(max(0, self.pin_table.currentRow()), pin)

    def _update_pins(self) -> None:
        for row, pin in enumerate(self._order):
            field = self.pin_table.cellWidget(row, 1)
            assert isinstance(field, QComboBox)
            field.setCurrentIndex(field.findData(pin))
        self._draw()

    def _draw(self) -> None:
        row = self.pin_table.currentRow()
        if self._order:
            names = {pin: self.definition.ports[index] for index, pin in enumerate(self._order)}
            self.preview.show_symbol(self._base, names, self._order[row] if 0 <= row < len(self._order) else 0)
            return
        try:
            self.preview.show_symbol(self.part.symbol_def(), {})
        except (LibraryError, ValueError):
            self.preview.show_symbol(None, {})

    def _check(self) -> None:
        try:
            part = self.part
            part.symbol_def()
            problem = "" if part.name else "The part needs a name."
        except (LibraryError, ValueError) as exc:
            problem = str(exc)
        self.problem.setText(problem)
        self._accept.setEnabled(not problem)


def _letter(item: Definition) -> str:
    base = BUILTIN_SYMBOLS.get(item.family)
    return base.prefix if base is not None else "\0"


class MakeModelDialog(QDialog):
    """Makes a model from the figures in a data sheet."""

    def __init__(self, theme: Theme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Make Model from Data Sheet")
        self.resize(560, 620)
        self.type_field, self.name_field = QComboBox(), QLineEdit("MYPART")
        self.type_field.addItems([maker.title for maker in MAKERS])
        self.figures: dict[str, QLineEdit] = {}
        self._rows = QFormLayout()
        self.text_view = QPlainTextEdit()
        self.text_view.setReadOnly(True)
        self.text_view.setFont(make_font(9, mono=True))
        self.problem = QLabel()
        self.problem.setWordWrap(True)
        self.keep_field = QCheckBox("Add to my library")
        self.keep_field.setChecked(True)
        note = QLabel("The model passes through these figures and is typical elsewhere.")
        note.setWordWrap(True)
        head = QFormLayout()
        head.addRow("Type", self.type_field)
        head.addRow("Name", self.name_field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept.setText("Place")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(head)
        layout.addWidget(note)
        layout.addLayout(self._rows)
        layout.addWidget(self.text_view)
        for widget in (self.problem, self.keep_field, buttons):
            layout.addWidget(widget)
        self.type_field.currentIndexChanged.connect(lambda _index: self._show_figures())
        self.name_field.textChanged.connect(lambda _text: self._update())
        self._show_figures()

    @property
    def keeps(self) -> bool:
        """Whether the part should go into the user's library."""
        return self.keep_field.isChecked()

    @property
    def part(self) -> Part:
        """The part. Raises :class:`MakerError` if the figures are impossible."""
        maker, name = MAKERS[self.type_field.currentIndex()], self.name_field.text().strip()
        text = maker.build(name, {key: field.text() for key, field in self.figures.items()})
        return Part(name, _OWN_CATEGORY, text, maker.symbol, name, note="Made from data-sheet figures.")

    def _show_figures(self) -> None:
        while self._rows.rowCount():
            self._rows.removeRow(0)
        self.figures = {}
        for figure in MAKERS[self.type_field.currentIndex()].figures:
            field = QLineEdit(figure.default)
            field.setPlaceholderText("optional" if figure.is_optional else "")
            field.textChanged.connect(lambda _text: self._update())
            self.figures[figure.key] = field
            self._rows.addRow(figure.title, field)
        self._update()

    def _update(self) -> None:
        try:
            self.text_view.setPlainText(self.part.text)
            problem = ""
        except (MakerError, ArithmeticError) as exc:
            self.text_view.clear()
            problem = str(exc)
        self.problem.setText(problem)
        self._accept.setEnabled(not problem)


class IndexWorker(QThread):
    """Indexes a folder with models in the background.

    Signals:
        progressed: The number of files done, and of all.
        ended: A message for the user, and whether it went well.
    """

    progressed = Signal(int, int)
    ended = Signal(str, bool)

    def __init__(self, index: ModelIndex, folder: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._index, self._folder = index, folder

    def run(self) -> None:
        report: Callable[[int, int], None] = self.progressed.emit
        try:
            count = self._index.build(self._folder, report, self.isInterruptionRequested)
        except LibraryError as exc:
            self.ended.emit(str(exc), False)
            return
        self.ended.emit(f"{count} models can be searched in the library", True)