"""The contents of the dock widgets: library, project tree, properties and log."""

from __future__ import annotations

import copy
import html
import logging
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from PySide6.QtCore import QMimeData, QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.analysis.plan import parse_tolerance
from core.library import Library, LibraryError, accepts_model, apply_part, model_text, plain_name, rename_own_model, set_model
from core.model_index import IndexEntry, ModelIndex
from core.models import (
    Component,
    Diagnostic,
    NetLabel,
    Orientation,
    Rotation,
    Schematic,
    SchematicError,
    Severity,
    SymbolDef,
    SymbolKind,
    TextItem,
    Wire,
)
from core.symbols import BUILTIN_SYMBOLS, LOGIC_SYMBOLS
from ui.dialogs import PORT_CHOICES, TEXT_CHOICES
from ui.document import Document
from ui.items import make_font, symbol_icon
from ui.scene import SchematicScene
from ui.simulation import describe
from ui.theme import Theme
from ui.view import SYMBOL_FORMAT

logger = logging.getLogger(__name__)

_DATA = Qt.ItemDataRole.UserRole
_PART = "part:"


# --------------------------------------------------------------------------- #
# Component library
# --------------------------------------------------------------------------- #


class _SymbolTree(QTreeWidget):
    """A tree whose symbols can be dragged to the canvas."""

    def mimeTypes(self) -> list[str]:
        return [SYMBOL_FORMAT]

    def mimeData(self, items: Sequence[QTreeWidgetItem]) -> QMimeData:
        data = QMimeData()
        if items and isinstance(name := items[0].data(0, _DATA), str):
            data.setData(SYMBOL_FORMAT, name.encode())
        return data


class LibraryPanel(QWidget):
    """Lists the symbols, the ready-made parts and, when searching, the models of an indexed folder.

    A key is the name of a symbol, or ``part:`` and the name of a part.

    Signals:
        symbol_chosen: Key of a symbol to place.
        entry_chosen: An :class:`IndexEntry` to place.
        remove_requested: Name of one of the user's own parts.
        edit_requested: Name of one whose symbol is to be changed.
        test_requested: Key of a symbol or part to open a test circuit for.
    """

    symbol_chosen = Signal(str)
    entry_chosen = Signal(object)
    remove_requested = Signal(str)
    edit_requested = Signal(str)
    test_requested = Signal(str)

    def __init__(self, theme: Theme, parts: Library, index: ModelIndex, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.parts, self.index = parts, index
        self._theme = theme
        self.filter_field = QLineEdit()
        self.filter_field.setPlaceholderText("Search components and models")
        self.filter_field.setClearButtonEnabled(True)
        self.tree = _SymbolTree()
        self.tree.setHeaderHidden(True)
        self.tree.setIconSize(QSize(32, 32))
        self.tree.setDragEnabled(True)
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_menu)
        self._entries: dict[str, QTreeWidgetItem] = {}
        self._icons: dict[str, QIcon] = {}
        self._found: QTreeWidgetItem | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 0)
        layout.addWidget(self.filter_field)
        layout.addWidget(self.tree)
        self.filter_field.textChanged.connect(self._filter)
        self.filter_field.returnPressed.connect(self._choose_first)
        self.tree.itemActivated.connect(self._activate)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._search_index)
        self.rebuild()

    def rebuild(self) -> None:
        """Fill the tree again, after the library has changed."""
        self.tree.clear()
        self._entries, self._found = {}, None
        groups: dict[str, QTreeWidgetItem] = {}

        def add(category: str, key: str, text: str, tip: str) -> None:
            if category not in groups:
                groups[category] = QTreeWidgetItem(self.tree, [category])
                groups[category].setFlags(Qt.ItemFlag.ItemIsEnabled)
            entry = QTreeWidgetItem(groups[category], [text])
            entry.setData(0, _DATA, key)
            entry.setToolTip(0, tip)
            self._entries[key] = entry

        for name, symbol in BUILTIN_SYMBOLS.items():
            add(symbol.category, name, symbol.description or name, f"{name}: double-click, or drag to the sheet")
        for part in self.parts:
            text = f"{part.name}  {part.description}".rstrip()
            add(part.category, f"{_PART}{part.name}", text, f"{part.name}, {part.category}\n{part.note}".rstrip())
        self.set_theme(self._theme)
        self._filter(self.filter_field.text())

    def symbol(self, key: str) -> SymbolDef | None:
        """Return what a key stands for. Raises :class:`LibraryError` if the model is unusable."""
        if not key.startswith(_PART):
            return BUILTIN_SYMBOLS.get(key)
        name = key.removeprefix(_PART)
        return self.parts[name].symbol_def() if name in self.parts else None

    def set_theme(self, theme: Theme) -> None:
        """Redraw the icons."""
        self._theme = theme
        self._icons = {}
        for key, entry in self._entries.items():
            name = key
            if key.startswith(_PART):
                part = self.parts[key.removeprefix(_PART)]
                name = key if part.drawing else part.symbol
            if name not in self._icons:
                symbol = self._drawn(name) or BUILTIN_SYMBOLS.get(name) or LOGIC_SYMBOLS.get(name) or BUILTIN_SYMBOLS["custom6"]
                self._icons[name] = symbol_icon(symbol, theme)
            entry.setIcon(0, self._icons[name])

    def _drawn(self, key: str) -> SymbolDef | None:
        """Return the symbol of a part that the user has drawn."""
        try:
            return self.symbol(key) if key.startswith(_PART) else None
        except LibraryError as exc:
            logger.warning("%s", exc)
            return None

    @property
    def visible_symbols(self) -> list[str]:
        """Names of the symbols that match the search."""
        return [key for key, entry in self._entries.items() if not entry.isHidden() and not key.startswith(_PART)]

    @property
    def visible_parts(self) -> list[str]:
        """Names of the parts that match the search."""
        shown = [key for key, entry in self._entries.items() if not entry.isHidden() and key.startswith(_PART)]
        return [key.removeprefix(_PART) for key in shown]

    @property
    def found_entries(self) -> list[IndexEntry]:
        """The models of the indexed folder that match the search."""
        if self._found is None:
            return []
        rows = [self._found.child(row) for row in range(self._found.childCount())]
        return [row.data(0, _DATA) for row in rows if row is not None]

    def _filter(self, text: str) -> None:
        words = text.casefold().split()
        matching = {f"{_PART}{part.name}" for part in self.parts.search(text)}
        for key, entry in self._entries.items():
            if key.startswith(_PART):
                entry.setHidden(key not in matching)
            else:
                symbol = BUILTIN_SYMBOLS[key]
                searched = f"{symbol.name} {symbol.description} {symbol.category}".casefold()
                entry.setHidden(not all(word in searched for word in words))
        for index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(index)
            assert group is not None
            entries = [child for row in range(group.childCount()) if (child := group.child(row)) is not None]
            group.setHidden(all(entry.isHidden() for entry in entries))
            is_basic = bool(entries) and str(entries[0].data(0, _DATA)) in BUILTIN_SYMBOLS
            group.setExpanded(bool(words) or is_basic)
        self._show_found([])
        self._search_timer.start()

    def _search_index(self) -> None:
        text = self.filter_field.text()
        try:
            self._show_found(self.index.search(text) if text.strip() else [])
        except LibraryError as exc:
            logger.warning("%s", exc)

    def _show_found(self, entries: list[IndexEntry]) -> None:
        if self._found is not None:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(self._found))
            self._found = None
        if not entries:
            return
        self._found = QTreeWidgetItem(self.tree, ["Model files"])
        self._found.setFlags(Qt.ItemFlag.ItemIsEnabled)
        for entry in entries:
            row = QTreeWidgetItem(self._found, [f"{entry.name}  {entry.kind}  {entry.path.name}"])
            row.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            row.setData(0, _DATA, entry)
            row.setToolTip(0, str(entry.path))
        self._found.setExpanded(True)

    def _choose_first(self) -> None:
        text = self.filter_field.text()
        found = self.parts.search(text) if text.strip() else []
        if found and found[0].key.startswith(plain_name(text)[: len(found[0].key)]):
            self.symbol_chosen.emit(f"{_PART}{found[0].name}")
        elif names := self.visible_symbols:
            self.symbol_chosen.emit(names[0])
        elif found:
            self.symbol_chosen.emit(f"{_PART}{found[0].name}")
        elif self.found_entries:
            self.entry_chosen.emit(self.found_entries[0])

    def _activate(self, entry: QTreeWidgetItem) -> None:
        data = entry.data(0, _DATA)
        if isinstance(data, IndexEntry):
            self.entry_chosen.emit(data)
        elif data:
            self.symbol_chosen.emit(data)

    def _show_menu(self, position: QPoint) -> None:
        item = self.tree.itemAt(position)
        key = item.data(0, _DATA) if item is not None else None
        if not isinstance(key, str):
            return
        name = key.removeprefix(_PART) if key.startswith(_PART) else ""
        menu = QMenu(self)
        menu.addAction("Open Test Circuit", lambda: self.test_requested.emit(key))
        if name and name in self.parts and self.parts.is_own(self.parts[name]):
            menu.addSeparator()
            menu.addAction("Edit Symbol\u2026", lambda: self.edit_requested.emit(name))
            menu.addAction(f"Remove {name} from My Library", lambda: self.remove_requested.emit(name))
        menu.exec(self.tree.viewport().mapToGlobal(position))
        menu.deleteLater()

    def key_at(self, position: QPoint) -> str:
        """Return the key under a place on the screen, or an empty text."""
        item = self.tree.itemAt(self.tree.viewport().mapFromGlobal(position))
        key = item.data(0, _DATA) if item is not None else None
        return key if isinstance(key, str) else ""


# --------------------------------------------------------------------------- #
# Project hierarchy
# --------------------------------------------------------------------------- #


class ProjectPanel(QTreeWidget):
    """Shows the sheets, the blocks that refer to them, and their parts.

    Signals:
        sheet_activated: Name of a sheet to open.
        component_activated: Sheet name and id of a component to show.
    """

    sheet_activated = Signal(str)
    component_activated = Signal(str, str)

    def __init__(self, document: Document, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._document = document
        self._collapsed: set[str] = set()
        self.setHeaderHidden(True)
        self.itemActivated.connect(self._activate)
        self.itemClicked.connect(self._show_component)
        self.itemCollapsed.connect(lambda item: self._collapsed.add(self._path(item)))
        self.itemExpanded.connect(lambda item: self._collapsed.discard(self._path(item)))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.rebuild)
        document.sheet_changed.connect(self._timer.start)
        document.sheets_changed.connect(self._timer.start)
        document.replaced.connect(self._timer.start)
        self.rebuild()

    @staticmethod
    def _path(item: QTreeWidgetItem | None) -> str:
        parts = []
        while item is not None:
            parts.append(item.text(0))
            item = item.parent()
        return "/".join(reversed(parts))

    def rebuild(self) -> None:
        """Fill the tree from the project."""
        project = self._document.project
        self.blockSignals(True)
        self.clear()
        used: set[str] = set()
        self._add_sheet(self.invisibleRootItem(), project.root, project.root, (), used)
        for name in project.sheets:
            if name not in used:
                self._add_sheet(self.invisibleRootItem(), f"{name} (not placed)", name, (), used)
        self.blockSignals(False)

    def _add_sheet(
        self, parent: QTreeWidgetItem, text: str, name: str, above: tuple[str, ...], used: set[str], block: str = ""
    ) -> None:
        node = QTreeWidgetItem(parent, [text])
        node.setData(0, _DATA, (above[-1] if above else name, block, name))
        sheet = self._document.project.sheets.get(name)
        used.add(name)
        if sheet is None or name in above:
            return  # a missing sheet, or a sheet inside itself
        parts = sorted(sheet.components.values(), key=lambda part: _natural_key(part.reference))
        for part in parts:
            if part.symbol.kind is SymbolKind.BLOCK:
                self._add_sheet(node, f"{part.reference}: {part.sheet}", part.sheet, (*above, name), used, part.id)
        for part in parts:
            if part.symbol.kind not in (SymbolKind.BLOCK, SymbolKind.GROUND, SymbolKind.GRAPHIC):
                entry = QTreeWidgetItem(node, [f"{part.reference}  {part.value}".rstrip()])
                entry.setData(0, _DATA, (name, part.id, ""))
        node.setExpanded(self._path(node) not in self._collapsed)

    def _activate(self, item: QTreeWidgetItem) -> None:
        sheet, component_id, target = item.data(0, _DATA)
        if target in self._document.project.sheets:
            self.sheet_activated.emit(target)
        else:
            self.component_activated.emit(sheet, component_id)

    def _show_component(self, item: QTreeWidgetItem) -> None:
        sheet, component_id, _ = item.data(0, _DATA)
        if component_id:
            self.component_activated.emit(sheet, component_id)


def _natural_key(text: str) -> tuple[str, int]:
    prefix = text.rstrip("0123456789")
    return prefix, int(text[len(prefix) :] or 0)


# --------------------------------------------------------------------------- #
# Properties
# --------------------------------------------------------------------------- #


class PropertiesPanel(QScrollArea):
    """Shows and edits the selected item.

    Args:
        parts: Parts whose models are used when their name is entered as a value.

    Signals:
        keep_requested: Id of a component that should go into the user's library.
    """

    keep_requested = Signal(str)

    def __init__(self, parts: Library, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._parts = parts
        self._drafts: dict[str, tuple[str, str]] = {}  # models with mistakes, and what is wrong
        self._scene: SchematicScene | None = None
        self._item_id = ""
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.rebuild)
        self.rebuild()

    def set_scene(self, scene: SchematicScene | None) -> None:
        """Follow the selection of another sheet."""
        if self._scene is not None:
            self._scene.selectionChanged.disconnect(self._later)
            self._scene.document.sheet_changed.disconnect(self._later)
            self._scene.document.component_tuned.disconnect(self._on_tuned)
        self._scene = scene
        if scene is not None:
            scene.selectionChanged.connect(self._later)
            scene.document.sheet_changed.connect(self._later)
            scene.document.component_tuned.connect(self._on_tuned)
        self.rebuild()

    def _on_tuned(self, _sheet: str, component_id: str, _electrical: bool) -> None:
        if component_id == self._item_id:
            self._later()

    def _later(self) -> None:
        # Not at once: a field may be in the middle of reporting its change.
        self._timer.start()

    def focus_main_field(self) -> None:
        """Put the cursor in the most important field."""
        self.rebuild()
        for name in ("Value", "Text", "Name"):
            field = self.findChild(QWidget, name)
            if field is not None:
                field.setFocus()
                if isinstance(field, QLineEdit):
                    field.selectAll()
                return

    def field(self, name: str) -> QWidget:
        """Return an input field by its title; KeyError if not shown."""
        field = self.findChild(QWidget, name)
        if field is None:
            raise KeyError(name)
        return field

    def rebuild(self) -> None:
        """Show the present selection."""
        self._timer.stop()
        old = self.takeWidget()
        focused = ""
        if old is not None:
            focus = self.window().focusWidget() if self.isVisible() else None
            if focus is not None and old.isAncestorOf(focus) and focus.hasFocus():
                focused = focus.objectName()
            old.setParent(None)
            old.deleteLater()
        page = QWidget()
        page.setObjectName("propertiesPage")
        column = QVBoxLayout(page)
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        column.addLayout(form)
        column.addStretch()
        previous, self._item_id = self._item_id, ""
        if self._scene is not None:
            self._fill(form, self._scene, self._scene.selected_ids)
        self.setWidget(page)
        if focused and self._item_id == previous and (field := page.findChild(QWidget, focused)) is not None:
            field.setFocus()

    def _fill(self, form: QFormLayout, scene: SchematicScene, ids: list[str]) -> None:
        sheet = scene.sheet
        if len(ids) != 1:
            if ids:
                form.addRow(QLabel(f"{len(ids)} items selected"))
            else:
                self._fill_sheet(form, sheet)
            return
        self._item_id = ids[0]
        if component := sheet.components.get(ids[0]):
            self._fill_component(form, component)
        elif label := sheet.labels.get(ids[0]):
            self._fill_label(form, label)
        elif text := sheet.texts.get(ids[0]):
            self._fill_text(form, text)
        elif wire := sheet.wires.get(ids[0]):
            self._fill_wire(form, scene, wire)

    @staticmethod
    def _fill_sheet(form: QFormLayout, sheet: Schematic) -> None:
        form.addRow("Sheet", QLabel(sheet.name))
        form.addRow("Components", QLabel(str(sum(c.symbol.kind is not SymbolKind.GROUND for c in sheet.components.values()))))
        form.addRow("Nets", QLabel(str(len(sheet.connectivity().nets))))

    @staticmethod
    def _fill_wire(form: QFormLayout, scene: SchematicScene, wire: Wire) -> None:
        form.addRow("Net", QLabel(scene.connectivity.net_of_wire(wire.id).name))
        form.addRow("Length", QLabel(str(wire.start.manhattan(wire.end))))

    def _fill_component(self, form: QFormLayout, component: Component) -> None:
        kind = component.symbol.kind
        symbol = QLabel(component.symbol.description or component.symbol.name)
        symbol.setWordWrap(True)
        form.addRow("Symbol", symbol)
        if kind is not SymbolKind.GROUND:
            self._line(form, "Reference", component.reference, self._rename)
        if kind is SymbolKind.BLOCK:
            form.addRow("Sheet", QLabel(component.sheet))
        elif kind is not SymbolKind.GROUND:
            self._line(form, "Value", component.value, self._set_value)
        if component.symbol.prefix in ("R", "C", "L", "V", "I"):
            self._line(form, "Tolerance", component.attributes.get("tolerance", ""), _set_tolerance)
        turn = QComboBox()
        turn.addItems([f"{rotation.degrees}\u00b0" for rotation in Rotation])
        turn.setCurrentIndex(list(Rotation).index(component.orientation.rotation))
        turn.activated.connect(
            lambda index: self._change(
                lambda c: setattr(c, "orientation", Orientation(list(Rotation)[index], c.orientation.mirrored))
            )
        )
        self._add(form, "Rotation", turn)
        mirrored = QCheckBox()
        mirrored.setChecked(component.orientation.mirrored)
        mirrored.toggled.connect(
            lambda on: self._change(lambda c: setattr(c, "orientation", Orientation(c.orientation.rotation, on)))
        )
        self._add(form, "Mirrored", mirrored)
        if kind is SymbolKind.GROUND:
            return
        enabled = QCheckBox()
        enabled.setChecked(component.enabled)
        enabled.toggled.connect(lambda on: self._change(lambda c: setattr(c, "enabled", on)))
        self._add(form, "Simulate", enabled)
        if accepts_model(component.symbol):
            self._fill_model(form, component)
        self._table(form, "Parameters", component.params, "Written to the netlist as name=value")
        self._table(form, "Attributes", component.attributes, "Extra information that is not simulated")

    def _fill_model(self, form: QFormLayout, component: Component) -> None:
        present = model_text(component)
        text, problem = self._drafts.get(component.id, (present, ""))
        field = _TextField(text)
        field.setObjectName("Model")
        field.setPlaceholderText(".model NAME TYPE(...)  or  .subckt NAME nodes \u2026 .ends")
        field.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        nodes = "  ".join(f"{index}={pin.name}" for index, pin in enumerate(component.symbol.ordered_pins, start=1))
        field.setToolTip(f"Saved with the part. Order of the nodes: {nodes}")
        field.edited.connect(lambda value: self._enter_model(component.id, value))
        form.addRow(QLabel(f"SPICE model (nodes: {nodes})"))
        form.addRow(field)
        warning = QLabel(problem)
        warning.setObjectName("ModelProblem")
        warning.setWordWrap(True)
        warning.setVisible(bool(problem))
        form.addRow(warning)
        keep = QPushButton("Save to My Library\u2026")
        keep.setEnabled(bool(present) and not problem)
        keep.clicked.connect(lambda: self.keep_requested.emit(component.id))
        form.addRow(keep)

    def _enter_model(self, component_id: str, text: str) -> None:
        """Take over a model, or keep the text for correction if it has a mistake."""
        component = self._scene.sheet.components.get(component_id) if self._scene is not None else None
        if component is None or self._scene is None:
            return
        try:
            set_model(copy.deepcopy(component), text)
        except (LibraryError, ValueError) as exc:
            self._drafts[component_id] = text, str(exc)
        else:
            self._drafts.pop(component_id, None)
            self._scene.update_item(component_id, "Edit model", lambda item: set_model(item, text))
        self._later()

    def _set_value(self, component: Component, text: str) -> None:
        name = (text.split() or [""])[0]
        is_new = name.casefold() not in (known.casefold() for known in component.symbol.models)
        if is_new and accepts_model(component.symbol) and name in self._parts and apply_part(component, self._parts[name]):
            return
        rename_own_model(component, text)

    def _fill_label(self, form: QFormLayout, label: NetLabel) -> None:
        self._line(form, "Name", label.name, _set_label_name)
        port = QComboBox()
        port.addItems([text for text, _ in PORT_CHOICES])
        port.setCurrentIndex([value for _, value in PORT_CHOICES].index(label.port))
        port.activated.connect(lambda index: self._change(lambda item: setattr(item, "port", PORT_CHOICES[index][1])))
        self._add(form, "Type", port)

    def _fill_text(self, form: QFormLayout, text: TextItem) -> None:
        kind = QComboBox()
        kind.addItems([title for title, _ in TEXT_CHOICES])
        kind.setCurrentIndex([value for _, value in TEXT_CHOICES].index(text.kind))
        kind.activated.connect(lambda index: self._change(lambda item: setattr(item, "kind", TEXT_CHOICES[index][1])))
        self._add(form, "Type", kind)
        field = _TextField(text.text)
        field.edited.connect(lambda value: self._change(lambda item: setattr(item, "text", value)))
        field.setObjectName("Text")
        form.addRow(field)

    # -- fields ------------------------------------------------------------------- #

    def _add(self, form: QFormLayout, title: str, field: QWidget) -> None:
        field.setObjectName(title)
        form.addRow(title, field)

    def _line(self, form: QFormLayout, title: str, value: str, change: Callable[[Any, str], None]) -> None:
        field = QLineEdit(value)

        def commit() -> None:
            if field.isModified():
                field.setModified(False)
                text = field.text().strip()
                self._change(lambda item: change(item, text))

        field.editingFinished.connect(commit)
        self._add(form, title, field)

    def _table(self, form: QFormLayout, title: str, values: dict[str, str], hint: str) -> None:
        # What importers have stored for the way back is of no use to people.
        internal = {name: value for name, value in values.items() if name.startswith("_")}
        values = {name: value for name, value in values.items() if name not in internal}
        table = QTableWidget(len(values) + 1, 2)
        table.setObjectName(title)
        table.setToolTip(hint)
        table.setHorizontalHeaderLabels(["Name", "Value"])
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().hide()
        for row, (name, value) in enumerate(values.items()):
            table.setItem(row, 0, QTableWidgetItem(name))
            table.setItem(row, 1, QTableWidgetItem(value))
        table.setMinimumHeight(34 + 30 * (len(values) + 1))
        table.setMaximumHeight(34 + 30 * (len(values) + 2))
        field = "params" if title == "Parameters" else "attributes"

        def commit() -> None:
            rows = [[cell.text().strip() if (cell := table.item(row, column)) else "" for column in (0, 1)]
                    for row in range(table.rowCount())]  # fmt: skip
            # A name without a value is still being filled in.
            if all(value or not name or name in values for name, value in rows):
                entered = {name: value for name, value in rows if name}
                self._change(lambda item: setattr(item, field, entered | internal))

        table.cellChanged.connect(commit)
        form.addRow(QLabel(title))
        form.addRow(table)

    def _rename(self, component: Component, reference: str) -> None:
        assert self._scene is not None
        self._scene.sheet.rename_component(component.id, reference)

    def _change(self, change: Callable[[Any], None]) -> None:
        if self._scene is not None and self._item_id:
            self._scene.update_item(self._item_id, "Edit properties", change)
            self._later()  # also puts a rejected value back


def _set_label_name(label: NetLabel, name: str) -> None:
    if not name:
        raise SchematicError("a net label needs a name")
    label.name = name


def _set_tolerance(component: Component, text: str) -> None:
    if text:
        try:
            parse_tolerance(text)
        except ValueError as exc:
            raise SchematicError(f"{text!r} is not a tolerance such as 5%") from exc
        component.attributes["tolerance"] = text
    else:
        component.attributes.pop("tolerance", None)


class _TextField(QPlainTextEdit):
    """A multi-line field that reports its text when the user leaves it."""

    edited = Signal(str)

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setFont(make_font(9, mono=True))
        self.setMinimumHeight(120)
        self.setTabChangesFocus(True)

    def focusOutEvent(self, event: Any) -> None:
        super().focusOutEvent(event)
        if self.document().isModified():
            self.document().setModified(False)
            self.edited.emit(self.toPlainText().strip())


# --------------------------------------------------------------------------- #
# Log
# --------------------------------------------------------------------------- #

_MAX_LINES = 5000


class LogPanel(QTextBrowser):
    """Messages from the simulator and the application.

    Signals:
        finding_requested: A :class:`Diagnostic` whose place the user wants to see.
        fix_requested: A :class:`Fix` to carry out.
        help_requested: The topic that the user wants explained.
    """

    finding_requested = Signal(object)
    fix_requested = Signal(object)
    help_requested = Signal(str)

    def __init__(self, theme: Theme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._entries: deque[tuple[str, Severity, int]] = deque(maxlen=_MAX_LINES)
        self._findings: list[Diagnostic] = []  # an entry has the index of its own, or -1
        self.setOpenLinks(False)
        self.setFont(make_font(9, mono=True))
        self.document().setMaximumBlockCount(_MAX_LINES)
        self.anchorClicked.connect(self._follow)

    def add(self, text: str, severity: Severity = Severity.INFO, finding: int = -1) -> None:
        """Append a message."""
        for line in text.splitlines() or [""]:
            self._entries.append((line, severity, finding))
            self.append(self._format(line, severity, finding))

    def add_diagnostic(self, item: Diagnostic) -> None:
        """Append a message about the drawing, linked to the place, with what can be done."""
        self._findings.append(item)
        self.add(" ".join(describe(item).splitlines()), item.severity, len(self._findings) - 1)

    def clear_log(self) -> None:
        """Remove all messages."""
        self._entries.clear()
        self._findings.clear()
        self.clear()

    def set_theme(self, theme: Theme) -> None:
        """Recolour the messages."""
        self._theme = theme
        self.clear()
        for entry in self._entries:
            self.append(self._format(*entry))

    def _format(self, text: str, severity: Severity, finding: int) -> str:
        colors = {Severity.INFO: self._theme.text, Severity.WARNING: self._theme.selection}
        color = colors.get(severity, self._theme.error)
        body = html.escape(text).replace("  ", "&nbsp; ") or "&nbsp;"
        if finding < 0:
            return f'<span style="color:{color}">{body}</span>'
        item = self._findings[finding]
        has_place = item.component_id is not None or item.position is not None or bool(item.nets)
        result = f'<a href="show:{finding}" style="color:{color}">{body}</a>' if has_place else f'<span style="color:{color}">{body}</span>'
        links = [(f"fix:{finding}.{index}", fix.title) for index, fix in enumerate(item.fixes)]
        links += [(f"help:{finding}", "Explain")] if item.topic else []
        accent = self._theme.accent
        return result + "".join(f' &nbsp;<a href="{link}" style="color:{accent}">[{html.escape(title)}]</a>' for link, title in links)

    def _follow(self, url: QUrl) -> None:
        kind, _, rest = url.toString().partition(":")
        number, _, index = rest.partition(".")
        item = self._findings[int(number)]
        if kind == "show":
            self.finding_requested.emit(item)
        elif kind == "fix":
            self.fix_requested.emit(item.fixes[int(index)])
        elif kind == "help":
            self.help_requested.emit(item.topic)


class LogBridge(QObject):
    """Sends warnings of the :mod:`logging` module to the UI, from any thread.

    Add :attr:`handler` to a logger.
    """

    record_logged = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.handler = _BridgeHandler(self)


class _BridgeHandler(logging.Handler):
    def __init__(self, bridge: LogBridge) -> None:
        super().__init__(logging.WARNING)
        self._bridge = bridge
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        severity = Severity.ERROR if record.levelno >= logging.ERROR else Severity.WARNING
        self._bridge.record_logged.emit(self.format(record), severity)
