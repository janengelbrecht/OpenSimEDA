"""A text field for SPICE, with colours and suggestions, also used on the sheet itself."""

from __future__ import annotations

import re
from collections.abc import Callable

from PySide6.QtCore import QPoint, QRect, QStringListModel, Qt, Signal
from PySide6.QtGui import QColor, QFocusEvent, QFont, QFontMetrics, QKeyEvent, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import QAbstractItemView, QCompleter, QFrame, QPlainTextEdit, QWidget

from core.completion import Names, TextRole, complete
from ui.theme import Theme


class SpiceHighlighter(QSyntaxHighlighter):
    """Colours directives, numbers, expressions and comments."""

    _TOKENS = re.compile(
        r"(?P<comment>^\s*\*.*|;.*)"
        r"|(?P<card>^\s*\.\w+|^\s*\+)"
        r"|(?P<string>\"[^\"]*\"?|\{[^}]*\}?)"
        r"|(?P<number>(?<![\w.])[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?[a-z]*)"
        r"|(?P<name>[A-Za-z_]\w*(?=\s*=)|[A-Za-z_]\w*(?=\())",
        re.IGNORECASE,
    )

    def __init__(self, document: QTextDocument, theme: Theme) -> None:
        super().__init__(document)
        self._formats: dict[str, QTextCharFormat] = {}
        colors = {"comment": theme.comment, "card": theme.directive, "string": theme.label, "number": theme.reference,
                  "name": theme.symbol}  # fmt: skip
        for role, color in colors.items():
            style = QTextCharFormat()
            style.setForeground(QColor(color))
            if role == "card":
                style.setFontWeight(QFont.Weight.Bold)
            self._formats[role] = style

    def highlightBlock(self, text: str) -> None:
        for found in self._TOKENS.finditer(text):
            if found.lastgroup is not None:
                self.setFormat(found.start(), found.end() - found.start(), self._formats[found.lastgroup])


class SpiceEdit(QPlainTextEdit):
    """A text field that suggests how to go on.

    Tab takes the first suggestion or the chosen one, and Ctrl+Space asks for
    suggestions. Enter takes a suggestion only if one was chosen with the arrows.
    """

    def __init__(self, theme: Theme, names: Names, role: TextRole, prefix: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.role = role
        self._names, self._prefix = names, prefix
        self._length = 0  # of what a suggestion replaces
        self._highlighter = SpiceHighlighter(self.document(), theme) if role in (TextRole.DIRECTIVE, TextRole.VALUE) else None
        self._words = QStringListModel(self)
        self.completer = QCompleter(self._words, self)
        self.completer.setWidget(self)
        self.completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        self.completer.activated.connect(self.insert)

    @property
    def popup(self) -> QAbstractItemView:
        """The list of suggestions."""
        view = self.completer.popup()
        assert view is not None  # there is one in this mode
        return view

    @property
    def suggestions(self) -> list[str]:
        """What is suggested now."""
        return self._words.stringList() if self.popup.isVisible() else []

    def suggest(self, is_asked: bool = False) -> None:
        """Show the suggestions for the text before the cursor, if there are any."""
        cursor = self.textCursor()
        length, words = complete(self.toPlainText()[: cursor.position()], self.role, self._names, self._prefix)
        if not words or not (length or is_asked):
            self.popup.hide()
            return
        self._length = length
        self._words.setStringList(words[:100])
        popup = self.popup
        popup.setCurrentIndex(self._words.index(-1, 0))
        width = max(QFontMetrics(popup.font()).horizontalAdvance(word) for word in words[:100]) + 40
        self.completer.complete(QRect(self.cursorRect().topLeft(), self.cursorRect().size()).adjusted(0, 0, width, 4))

    def insert(self, word: str) -> None:
        """Put a suggestion in place of what was typed of it."""
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.KeepAnchor, self._length)
        cursor.insertText(word + (" " if word.startswith(".") else ""))
        self.popup.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        popup, key = self.popup, event.key()
        control = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if key == Qt.Key.Key_Space and control:
            self.suggest(is_asked=True)
            return
        if popup.isVisible():
            chosen = popup.currentIndex()
            if key == Qt.Key.Key_Tab or (key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and chosen.isValid()):
                self.insert(self._words.stringList()[max(0, chosen.row())])
                return
            if key == Qt.Key.Key_Escape:
                popup.hide()
                return
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                event.ignore()  # moves in the list
                return
        super().keyPressEvent(event)
        if event.text().isprintable() and event.text() or key == Qt.Key.Key_Backspace:
            self.suggest()
        else:
            popup.hide()


class SheetEditor(SpiceEdit):
    """Edits a text where it stands on the sheet.

    Enter or a click elsewhere takes the text over; Esc leaves it as it was.
    Directives and comments may have several lines, with Shift+Enter.

    Signals:
        finished: The editor is done and can be removed.
    """

    finished = Signal()

    def __init__(
        self, text: str, theme: Theme, names: Names, role: TextRole, prefix: str, font: QFont, accept: Callable[[str], None],
        parent: QWidget,
    ) -> None:  # fmt: skip
        super().__init__(theme, names, role, prefix, parent)
        self._old, self._accept, self._is_done = text, accept, False
        self.has_lines = role in (TextRole.DIRECTIVE, TextRole.PLAIN)
        self.setFont(font)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(3)
        self.setStyleSheet(
            f"QPlainTextEdit {{ background: {theme.raised}; color: {theme.text}; border: 1px solid {theme.accent}; padding: 0; }}"
        )
        self.setPlainText(text)
        self.selectAll()
        self.textChanged.connect(self._fit)
        self._fit()

    def _fit(self) -> None:
        metrics = QFontMetrics(self.font())
        lines = self.toPlainText().split("\n")
        width = max(metrics.horizontalAdvance(line) for line in lines) + metrics.averageCharWidth() * 3 + 10
        self.resize(max(width, 60), metrics.lineSpacing() * len(lines) + 10)
        self.place(self.pos())

    def place(self, at: QPoint) -> None:
        """Move the editor to a place, or as near as it can be seen whole."""
        parent = self.parentWidget()
        room = parent.rect() if parent is not None else self.rect()
        self.move(max(0, min(at.x(), room.width() - self.width())), max(0, min(at.y(), room.height() - self.height())))

    def finish(self, takes_over: bool) -> None:
        """Close the editor, with or without taking over the text."""
        if self._is_done:
            return
        self._is_done = True
        self.popup.hide()
        text = self.toPlainText().strip()
        if takes_over and text != self._old.strip():
            self._accept(text)
        self.finished.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        popup, shift = self.popup, bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        is_enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if event.key() == Qt.Key.Key_Escape and not popup.isVisible():
            self.finish(takes_over=False)
        elif is_enter and not (shift and self.has_lines) and not (popup.isVisible() and popup.currentIndex().isValid()):
            self.finish(takes_over=True)
        elif event.key() == Qt.Key.Key_Tab and not popup.isVisible():
            self.finish(takes_over=True)
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        if event.reason() not in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
            self.finish(takes_over=True)