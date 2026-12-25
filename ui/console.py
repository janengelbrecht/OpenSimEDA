"""The Python console: scripts of the project, their output, and a line to type at."""

from __future__ import annotations

import builtins
import hashlib
import keyword
import re
from collections import deque
from collections.abc import Mapping
from typing import Any

from PySide6.QtCore import QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeyEvent, QPainter, QPaintEvent, QResizeEvent, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from core.models import ModelError, Project
from core.script_examples import EXAMPLES
from ui.document import Document
from ui.items import make_font
from ui.script_process import ScriptProcess
from ui.theme import Theme

_INDENT = "    "
_MOST_LINES = 5000
_MOST_KNOWN = 200
_FIRST_NAME = "script"
_WELCOME = 'Type Python here, such as circuit.run()["V(out)"]. The variable "circuit" is the drawing in the window.'


class PythonHighlighter(QSyntaxHighlighter):
    """Colours Python code."""

    _TOKENS = re.compile(
        r"(?P<comment>#.*)"
        r"|(?P<string>[rbfRBF]{0,2}(?:'(?:\\.|[^'\\])*'?|\"(?:\\.|[^\"\\])*\"?))"
        r"|(?P<number>\b\d[\w.]*(?:(?<=[eE])[+-]\d+)?)"
        r"|(?P<word>[^\W\d]\w*)"
    )
    _QUOTES = ('"""', "'''")

    def __init__(self, editor: QPlainTextEdit, theme: Theme) -> None:
        super().__init__(editor.document())
        self._formats: dict[str, QTextCharFormat] = {}
        self.set_theme(theme)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        colors = {"comment": theme.comment, "string": theme.directive, "number": theme.reference, "keyword": theme.label,
                  "builtin": theme.symbol}  # fmt: skip
        for role, color in colors.items():
            style = QTextCharFormat()
            style.setForeground(QColor(color))
            if role == "keyword":
                style.setFontWeight(QFont.Weight.Bold)
            self._formats[role] = style
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        # The state of a block is the kind of long string that it ends in.
        start, inside = 0, self.previousBlockState()
        self.setCurrentBlockState(-1)
        while start < len(text):
            if inside < 0:
                found = self._TOKENS.search(text, start)
                if found is None:
                    return
                quote = next((q for q in self._QUOTES if text.startswith(q, found.end("string") - 2)), None)
                if found.lastgroup == "string" and quote is not None and found.group()[-2:] == quote[:2]:
                    begin, inside, after = found.start(), self._QUOTES.index(quote), found.end() + 1
                else:
                    self._color(found)
                    start = found.end()
                    continue
            else:
                begin, after = start, start
            end = text.find(self._QUOTES[inside], after)
            stop = len(text) if end < 0 else end + 3
            self.setFormat(begin, stop - begin, self._formats["string"])
            if end < 0:
                self.setCurrentBlockState(inside)
                return
            start, inside = stop, -1

        if inside >= 0:  # an empty line in a long string
            self.setCurrentBlockState(inside)

    def _color(self, found: re.Match[str]) -> None:
        role = found.lastgroup or ""
        if role == "word":
            word = found.group()
            role = "keyword" if keyword.iskeyword(word) else "builtin" if hasattr(builtins, word) or word == "circuit" else ""
        if role in self._formats:
            self.setFormat(found.start(), found.end() - found.start(), self._formats[role])


class _LineNumbers(QWidget):
    def __init__(self, editor: CodeEditor) -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.margin_width(), 0)

    def paintEvent(self, event: QPaintEvent) -> None:
        self._editor.paint_numbers(event.rect())


class CodeEditor(QPlainTextEdit):
    """A text field for code, with line numbers and indentation."""

    def __init__(self, theme: Theme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.setFont(make_font(9.5, mono=True))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setTabStopDistance(4 * self.fontMetrics().horizontalAdvance(" "))
        self._highlighter: PythonHighlighter | None = PythonHighlighter(self, theme)
        self._numbers = _LineNumbers(self)
        self.blockCountChanged.connect(lambda _count: self.setViewportMargins(self.margin_width(), 0, 0, 0))
        self.updateRequest.connect(self._scroll_numbers)
        self.setViewportMargins(self.margin_width(), 0, 0, 0)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self._theme = theme
        if self._highlighter is not None:
            self._highlighter.set_theme(theme)
        self._numbers.update()

    def set_python(self, is_python: bool) -> None:
        """Colour and indent as in Python, or leave the colours to another highlighter."""
        if is_python == (self._highlighter is not None):
            return
        if self._highlighter is not None:
            self._highlighter.setDocument(None)
            self._highlighter.deleteLater()
        self._highlighter = PythonHighlighter(self, self._theme) if is_python else None

    def _opens_block(self, text: str) -> bool:
        """Tell whether the next line should be indented."""
        text = text.rstrip()
        return text.endswith(":") if self._highlighter is not None else re.search(r"(\{|\bbegin)$", text) is not None

    def margin_width(self) -> int:
        """Return the width of the line numbers."""
        return 14 + self.fontMetrics().horizontalAdvance("9") * max(2, len(str(self.blockCount())))

    def _scroll_numbers(self, area: QRect, distance: int) -> None:
        if distance:
            self._numbers.scroll(0, distance)
        else:
            self._numbers.update(0, area.y(), self._numbers.width(), area.height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        area = self.contentsRect()
        self._numbers.setGeometry(area.left(), area.top(), self.margin_width(), area.height())

    def paint_numbers(self, area: QRect) -> None:
        """Draw the line numbers in a part of the margin."""
        painter = QPainter(self._numbers)
        painter.fillRect(area, self._theme.color("raised"))
        painter.setPen(self._theme.color("muted"))
        painter.setFont(self.font())
        block = self.firstVisibleBlock()
        top = self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
        while block.isValid() and top <= area.bottom():
            height = self.blockBoundingRect(block).height()
            box = QRect(0, round(top), self._numbers.width() - 6, round(height))
            painter.drawText(box, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(block.blockNumber() + 1))
            top += height
            block = block.next()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        cursor = self.textCursor()
        before = cursor.block().text()[: cursor.positionInBlock()]
        if event.key() == Qt.Key.Key_Tab and not cursor.hasSelection():
            cursor.insertText(_INDENT[len(before) % 4 :])
        elif event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            self._shift(event.key() == Qt.Key.Key_Tab)
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            indent = before[: len(before) - len(before.lstrip())]
            cursor.insertText(f"\n{indent}{_INDENT if self._opens_block(before) else ''}")
            self.ensureCursorVisible()
        elif event.key() == Qt.Key.Key_Backspace and before and not before.strip() and len(before) % 4 == 0 and not cursor.hasSelection():
            for _ in range(4):
                cursor.deletePreviousChar()
        else:
            super().keyPressEvent(event)

    def _shift(self, inwards: bool) -> None:
        """Indent the selected lines, or the opposite."""
        cursor = self.textCursor()
        document = self.document()
        first, last = document.findBlock(cursor.selectionStart()), document.findBlock(cursor.selectionEnd())
        numbers = range(first.blockNumber(), last.blockNumber() + 1)
        cursor.beginEditBlock()
        for number in numbers:
            block = document.findBlockByNumber(number)
            cursor.setPosition(block.position())
            if inwards:
                cursor.insertText(_INDENT)
            else:
                text = block.text()
                for _ in range(min(4, len(text) - len(text.lstrip(" ")))):
                    cursor.deleteChar()
        cursor.endEditBlock()


class _InputLine(QLineEdit):
    """A line to type at, which remembers what was typed before."""

    entered = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._past: list[str] = []
        self._place = 0
        self.returnPressed.connect(self._enter)

    def _enter(self) -> None:
        if self.isReadOnly() or not (text := self.text()).strip():
            return
        if text not in self._past[-1:]:
            self._past.append(text)
        self._place = len(self._past)
        self.clear()
        self.entered.emit(text)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        step = {Qt.Key.Key_Up: -1, Qt.Key.Key_Down: 1}.get(Qt.Key(event.key()), 0)
        if not step:
            super().keyPressEvent(event)
            return
        self._place = min(max(self._place + step, 0), len(self._past))
        self.setText(self._past[self._place] if self._place < len(self._past) else "")


class ConsolePanel(QWidget):
    """Edits and runs the scripts that are saved with the project.

    A script that came with a file runs only after the user has agreed, as it
    can do anything the user can. Scripts that ran here before are known.

    Signals:
        plotted: Numbers for the waveform viewer.
        message: A hint for the status bar.
    """

    plotted = Signal(dict)
    message = Signal(str)

    def __init__(
        self, document: Document, settings: QSettings, theme: Theme, process: ScriptProcess | None = None,
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self._document, self._settings, self._theme = document, settings, theme
        self.process = process or ScriptProcess()
        self.process.setParent(self)
        self._foreign: set[str] = set()  # names of scripts that came with the file
        self._sent: dict[str, Any] = {}  # the project as the script got it
        self._entries: deque[tuple[str, str]] = deque(maxlen=_MOST_LINES)
        self._shown = ""  # the name of the script in the editor
        self._has_typed = False
        self._create_widgets()
        self.process.output.connect(lambda text, is_error: self.write(text, "error" if is_error else "text"))
        self.process.plotted.connect(self.plotted)
        self.process.finished.connect(self._on_finished)
        document.replaced.connect(self._on_replaced)
        self._store_timer = QTimer(self)
        self._store_timer.setSingleShot(True)
        self._store_timer.setInterval(300)
        self._store_timer.timeout.connect(self.store)
        self.editor.textChanged.connect(self._on_typed)
        self._on_replaced()
        self.write(f"{_WELCOME}\n", "muted")
        self._show_state()

    def _create_widgets(self) -> None:
        self.script_field = QComboBox()
        self.script_field.setMinimumWidth(130)
        self.script_field.setToolTip("Scripts are saved with the project")
        self.script_field.currentTextChanged.connect(self._show_script)
        self.menu_button = QPushButton("Script")
        menu = QMenu(self.menu_button)
        menu.addAction("New\u2026", self.add_script)
        menu.addAction("Rename\u2026", self.rename_script)
        menu.addAction("Delete", self.delete_script)
        examples = menu.addMenu("New from Example")
        for title in EXAMPLES:
            examples.addAction(title, lambda title=title: self.add_example(title))  # type: ignore[misc]
        self.menu_button.setMenu(menu)
        self.run_button = QPushButton("\u25b6 Run Script")
        self.run_button.setToolTip("Run the script on this page (Ctrl+Return)")
        self.run_button.setShortcut("Ctrl+Return")
        self.run_button.clicked.connect(lambda: self.run_script())
        self.stop_button = QPushButton("Stop")
        self.stop_button.setToolTip("Stop the script. Names it has defined are lost.")
        self.stop_button.clicked.connect(self.process.stop)
        self.clear_button = QPushButton("Clear")
        self.clear_button.setToolTip("Clear the output")
        self.clear_button.clicked.connect(self.clear_output)
        bar = QHBoxLayout()
        bar.setContentsMargins(6, 6, 6, 4)
        bar.addWidget(self.script_field)
        bar.addWidget(self.menu_button)
        bar.addWidget(self.run_button)
        bar.addWidget(self.stop_button)
        bar.addStretch(1)
        bar.addWidget(self.clear_button)
        self.editor = CodeEditor(self._theme)
        self.editor.setPlaceholderText("Write a script, or choose Script \u203a New from Example")
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(make_font(9, mono=True))
        self.output.setMaximumBlockCount(_MOST_LINES)
        self.input = _InputLine()
        self.input.setFont(make_font(9.5, mono=True))
        self.input.setPlaceholderText(">>>")
        self.input.entered.connect(self.run_line)
        right = QWidget()
        column = QVBoxLayout(right)
        column.setContentsMargins(0, 0, 6, 6)
        column.addWidget(self.output, 1)
        column.addWidget(self.input)
        splitter = QSplitter()
        splitter.addWidget(self.editor)
        splitter.addWidget(right)
        splitter.setSizes([500, 500])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(bar)
        layout.addWidget(splitter, 1)

    def set_theme(self, theme: Theme) -> None:
        """Change the colours."""
        self._theme = theme
        self.editor.set_theme(theme)
        self.output.clear()
        for text, role in self._entries:
            self._append(text, role)

    # -- scripts ------------------------------------------------------------------- #

    @property
    def script(self) -> str:
        """The name of the script on display; empty if there is none."""
        return self.script_field.currentText()

    def _on_replaced(self) -> None:
        self._has_typed = False
        self._foreign = set(self._document.project.scripts)
        self._fill(next(iter(self._document.project.scripts), ""))

    def _fill(self, chosen: str) -> None:
        self.script_field.blockSignals(True)
        self.script_field.clear()
        self.script_field.addItems(list(self._document.project.scripts))
        self.script_field.setCurrentText(chosen)
        self.script_field.blockSignals(False)
        self._show_script(self.script)

    def _show_script(self, name: str) -> None:
        self.store()
        self.editor.blockSignals(True)
        self.editor.setPlainText(self._document.project.scripts.get(name, ""))
        self.editor.blockSignals(False)
        self._shown, self._has_typed = name, False

    def _on_typed(self) -> None:
        self._has_typed = True
        self._store_timer.start()

    def store(self) -> None:
        """Write the text in the editor to the project."""
        self._store_timer.stop()
        if not self._has_typed:
            return
        self._has_typed = False
        text, scripts = self.editor.toPlainText(), self._document.project.scripts
        if self._shown in scripts:
            self._document.set_script(self._shown, text)
        elif text.strip() and not self._shown:
            self._shown = self._free_name(_FIRST_NAME)
            self._document.set_script(self._shown, text)
            self.script_field.blockSignals(True)
            self.script_field.addItem(self._shown)
            self.script_field.setCurrentText(self._shown)
            self.script_field.blockSignals(False)

    def _free_name(self, wanted: str) -> str:
        scripts, name, number = self._document.project.scripts, wanted, 2
        while name in scripts:
            name, number = f"{wanted} {number}", number + 1
        return name

    def _add(self, name: str, text: str) -> None:
        self.store()
        name = self._free_name(name)
        self._document.set_script(name, text)
        self._fill(name)
        self.editor.setFocus()

    def add_script(self) -> None:
        """Ask for a name and start an empty script."""
        name, accepted = QInputDialog.getText(self, "New Script", "Name", text=self._free_name(_FIRST_NAME))
        if accepted and name.strip():
            self._add(name.strip(), "")

    def add_example(self, title: str) -> None:
        """Start a script from an example."""
        self._add(title, EXAMPLES[title])

    def rename_script(self) -> None:
        """Ask for another name of the script on display."""
        self.store()
        old = self.script
        if not old:
            return
        name, accepted = QInputDialog.getText(self, "Rename Script", "Name", text=old)
        name = name.strip()
        if accepted and name and name != old:
            name = self._free_name(name)
            text = self._document.project.scripts[old]
            self._document.set_script(old, None)
            self._document.set_script(name, text)
            if old in self._foreign:
                self._foreign.add(name)
            self._fill(name)

    def delete_script(self) -> None:
        """Remove the script on display, after asking."""
        self.store()
        name = self.script
        question = f"Delete the script {name}? This cannot be undone."
        if name and QMessageBox.question(self, "Delete Script", question) == QMessageBox.StandardButton.Yes:
            self._document.set_script(name, None)
            self._foreign.discard(name)
            self._fill(next(iter(self._document.project.scripts), ""))

    # -- running --------------------------------------------------------------------- #

    def _known(self) -> list[str]:
        return [item for item in str(self._settings.value("scripts", "")).split(",") if item]

    def _may_run(self, name: str, text: str) -> bool:
        """Ask before a script from a file runs for the first time."""
        mark = hashlib.sha256(text.encode()).hexdigest()
        known = self._known()
        if name in self._foreign and mark not in known:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Run Script")
            box.setText(f"The script {name} came with the file.")
            box.setInformativeText(
                "A script can read, change and delete your files, just as a program can. "
                "Run it only if you trust where the file is from, or have read the script."
            )
            run = box.addButton("Run Script", QMessageBox.ButtonRole.AcceptRole)
            box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
            box.exec()
            if box.clickedButton() is not run:
                return False
        if mark not in known:
            self._settings.setValue("scripts", ",".join([*known, mark][-_MOST_KNOWN:]))
        return True

    def run_script(self) -> bool:
        """Run the script on display; returns whether it was started."""
        self.store()
        text, name = self.editor.toPlainText(), self._shown
        if not text.strip():
            self.message.emit("There is no script to run. Write one first.")
            return False
        if self.process.is_busy or not self._may_run(name, text):
            return False
        self.write(f"\u25b6 {name}\n", "accent")
        self._start(text, name)
        return True

    def run_line(self, text: str) -> None:
        """Run what was typed in the line below the output."""
        if not self.process.is_busy:
            self.write(f">>> {text}\n", "accent")
            self._start(text, "input")

    def _start(self, code: str, name: str) -> None:
        self._sent = self._document.project.to_dict()
        self.process.start(self._document.project, {"action": "run", "code": code, "name": name})
        self._show_state()

    def _on_finished(self, error: str, project: Mapping[str, Any] | None) -> None:
        if error:
            self.write(f"{error}\n", "error")
        self._show_state()
        sent, self._sent = self._sent, {}
        if project is None or project["sheets"] == sent["sheets"]:
            return
        if self._document.project.to_dict()["sheets"] != sent["sheets"]:
            self.write("The drawing was edited in the meantime, so the changes of the script were not made.\n", "error")
            return
        try:
            self._document.take_over(Project.from_dict(project), "Run script")
        except ModelError as exc:
            self.write(f"The changes of the script could not be made: {exc}\n", "error")
            return
        self.message.emit("The script has changed the circuit. Undo with Ctrl+Z.")

    def _show_state(self) -> None:
        is_busy = self.process.is_busy
        self.run_button.setEnabled(not is_busy)
        self.stop_button.setEnabled(is_busy)
        self.input.setReadOnly(is_busy)
        self.input.setPlaceholderText("Running\u2026" if is_busy else ">>>")

    # -- output ------------------------------------------------------------------------ #

    def write(self, text: str, role: str = "text") -> None:
        """Add text to the output, in the colour of a role of the theme."""
        self._entries.append((text, role))
        self._append(text, role)

    def _append(self, text: str, role: str) -> None:
        cursor = self.output.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        style = QTextCharFormat()
        style.setForeground(self._theme.color(role))
        cursor.insertText(text, style)
        bar = self.output.verticalScrollBar()
        bar.setValue(bar.maximum())

    def clear_output(self) -> None:
        """Remove all output."""
        self._entries.clear()
        self.output.clear()
