"""The window with the manual."""

from __future__ import annotations

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton, QSplitter, QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget

from core.manual import CHAPTERS, Page, pages, search
from core.models import Component
from core.symbols import BUILTIN_SYMBOLS
from core.test_circuits import TestCircuit, circuit_for, circuit_of_netlist
from ui.theme import Theme

_KEY = Qt.ItemDataRole.UserRole


def example_of(page: Page) -> TestCircuit | None:
    """Return the circuit that goes with a page, or None if it has none."""
    if page.example:
        return circuit_of_netlist(page.title, page.example, page.traces)
    name = "fra" if page.key == ".fra" else page.key.removeprefix("part:")
    if page.key != ".fra" and not page.key.startswith("part:"):
        return None
    return circuit_for(Component.create(BUILTIN_SYMBOLS[name], "X1"))


class ManualWindow(QWidget):
    """Shows the pages, with a table of contents and a search.

    Signals:
        example_requested: Key of a page whose circuit is to be opened.
    """

    example_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("OpenSimEDA Help")
        self.resize(860, 600)
        self.search_field = QLineEdit()
        self.search_field.setPlaceholderText("Search")
        self.search_field.setClearButtonEnabled(True)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.text = QTextBrowser()
        self.text.setOpenLinks(False)
        self.back_button = QPushButton("&Back")
        self.example_button = QPushButton("Open &Example")
        self.example_button.setToolTip("Open a circuit that shows this, and run it")
        self._past: list[str] = []
        self.key = ""
        left = QWidget()
        side = QVBoxLayout(left)
        side.setContentsMargins(0, 0, 0, 0)
        side.addWidget(self.search_field)
        side.addWidget(self.tree)
        right = QWidget()
        main = QVBoxLayout(right)
        main.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(self.back_button)
        row.addWidget(self.example_button)
        row.addStretch()
        main.addLayout(row)
        main.addWidget(self.text)
        splitter = QSplitter()
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([260, 600])
        QVBoxLayout(self).addWidget(splitter)
        self.search_field.textChanged.connect(self._fill)
        self.tree.itemClicked.connect(self._on_item)
        self.tree.itemActivated.connect(self._on_item)
        self.text.anchorClicked.connect(self._on_link)
        self.back_button.clicked.connect(self.back)
        self.example_button.clicked.connect(lambda: self.example_requested.emit(self.key))
        self._fill("")
        self.open("start")

    def set_theme(self, _theme: Theme) -> None:
        """Write the page again, as the links keep the colour they were made with."""
        if self.key:
            self._show(pages()[self.key])

    def _fill(self, words: str) -> None:
        self.tree.clear()
        found = search(words)
        for chapter in CHAPTERS:
            inside = [page for page in found if page.chapter == chapter]
            if not inside:
                continue
            group = QTreeWidgetItem(self.tree, [chapter])
            for page in inside:
                QTreeWidgetItem(group, [page.title]).setData(0, _KEY, page.key)
            group.setExpanded(bool(words.strip()) or chapter == CHAPTERS[0])

    def _on_item(self, item: QTreeWidgetItem) -> None:
        if key := item.data(0, _KEY):
            self.open(str(key))

    def _on_link(self, link: QUrl) -> None:
        if link.scheme() == "page":  # there are no others, so nothing is ever fetched
            self.open(link.path())

    def open(self, key: str) -> None:
        """Show a page."""
        page = pages().get(key)
        if page is None or key == self.key:
            return
        if self.key:
            self._past.append(self.key)
        self._show(page)

    def back(self) -> None:
        """Show the page before this one."""
        if self._past:
            self._show(pages()[self._past.pop()])

    def _show(self, page: Page) -> None:
        self.key = page.key
        example = f"\n\n**Example**\n\n```\n{page.example.strip()}\n```\n" if page.example else ""
        self.text.setMarkdown(f"# {page.title}\n\n{page.text}{example}")
        self.back_button.setEnabled(bool(self._past))
        self.example_button.setVisible(example_of(page) is not None)
