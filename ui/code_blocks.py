"""The editor of code blocks, and the question before code from a file may run."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QFont, QSyntaxHighlighter, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.code.blocks import (
    LANGUAGE,
    LANGUAGES,
    SOURCE,
    CodeError,
    Interface,
    interface,
    is_code,
    make_component,
    settings as block_settings,
    source_of,
)
from core.code.compilers import CodeMessage, CompileError, missing_compiler
from core.code.examples import TEMPLATES
from core.code.runtime import check
from core.code.security import Finding, approve, digest, findings, is_approved
from core.models import Component
from ui.console import CodeEditor
from ui.items import make_font
from ui.model_dialogs import PinPreview
from ui.theme import Theme

_MOST_KNOWN = 500

_C_WORDS = (
    "auto bool break case char class const continue default do double else enum extern false float for if inline int long namespace"
    " new nullptr private protected public return short signed sizeof static struct switch template this true typedef union unsigned"
    " using virtual void volatile while"
)
_VERILOG_WORDS = (
    "always always_comb always_ff assign begin case casez default else end endcase endfunction endgenerate endmodule endtask for forever"
    " function generate genvar if initial inout input integer localparam logic module negedge or output parameter posedge real reg"
    " repeat signed task wait while wire"
)
_VERILOG_A_WORDS = (
    "analog begin branch case default discipline electrical else end endcase endfunction endmodule exclude for from function ground if"
    " inf inout input integer module output parameter real string while"
)
_WORDS = {"c": _C_WORDS, "cpp": _C_WORDS, "verilog": _VERILOG_WORDS, "veriloga": _VERILOG_A_WORDS}
_OWN_WORDS = frozenset("PARAM message max_step step fabs fmin fmax sin cos exp log sqrt pow V I ddt idt limexp ln".split())


class CodeHighlighter(QSyntaxHighlighter):
    """Colours C, C++, Verilog and Verilog-A."""

    _TOKENS = re.compile(
        r"(?P<comment>//.*)|(?P<open>/\*)|(?P<string>\"(?:\\.|[^\"\\])*\"?)"
        r"|(?P<number>\d*'[sS]?[bodhBODH][\w?]+|\b\d[\w.]*(?:(?<=[eE])[+-]\d+)?)|(?P<directive>[`#$][A-Za-z_]\w*)|(?P<word>[A-Za-z_]\w*)"
    )

    def __init__(self, editor: QPlainTextEdit, theme: Theme, language: str) -> None:
        super().__init__(editor.document())
        self._words = frozenset(_WORDS[language].split())
        self._formats: dict[str, QTextCharFormat] = {}
        self.set_theme(theme)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        colors = {"comment": theme.comment, "string": theme.directive, "number": theme.reference, "keyword": theme.label,
                  "own": theme.symbol, "directive": theme.symbol}  # fmt: skip
        for role, color in colors.items():
            style = QTextCharFormat()
            style.setForeground(QColor(color))
            if role == "keyword":
                style.setFontWeight(QFont.Weight.Bold)
            self._formats[role] = style
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        # State 1 is a line that ends inside a comment.
        place = 0
        inside = self.previousBlockState() == 1
        self.setCurrentBlockState(0)
        while place < len(text) or inside:
            if inside:
                end = text.find("*/", place)
                stop = len(text) if end < 0 else end + 2
                self.setFormat(place, stop - place, self._formats["comment"])
                if end < 0:
                    self.setCurrentBlockState(1)
                    return
                place, inside = stop, False
                continue
            match = self._TOKENS.search(text, place)
            if match is None:
                return
            role = match.lastgroup or ""
            if role == "open":
                self.setFormat(match.start(), 2, self._formats["comment"])
                place, inside = match.end(), True
                continue
            if role == "word":
                role = "keyword" if match.group() in self._words else "own" if match.group() in _OWN_WORDS else ""
            if role:
                self.setFormat(match.start(), match.end() - match.start(), self._formats[role])
            place = match.end()


class CheckWorker(QThread):
    """Compiles a source in the background, to find its mistakes.

    Signals:
        ended: A list of :class:`CodeMessage`; empty if all is well.
    """

    ended = Signal(list)

    def __init__(self, language: str, source: str, parameters: dict[str, str]) -> None:
        super().__init__()
        self._language, self._source, self._parameters = language, source, parameters

    def run(self) -> None:
        try:
            check(self._language, self._source, parameters=self._parameters)
        except CompileError as exc:
            self.ended.emit(list(exc.messages))
        except CodeError as exc:
            self.ended.emit([CodeMessage(exc.line, str(exc))])
        except Exception as exc:  # whatever it is, the user should see it here
            self.ended.emit([CodeMessage(0, f"{type(exc).__name__}: {exc}")])
        else:
            self.ended.emit([])


_unfinished: set[CheckWorker] = set()  # of dialogs that were closed


class CodeDialog(QDialog):
    """Edits a code block.

    The pins are drawn as the source is written. :attr:`component` is the block
    when the dialog has been accepted.

    Args:
        part: The block to change; a new one if omitted.
    """

    def __init__(self, theme: Theme, part: Component | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Code Block")
        self.resize(1040, 680)
        self._theme, self._part = theme, part
        language, source = source_of(part) if part is not None else ("python", next(iter(TEMPLATES["python"].values())))
        # What the user writes here may run. A block from a file may not, until it is changed or approved.
        self._foreign = source if part is not None and not is_approved(digest(language, source)) else None
        self.component: Component | None = None
        self.found: Interface | None = None
        self._worker: CheckWorker | None = None
        self._highlighter: CodeHighlighter | None = None
        self._create_widgets()
        self.name_field.setText(part.symbol.name if part is not None else "BLOCK")
        self.language_field.setCurrentIndex(self.language_field.findData(language))
        self._show_language()
        self.editor.setPlainText(source)
        self._last_template = source if part is None else ""
        self.language_field.currentIndexChanged.connect(lambda _index: self._on_language())
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(350)
        self._timer.timeout.connect(self.read)
        self.editor.textChanged.connect(self._timer.start)
        self.name_field.textChanged.connect(lambda _text: self._timer.start())
        self.read()

    def _create_widgets(self) -> None:
        self.name_field = QLineEdit()
        self.language_field = QComboBox()
        for key, title in LANGUAGES.items():
            self.language_field.addItem(title, key)
        self.template_button = QPushButton("Start from Example")
        self.template_menu = QMenu(self.template_button)
        self.template_menu.aboutToShow.connect(self._fill_templates)
        self.template_button.setMenu(self.template_menu)
        self.check_button = QPushButton("Check Code")
        self.check_button.setToolTip("Compile the code to find its mistakes")
        self.check_button.clicked.connect(self.check)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Name"))
        bar.addWidget(self.name_field)
        bar.addWidget(QLabel("Language"))
        bar.addWidget(self.language_field)
        bar.addWidget(self.template_button)
        bar.addStretch(1)
        bar.addWidget(self.check_button)
        self.editor = CodeEditor(self._theme)
        self.preview = PinPreview(self._theme)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.messages = QListWidget()
        self.messages.setFont(make_font(9))
        self.messages.setWordWrap(True)
        self.messages.setToolTip("Double-click to go to the line")
        self.messages.itemActivated.connect(self._go_to)
        self.messages.itemClicked.connect(self._go_to)
        side = QWidget()
        column = QVBoxLayout(side)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.preview, 3)
        form = QFormLayout()
        form.addRow(self.summary)
        column.addLayout(form, 1)
        across = QSplitter()
        across.addWidget(self.editor)
        across.addWidget(side)
        across.setSizes([700, 320])
        down = QSplitter(Qt.Orientation.Vertical)
        down.addWidget(across)
        down.addWidget(self.messages)
        down.setSizes([520, 110])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept.setText("Place" if self._part is None else "OK")
        self._accept.setAutoDefault(False)
        self.check_button.setAutoDefault(False)
        self.template_button.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(down, 1)
        layout.addWidget(buttons)

    # -- contents ------------------------------------------------------------------ #

    @property
    def language(self) -> str:
        """The key of the chosen language."""
        return str(self.language_field.currentData())

    @property
    def source(self) -> str:
        """The text in the editor."""
        return self.editor.toPlainText()

    @property
    def is_foreign(self) -> bool:
        """Whether this is code from a file that has not been approved, and is unchanged."""
        return self._foreign is not None and self.source == self._foreign

    def _fill_templates(self) -> None:
        self.template_menu.clear()
        for title, text in TEMPLATES[self.language].items():
            self.template_menu.addAction(title, lambda text=text: self.use_template(text))  # type: ignore[misc]

    def use_template(self, text: str) -> None:
        """Put an example in the editor. What was there can be brought back with Ctrl+Z."""
        cursor = QTextCursor(self.editor.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.insertText(text)
        self._last_template = text
        self.read()

    def _on_language(self) -> None:
        self._show_language()
        if not self.source.strip() or self.source == self._last_template:
            self.use_template(next(iter(TEMPLATES[self.language].values())))
        self.read()

    def _show_language(self) -> None:
        if self._highlighter is not None:
            self._highlighter.setDocument(None)
            self._highlighter.deleteLater()
            self._highlighter = None
        self.editor.set_python(self.language == "python")
        if self.language != "python":
            self._highlighter = CodeHighlighter(self.editor, self._theme, self.language)

    def read(self) -> None:
        """Find the pins in the source, and draw them."""
        self._timer.stop()
        try:
            self.found = interface(self.language, self.source)
            made = make_component(self.name_field.text().strip() or "BLOCK", self.language, self.source)
        except (CodeError, ValueError) as exc:
            self.found = None
            self.show_messages([CodeMessage(getattr(exc, "line", 0), str(exc))])
            self._accept.setEnabled(False)
            return
        self.preview.show_symbol(made.symbol, {})
        names = ", ".join(f"{name} = {value}" for name, value in block_settings(self.language, self.found).items())
        digital = ", ".join(port.name for port in self.found.ports if port.is_digital)
        self.summary.setText(
            f"Parameters: {names or 'none'}.\nLogic pins: {digital or 'none'}.\n"
            "The parameters are set under Properties when the block has been placed."
        )
        missing = missing_compiler(self.language)
        self.show_messages([CodeMessage(0, missing, False)] if missing else [])
        self._accept.setEnabled(bool(self.name_field.text().strip()))

    # -- mistakes --------------------------------------------------------------------- #

    def show_messages(self, messages: Iterable[CodeMessage], all_well: str = "") -> None:
        """List messages, and mark their lines."""
        self.messages.clear()
        marks = []
        for item in messages:
            place = f"Line {item.line}: " if item.line else ""
            entry = QListWidgetItem(f"{place}{item.text[:1].upper()}{item.text[1:]}")
            entry.setData(Qt.ItemDataRole.UserRole, item.line)
            entry.setForeground(self._theme.color("error" if item.is_error else "text"))
            self.messages.addItem(entry)
            block = self.editor.document().findBlockByNumber(item.line - 1)
            if item.line and block.isValid():
                mark = QTextEdit.ExtraSelection()
                color = QColor(self._theme.error)
                color.setAlpha(60)
                mark.format.setBackground(color)
                mark.format.setProperty(QTextCharFormat.Property.FullWidthSelection, True)
                mark.cursor = QTextCursor(block)
                marks.append(mark)
        self.editor.setExtraSelections(marks)
        if all_well and not self.messages.count():
            self.messages.addItem(all_well)

    def _go_to(self, item: QListWidgetItem) -> None:
        line = int(item.data(Qt.ItemDataRole.UserRole) or 0)
        block = self.editor.document().findBlockByNumber(line - 1)
        if line and block.isValid():
            self.editor.setTextCursor(QTextCursor(block))
            self.editor.setFocus()

    def check(self) -> None:
        """Compile the source in the background, and show what is wrong."""
        self.read()
        if self.found is None or self._worker is not None:
            return
        if not self.is_foreign:
            approve([digest(self.language, self.source)])
        self.check_button.setEnabled(False)
        self.messages.clear()
        self.messages.addItem("Compiling\u2026 The first time, this can take several minutes.")
        parameters = {} if self.language == "veriloga" else dict(self.found.parameters)
        self._worker = CheckWorker(self.language, self.source, parameters)
        self._worker.ended.connect(self._on_checked)
        self._worker.start()

    def _on_checked(self, messages: list[CodeMessage]) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self.check_button.setEnabled(True)
        self.show_messages(messages, "No mistakes were found.")

    def _let_go(self) -> None:
        """Leave a compiler that is still at work to finish by itself."""
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.ended.disconnect(self._on_checked)
            _unfinished.add(worker)
            worker.finished.connect(lambda: _unfinished.discard(worker))

    def closeEvent(self, event: QCloseEvent) -> None:
        self._let_go()
        super().closeEvent(event)

    def reject(self) -> None:
        self._let_go()
        super().reject()

    def accept(self) -> None:
        self.read()
        if self.found is None:
            return
        old = self._part
        try:
            made = make_component(self.name_field.text().strip(), self.language, self.source, old.params if old is not None else None)
        except (CodeError, ValueError) as exc:
            self.show_messages([CodeMessage(getattr(exc, "line", 0), str(exc))])
            return
        if not self.is_foreign:
            approve([digest(self.language, self.source)])
        self._let_go()
        self.component = made
        super().accept()


def wait_for_checks() -> None:
    """Wait for compilers that are still at work, as Python may not end before them."""
    for worker in list(_unfinished):
        worker.wait()


def update_block(part: Component, new: Component) -> None:
    """Give a placed block its new code. The drawing stays if it still fits."""
    old_pins = {pin.name.casefold() for pin in part.symbol.pins}
    ports = {port.name.casefold() for port in interface(*source_of(new)).ports}
    same = {pin.name: pin.number for pin in part.symbol.pins} == {pin.name: pin.number for pin in new.symbol.pins}
    if new.symbol.name != part.symbol.name or not (same or ports <= old_pins and "com" in old_pins):
        part.symbol = new.symbol
    if source_of(part)[0] != source_of(new)[0]:
        part.value = new.value
    part.params = dict(new.params)
    part.attributes |= {LANGUAGE: new.attributes[LANGUAGE], SOURCE: new.attributes[SOURCE]}


# --------------------------------------------------------------------------- #
# Approval
# --------------------------------------------------------------------------- #


class CodeGuard(QObject):
    """Asks before code that came with a file is compiled or run.

    What has been approved once is remembered by its contents, so it is asked
    about again if it changes outside this program.
    """

    def __init__(self, app_settings: QSettings, parent: QWidget) -> None:
        super().__init__(parent)
        self._settings, self._window = app_settings, parent
        self._stored = [item for item in str(app_settings.value("code", "")).split(",") if item]
        approve(self._stored)

    def may_run(self, deck: Sequence[str]) -> bool:
        """Return whether all code in a deck may run, asking the user if needed."""
        found = findings(deck)
        waiting = [item for item in found if not is_approved(item.mark)]
        if waiting and not self._ask(waiting):
            return False
        approve(item.mark for item in waiting)
        # What the user has written here is known when the file is opened again.
        if new := [item.mark for item in found if item.mark not in self._stored]:
            self._stored = [*self._stored, *new][-_MOST_KNOWN:]
            self._settings.setValue("code", ",".join(self._stored))
        return True

    def _ask(self, waiting: Sequence[Finding]) -> bool:
        box = QMessageBox(self._window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Run Code")
        box.setText("This circuit contains program code that has not run here before.")
        names = "\n".join(item.title for item in waiting[:12]) + ("\n\u2026" if len(waiting) > 12 else "")
        box.setInformativeText(
            f"{names}\n\nSuch code can read, change and delete your files, just as a program can. "
            "Run it only if you trust where the file is from, or have read the code."
        )
        box.setDetailedText("\n\n".join(f"===== {item.title} =====\n{item.text}" for item in waiting))
        run = box.addButton("Run Code", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.exec()
        return box.clickedButton() is run
