"""The dialog of the online library: collections of models on GitHub."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from core.library import LibraryError
from core.model_index import IndexEntry, ModelIndex, read_entry
from core.online import DEFAULT_SOURCE, CancelledError, Collection, Description, OnlineError, OnlineLibrary, Source
from ui.items import make_font
from ui.theme import Theme

_MOST_SHOWN = 300
_MOST_SEARCHED = 5000


class OnlineWorker(QThread):
    """Does one thing with the network in the background.

    Signals:
        progressed: How far it has come, in words.
        ended: What it has found, and an error message; one of them is empty.
    """

    progressed = Signal(str)
    ended = Signal(object, str)

    def __init__(self, work: Callable[[OnlineWorker], object], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._work = work

    def run(self) -> None:
        try:
            result = self._work(self)
        except CancelledError:
            self.ended.emit(None, "")
        except (OnlineError, LibraryError) as exc:
            self.ended.emit(None, str(exc))
        else:
            self.ended.emit(result, "")


class OnlineDialog(QDialog):
    """Shows where a collection comes from and its licence, fetches it, and finds models in it.

    ``entry`` is the model to place, when the dialog has been accepted.
    """

    def __init__(
        self, theme: Theme, index: ModelIndex, settings: QSettings, library: OnlineLibrary | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Online Library")
        self.resize(900, 620)
        self._theme, self._index, self._settings = theme, index, settings
        self.library = library or OnlineLibrary()
        self.entry: IndexEntry | None = None
        self.collection: Collection | None = None
        self._description: Description | None = None
        self._worker: OnlineWorker | None = None
        self._create_widgets()
        self._fill_sources()
        self._show_source()

    def _create_widgets(self) -> None:
        self.source_field = QComboBox()
        self.source_field.setEditable(True)
        self.source_field.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.source_field.setToolTip("The address of a public repository on GitHub")
        self.look_button, self.fetch_button = QPushButton("Look Up"), QPushButton("Download")
        self.look_button.setToolTip("Ask GitHub for the description and the licence")
        self.remove_button, self.licence_button = QPushButton("Remove"), QPushButton("Show Licence")
        self.about = QLabel()
        self.about.setWordWrap(True)
        self.about.setMinimumHeight(64)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.search_field = QLineEdit()
        self.search_field.setPlaceholderText("Search models, such as BC547 or LM358")
        self.search_field.setClearButtonEnabled(True)
        self.list = QListWidget()
        self.text_view = QPlainTextEdit()
        self.text_view.setReadOnly(True)
        self.text_view.setFont(make_font(9, mono=True))
        self.text_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.place_button, self.close_button = QPushButton("Place\u2026"), QPushButton("Close")
        self.place_button.setEnabled(False)

        top = QHBoxLayout()
        top.addWidget(QLabel("Source"))
        top.addWidget(self.source_field, 1)
        for button in (self.look_button, self.fetch_button, self.licence_button, self.remove_button):
            button.setAutoDefault(False)
            top.addWidget(button)
        across = QSplitter()
        across.addWidget(self.list)
        across.addWidget(self.text_view)
        across.setSizes([320, 560])
        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.place_button)
        bottom.addWidget(self.close_button)
        self.place_button.setAutoDefault(False)
        self.close_button.setAutoDefault(False)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.about)
        layout.addWidget(self.progress)
        layout.addWidget(self.search_field)
        layout.addWidget(across, 1)
        layout.addLayout(bottom)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self.search)
        self.source_field.currentTextChanged.connect(lambda _text: self._show_source())
        self.look_button.clicked.connect(self.look_up)
        self.fetch_button.clicked.connect(self.fetch_or_stop)
        self.licence_button.clicked.connect(self.show_licence)
        self.remove_button.clicked.connect(self.remove)
        self.search_field.textChanged.connect(lambda _text: self._timer.start())
        self.list.currentItemChanged.connect(lambda item, _old: self._show_model(item))
        self.list.itemActivated.connect(lambda _item: self._place())
        self.place_button.clicked.connect(self._place)
        self.close_button.clicked.connect(self.reject)

    # -- source -------------------------------------------------------------------- #

    def _fill_sources(self) -> None:
        known = [DEFAULT_SOURCE.address, *(item.source.address for item in self.library.collections())]
        self.source_field.addItems(list(dict.fromkeys(known)))
        if last := str(self._settings.value("online", "")):
            self.source_field.setCurrentText(last)

    def _source(self) -> Source | None:
        """Return the chosen repository; None, with a message, if the address is no good."""
        try:
            return Source.parse(self.source_field.currentText())
        except OnlineError as exc:
            self.status.setText(f"{str(exc)[0].upper()}{str(exc)[1:]}.")
            return None

    def _show_source(self) -> None:
        """Tell what is known of the chosen repository, without asking anyone."""
        self._description = None
        self.status.clear()
        source = self._source()
        self.collection = self.library.collection(source) if source is not None else None
        self._show_about()
        self.search()

    def _show_about(self) -> None:
        here, told = self.collection, self._description
        lines = []
        if told is not None:
            size = f"at most about {max(1, round(told.size / 1e6))} MB" if told.size else "of unknown size"
            lines = [told.text, f"Licence: {told.licence or 'none is stated, so ask the author before you use it for more than trying it out'}.",
                     f"The download is {size}."]  # fmt: skip
        if here is not None:
            version = f", version {here.revision[:10]}" if here.revision else ""
            lines.append(f"On this computer: {here.files} files, fetched {here.fetched}{version}.")
            if told is None:
                lines.append(f"Licence: {here.licence or 'not known'}.")
        elif told is None:
            lines.append("Nothing has been fetched yet. Look Up asks GitHub about the size and the licence. Download fetches the models.")
        self.about.setText("\n".join(filter(None, lines)))
        self._show_state()

    def _show_state(self) -> None:
        is_busy = self._worker is not None
        self.progress.setVisible(is_busy)
        self.source_field.setEnabled(not is_busy)
        self.look_button.setEnabled(not is_busy)
        self.fetch_button.setText("Stop" if is_busy else "Download" if self.collection is None else "Update")
        self.licence_button.setEnabled(not is_busy and self.collection is not None and bool(self.collection.licence_text))
        self.remove_button.setEnabled(not is_busy and self.collection is not None)

    # -- work ----------------------------------------------------------------------- #

    def _start(self, work: Callable[[OnlineWorker], object], done: Callable[[object], None]) -> None:
        worker = OnlineWorker(work, self)
        self._worker = worker

        def end(result: object, error: str) -> None:
            self._worker = None
            worker.wait()
            worker.deleteLater()
            self.status.setText(f"{error[0].upper()}{error[1:]}." if error else "")
            if result is not None:
                done(result)
            self._show_state()

        worker.progressed.connect(self.status.setText)
        worker.ended.connect(end)
        self._show_state()
        worker.start()

    def look_up(self) -> None:
        """Ask GitHub about the repository."""
        source = self._source()
        if source is not None and self._worker is None:
            self._start(lambda _worker: self.library.describe(source), self._on_described)

    def _on_described(self, result: object) -> None:
        assert isinstance(result, Description)
        self._description = result
        self._show_about()

    def fetch_or_stop(self) -> None:
        """Fetch the collection, or stop doing so."""
        if self._worker is not None:
            self._worker.requestInterruption()
            return
        source = self._source()
        if source is None:
            return

        def work(worker: OnlineWorker) -> object:
            told = self.library.describe(source)
            found = self.library.fetch(
                source, told.licence, lambda count: worker.progressed.emit(f"Downloading: {count / 1e6:.1f} MB"), worker.isInterruptionRequested
            )
            self._index.build(
                found.folder, lambda done, count: worker.progressed.emit(f"Reading: file {done} of {count}"), worker.isInterruptionRequested
            )
            return told, found

        self._start(work, self._on_fetched)

    def _on_fetched(self, result: object) -> None:
        assert isinstance(result, tuple)
        self._description, self.collection = result
        assert self.collection is not None
        address = self.collection.source.address
        self._settings.setValue("online", address)
        if self.source_field.findText(address) < 0:
            self.source_field.blockSignals(True)
            text = self.source_field.currentText()
            self.source_field.addItem(address)
            self.source_field.setCurrentText(text)
            self.source_field.blockSignals(False)
        self._show_about()
        self.status.setText("The models can be searched here, and in the library to the left.")
        self.search()

    def show_licence(self) -> None:
        """Show the licence in place of a model."""
        if self.collection is not None:
            self.list.setCurrentRow(-1)
            self.text_view.setPlainText(self.collection.licence_text)

    def remove(self) -> None:
        """Delete the collection from this computer, after asking."""
        here = self.collection
        question = "Remove the downloaded models from this computer? Circuits keep their copy of the models they use."
        if here is None or QMessageBox.question(self, "Remove Collection", question) != QMessageBox.StandardButton.Yes:
            return
        try:
            self.library.remove(here)
            here.folder.mkdir(parents=True, exist_ok=True)  # the index forgets what is gone from a folder
            self._index.build(here.folder)
            here.folder.rmdir()
            here.folder.parent.rmdir()
        except (OnlineError, LibraryError, OSError) as exc:
            self.status.setText(str(exc))
        self.collection = None
        self._show_source()

    # -- models ------------------------------------------------------------------------ #

    def search(self) -> None:
        """List the models of the collection that match."""
        self._timer.stop()
        self.list.clear()
        self.text_view.clear()
        self.place_button.setEnabled(False)
        text = self.search_field.text()
        if self.collection is None or not text.strip():
            return
        folder = self.collection.folder.resolve()
        try:
            found = [entry for entry in self._index.search(text, _MOST_SEARCHED) if entry.path.is_relative_to(folder)]
        except LibraryError as exc:
            self.status.setText(str(exc))
            return
        for entry in found[:_MOST_SHOWN]:
            item = QListWidgetItem(f"{entry.name}  ({'subcircuit' if entry.kind == 'SUBCKT' else entry.kind})  {entry.path.name}")
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setToolTip(_below(entry.path, folder))
            self.list.addItem(item)
        many = f"; the first {_MOST_SHOWN} are shown" if len(found) > _MOST_SHOWN else ""
        self.status.setText(f"{len(found)} models match{many}." if found else "No model has a name like that.")

    def _show_model(self, item: QListWidgetItem | None) -> None:
        self.place_button.setEnabled(False)
        if item is None:
            return
        entry = item.data(Qt.ItemDataRole.UserRole)
        try:
            found, _ = read_entry(entry)
        except LibraryError as exc:
            self.text_view.setPlainText(str(exc))
            return
        self.text_view.setPlainText(found.text)
        self.place_button.setEnabled(True)

    def _place(self) -> None:
        item = self.list.currentItem()
        if item is not None and self.place_button.isEnabled():
            self.entry = item.data(Qt.ItemDataRole.UserRole)
            self.accept()

    # -- closing --------------------------------------------------------------------------- #

    def _end_work(self) -> None:
        if self._worker is not None:
            self._worker.requestInterruption()
            self._worker.wait()

    def reject(self) -> None:
        self._end_work()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._end_work()
        super().closeEvent(event)


def _below(path: Path, folder: Path) -> str:
    return path.relative_to(folder).as_posix()
