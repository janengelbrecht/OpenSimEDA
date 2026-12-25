"""Shortcut keys that the user can change."""

from __future__ import annotations

import json
from dataclasses import dataclass

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

_NATIVE = QKeySequence.SequenceFormat.NativeText
_PORTABLE = QKeySequence.SequenceFormat.PortableText


@dataclass
class Command:
    """Something with a shortcut."""

    name: str
    action: QAction
    tip: str
    defaults: list[QKeySequence]


class Shortcuts:
    """Knows the keys of all commands, and remembers those that the user has changed."""

    def __init__(self, settings: QSettings) -> None:
        self._settings = settings
        self.commands: dict[str, Command] = {}
        try:
            stored = json.loads(str(settings.value("shortcuts", "{}")))
        except ValueError:
            stored = {}
        self._own: dict[str, str] = {str(key): str(text) for key, text in stored.items()} if isinstance(stored, dict) else {}

    def add(self, action: QAction, tip: str = "") -> None:
        """Take a command in, with the keys it has now as its defaults."""
        name = action.text().replace("&", "").strip("\u25b6 .\u2026")
        self.commands[name] = Command(name, action, tip or name, action.shortcuts())
        if name in self._own:
            action.setShortcuts([QKeySequence(self._own[name], _PORTABLE)] if self._own[name] else [])
        self._describe(self.commands[name])

    @staticmethod
    def _describe(command: Command) -> None:
        key = command.action.shortcut().toString(_NATIVE)
        command.action.setToolTip(f"{command.tip} ({key})" if key else command.tip)

    def change(self, name: str, key: QKeySequence | None) -> None:
        """Give a command another key; None gives it back its own."""
        command = self.commands[name]
        if key is None:
            self._own.pop(name, None)
            command.action.setShortcuts(command.defaults)
        else:
            self._own[name] = key.toString(_PORTABLE)
            command.action.setShortcuts([] if key.isEmpty() else [key])
        self._describe(command)
        self._settings.setValue("shortcuts", json.dumps(self._own))

    def user_of(self, key: QKeySequence, but: str = "") -> str:
        """Return the command that has a key already, or an empty string.

        The sheet and the graph may use the same key for different things.
        """
        if key.isEmpty():
            return ""
        place = self._place(but)
        for name, item in self.commands.items():
            if name != but and key in item.action.shortcuts() and (not place or self._place(name) in ("", place)):
                return name
        return ""

    def _place(self, name: str) -> str:
        """Return where a key works: ``sheet``, ``graph``, or everywhere if empty."""
        return str(self.commands[name].action.property("place") or "") if name in self.commands else ""


class ShortcutDialog(QDialog):
    """Lists the commands and lets the user change their keys."""

    def __init__(self, shortcuts: Shortcuts, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Keyboard Shortcuts")
        self.resize(560, 560)
        self._shortcuts = shortcuts
        self.filter_field = QLineEdit()
        self.filter_field.setPlaceholderText("Search")
        self.filter_field.setClearButtonEnabled(True)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Command", "Key"])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.key_field = QKeySequenceEdit()
        self.key_field.setMaximumSequenceLength(1)
        self.set_button, self.clear_button = QPushButton("Set"), QPushButton("No Key")
        self.default_button, self.reset_button = QPushButton("Default"), QPushButton("Reset All")
        self.note = QLabel("Choose a command, then press the new key in the field.")
        self.note.setWordWrap(True)
        row = QHBoxLayout()
        for widget in (self.key_field, self.set_button, self.clear_button, self.default_button, self.reset_button):
            row.addWidget(widget)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.filter_field)
        layout.addWidget(self.table)
        layout.addWidget(self.note)
        layout.addLayout(row)
        layout.addWidget(buttons)
        buttons.rejected.connect(self.accept)
        for button in (self.set_button, self.clear_button, self.default_button, self.reset_button):
            button.setAutoDefault(False)
        self.filter_field.textChanged.connect(self._filter)
        self.table.currentCellChanged.connect(lambda *_: self._on_chosen())
        self.set_button.clicked.connect(lambda: self.set_key(self.key_field.keySequence()))
        self.clear_button.clicked.connect(lambda: self.set_key(QKeySequence()))
        self.default_button.clicked.connect(lambda: self.set_key(None))
        self.reset_button.clicked.connect(self.reset)
        for name in shortcuts.commands:
            line = self.table.rowCount()
            self.table.insertRow(line)
            self.table.setItem(line, 0, QTableWidgetItem(name))
            self.table.setItem(line, 1, QTableWidgetItem())
        self._show_keys()
        self.table.selectRow(0)

    def _show_keys(self) -> None:
        for line in range(self.table.rowCount()):
            action = self._shortcuts.commands[self._text(line, 0)].action
            keys = ", ".join(key.toString(_NATIVE) for key in action.shortcuts())
            self.table.setItem(line, 1, QTableWidgetItem(keys))

    def _text(self, line: int, column: int) -> str:
        item = self.table.item(line, column)
        return item.text() if item is not None else ""

    def _filter(self, text: str) -> None:
        for line in range(self.table.rowCount()):
            words = f"{self._text(line, 0)} {self._text(line, 1)}".casefold()
            self.table.setRowHidden(line, text.casefold() not in words)

    @property
    def chosen(self) -> str:
        """The name of the command to change."""
        item = self.table.item(self.table.currentRow(), 0)
        return item.text() if item is not None else ""

    def _on_chosen(self) -> None:
        if self.chosen:
            self.key_field.setKeySequence(self._shortcuts.commands[self.chosen].action.shortcut())

    def set_key(self, key: QKeySequence | None) -> None:
        """Give the chosen command a key. One that had it before loses it."""
        name = self.chosen
        if not name:
            return
        self.note.setText("")
        keys = self._shortcuts.commands[name].defaults if key is None else [key]
        for item in keys:
            if other := self._shortcuts.user_of(item, name):
                left = [present for present in self._shortcuts.commands[other].action.shortcuts() if present != item]
                self._shortcuts.change(other, left[0] if left else QKeySequence())
                self.note.setText(f"{item.toString(_NATIVE)} was used by \u201c{other}\u201d, which has lost it.")
        self._shortcuts.change(name, key)
        self._show_keys()

    def reset(self) -> None:
        """Give all commands their own keys back."""
        for name in self._shortcuts.commands:
            self._shortcuts.change(name, None)
        self.note.setText("All commands have their own keys again.")
        self._show_keys()
        self._on_chosen()