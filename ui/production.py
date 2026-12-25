"""The window with all parts that have to be bought, and what a board needs to know about them."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QPlainTextEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)  # fmt: skip

from core.models import Component, ModelError
from core.production import (
    BOARD_FORMATS, CHIP, FOOTPRINT, IN_BOM, MANUFACTURER, PART_NUMBER, PINS, TOLERANCE, Assembly, BoardFormat, attribute,
    check_board, is_physical, key_of, physical_parts, suggest, take_apart,
)  # fmt: skip
from core.packages import can_be_turned
from ui.document import Document

_EDITED = (FOOTPRINT, PINS, CHIP, MANUFACTURER, PART_NUMBER, TOLERANCE)
_HEADS = ("Reference", "Value", "Footprint", "Legs", "Chip", "Manufacturer", "Part number", "Tolerance")
_LEGS = 3
_ID = Qt.ItemDataRole.UserRole


class ProductionDialog(QDialog):
    """Shows the parts as a table to fill in, and saves the list and the netlist.

    Args:
        document: What is shown; each change is a step to undo.
        save_list: Asks for a file and writes the list of parts.
        save_board: The same for a netlist in one of the formats.
    """

    def __init__(
        self, document: Document, save_list: Callable[[Assembly], object], save_board: Callable[[Assembly, BoardFormat], object],
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self.setWindowTitle("Parts and Board")
        self.resize(980, 560)
        self._document, self._save_list, self._save_board = document, save_list, save_board
        about = QLabel("Untick what is not to be bought. Legs are the numbers on the package, in the order that the tip of the field shows.")
        about.setWordWrap(True)
        self.table = QTableWidget(0, len(_HEADS))
        self.table.setHorizontalHeaderLabels(_HEADS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.findings = QPlainTextEdit()
        self.findings.setReadOnly(True)
        self.findings.setMaximumHeight(120)
        self.suggest_button = QPushButton("&Suggest Footprints and Legs")
        self.suggest_button.clicked.connect(self.fill_in)
        self.list_button = QPushButton("Save Parts &List\u2026")
        self.list_button.clicked.connect(lambda: self._export(self._save_list))
        self.board_button = QPushButton("Save &Netlist for Board")
        menu = QMenu(self)
        for item in BOARD_FORMATS:
            menu.addAction(f"{item.name}\u2026", lambda item=item: self._export(lambda made: self._save_board(made, item)))  # type: ignore[misc]
        self.board_button.setMenu(menu)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        row = QHBoxLayout()
        for button in (self.suggest_button, self.list_button, self.board_button):
            button.setAutoDefault(False)
            row.addWidget(button)
        row.addStretch()
        row.addWidget(buttons)
        layout = QVBoxLayout(self)
        for widget in (about, self.table, self.findings):
            layout.addWidget(widget)
        layout.addLayout(row)
        self.table.itemChanged.connect(self._on_changed)
        self.refresh()
        self.table.resizeColumnsToContents()

    def refresh(self) -> None:
        """Show what the project says now."""
        parts = list(physical_parts(self._document.project))
        self.table.blockSignals(True)
        self.table.setRowCount(len(parts))
        for row, (sheet, part) in enumerate(parts):
            for column, text in enumerate((part.reference, part.value, *(attribute(part, name) for name in _EDITED))):
                item = QTableWidgetItem(text)
                item.setData(_ID, (sheet, part.id))
                if column == 0:
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked if is_physical(part) else Qt.CheckState.Unchecked)
                    item.setToolTip(f"{part.symbol.description or part.symbol.name}, on {sheet}")
                elif column == 1:
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                elif column == _LEGS:
                    names = " ".join(pin.name for pin in part.symbol.ordered_pins)
                    item.setToolTip("Either way round is right" if can_be_turned(part) else f"The legs of: {names}")
                self.table.setItem(row, column, item)
        self.table.blockSignals(False)
        try:
            found = [item.message for item in check_board(take_apart(self._document.project))]
        except ModelError as exc:
            found = [str(exc)]
        self.findings.setPlainText("\n".join(found) or "Everything that a board needs is there.")

    def _part(self, item: QTableWidgetItem) -> tuple[str, Component]:
        sheet, key = item.data(_ID)
        return sheet, self._document.project.sheets[sheet].components[key]

    def _on_changed(self, item: QTableWidgetItem) -> None:
        sheet, part = self._part(item)
        changes: dict[str, str] = {}
        if item.column() == 0:
            changes[IN_BOM] = "yes" if item.checkState() is Qt.CheckState.Checked else "no"
        else:
            changes[key_of(part, _EDITED[item.column() - 2])] = " ".join(item.text().split())
        self._write({(sheet, part.id): changes}, f"Change {part.reference}")

    def _write(self, changes: dict[tuple[str, str], dict[str, str]], text: str) -> None:
        stack = self._document.undo_stack
        stack.beginMacro(text)
        for name in dict.fromkeys(sheet for sheet, _ in changes):
            with self._document.edit(name, text) as sheet:
                for (where, key), new in changes.items():
                    if where == name:
                        attributes = sheet.components[key].attributes
                        attributes.update(new)
                        for empty in [key for key, value in attributes.items() if not value and key in new]:
                            del attributes[empty]
        stack.endMacro()
        self.refresh()

    def fill_in(self) -> None:
        """Fill in what is empty for the parts that the program knows."""
        if found := suggest(self._document.project):
            self._write(found, "Suggest Footprints")

    def _export(self, save: Callable[[Assembly], object]) -> None:
        try:
            save(take_apart(self._document.project))
        except ModelError as exc:
            self.findings.setPlainText(str(exc))


def written_for(path: Path, suffix: str) -> Path:
    """Return the path with the suffix, if it has none."""
    return path if path.suffix else path.with_name(path.name + suffix)
