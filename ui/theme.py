"""Dark and light themes: canvas colours and the application style sheet."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication


@dataclass(frozen=True)
class Theme:
    """All colours of the application, as ``#rrggbb``."""

    name: str
    # Widgets
    window: str
    panel: str
    raised: str
    border: str
    text: str
    muted: str
    accent: str
    accent_text: str
    error: str
    # Schematic
    canvas: str
    grid: str
    wire: str
    symbol: str
    symbol_fill: str
    reference: str
    value: str
    label: str
    directive: str
    comment: str
    open_pin: str
    selection: str
    # Traces, in a fixed order that keeps neighbours apart for colour-blind users too
    series: tuple[str, ...]

    def color(self, role: str) -> QColor:
        """Return a colour by field name."""
        return _color(getattr(self, role))


@lru_cache(maxsize=None)
def _color(value: str) -> QColor:
    return QColor(value)


DARK = Theme(
    name="dark",
    window="#1e2227",
    panel="#23282e",
    raised="#2d333b",
    border="#3a424c",
    text="#d7dde4",
    muted="#8b96a3",
    accent="#3d8bfd",
    accent_text="#ffffff",
    error="#ff7b72",
    canvas="#14171b",
    grid="#343c46",
    wire="#4fc3a1",
    symbol="#7db4ff",
    symbol_fill="#1c2733",
    reference="#e6c07b",
    value="#d7dde4",
    label="#f28fb1",
    directive="#9ecb6b",
    comment="#8b96a3",
    open_pin="#ff7b72",
    selection="#ffb454",
    series=("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"),
)

LIGHT = Theme(
    name="light",
    window="#eceff3",
    panel="#ffffff",
    raised="#f4f6f8",
    border="#c5ccd5",
    text="#1f2730",
    muted="#66717e",
    accent="#0b63ce",
    accent_text="#ffffff",
    error="#b3261e",
    canvas="#ffffff",
    grid="#c3cad3",
    wire="#b3261e",
    symbol="#1238a8",
    symbol_fill="#fffbe6",
    reference="#1f2730",
    value="#1f2730",
    label="#7a1fa2",
    directive="#0a5c36",
    comment="#66717e",
    open_pin="#d9480f",
    selection="#e07b00",
    series=("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"),
)

THEMES = {theme.name: theme for theme in (DARK, LIGHT)}

_RESOURCES = Path(__file__).resolve().parent / "resources"
_STYLE = Template(
    """
QWidget { background: $window; color: $text; font-size: 9pt; }
QMainWindow::separator { background: $border; width: 4px; height: 4px; }
QMainWindow::separator:hover { background: $accent; }
QMenuBar, QStatusBar { background: $panel; }
QMenuBar { border-bottom: 1px solid $border; }
QMenuBar::item { padding: 5px 10px; background: transparent; }
QMenuBar::item:selected, QMenu::item:selected { background: $accent; color: $accent_text; }
QMenu { background: $panel; border: 1px solid $border; padding: 4px; }
QMenu::item { padding: 5px 28px 5px 24px; border-radius: 3px; }
QMenu::item:disabled { color: $muted; }
QMenu::separator { height: 1px; background: $border; margin: 4px 8px; }
QStatusBar { border-top: 1px solid $border; }
QStatusBar::item { border: none; }
QStatusBar QLabel { background: transparent; padding: 0 8px; }
QToolBar { background: $panel; border: none; border-bottom: 1px solid $border; spacing: 2px; padding: 3px; }
QToolBar QLabel { background: transparent; color: $muted; padding: 0 4px 0 8px; }
QToolBar::separator { width: 1px; background: $border; margin: 4px 6px; }
QToolButton { background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 4px 8px; }
QToolButton:hover { background: $raised; border-color: $border; }
QToolButton:pressed, QToolButton:checked { background: $accent; color: $accent_text; }
QToolButton:disabled { color: $muted; }
QDockWidget { titlebar-close-icon: none; font-weight: 600; }
QDockWidget::title { background: $raised; padding: 6px 8px; border-bottom: 1px solid $border; }
QTreeView, QTableView, QListView, QPlainTextEdit {
    background: $panel; alternate-background-color: $raised; border: none;
    selection-background-color: $accent; selection-color: $accent_text; gridline-color: $border;
}
QTreeView::item, QListView::item { padding: 3px 2px; }
QTreeView::item:hover, QListView::item:hover { background: $raised; }
QTreeView::item:selected, QListView::item:selected { background: $accent; color: $accent_text; }
QHeaderView::section { background: $raised; color: $muted; border: none; border-bottom: 1px solid $border; padding: 5px; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit {
    background: $panel; border: 1px solid $border; border-radius: 4px; padding: 4px 6px;
    selection-background-color: $accent; selection-color: $accent_text;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTextEdit:focus { border-color: $accent; }
QTableView QLineEdit { border-radius: 0; padding: 0 2px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url("$resources/arrow.svg"); width: 10px; height: 10px; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid $muted; border-radius: 3px; background: $panel; }
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url("$resources/check.svg"); }
#propertiesPage, #propertiesPage QLabel, #propertiesPage QCheckBox { background: $panel; }
#propertiesPage QTableWidget { border: 1px solid $border; }
QComboBox QAbstractItemView { background: $panel; border: 1px solid $border; }
QPushButton { background: $raised; border: 1px solid $border; border-radius: 4px; padding: 5px 14px; }
QPushButton:hover { border-color: $accent; }
QPushButton:checked { background: $accent; color: $accent_text; border-color: $accent; }
QPushButton:default { background: $accent; color: $accent_text; border-color: $accent; }
QPushButton:disabled { color: $muted; }
QTabWidget::pane { border: none; }
QTabBar::tab { background: $window; color: $muted; padding: 6px 14px; border: none; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: $text; border-bottom-color: $accent; }
QTabBar::tab:hover { color: $text; }
QScrollBar { background: $window; border: none; }
QScrollBar:vertical { width: 11px; }
QScrollBar:horizontal { height: 11px; }
QScrollBar::handle { background: $border; border-radius: 4px; margin: 2px; }
QScrollBar::handle:vertical { min-height: 28px; }
QScrollBar::handle:horizontal { min-width: 28px; }
QScrollBar::handle:hover { background: $muted; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QToolTip { background: $raised; color: $text; border: 1px solid $border; padding: 4px; }
"""
)


def style_sheet(theme: Theme) -> str:
    """Return the QSS for a theme."""
    return _STYLE.substitute(vars(theme), resources=_RESOURCES.as_posix())


def apply_theme(application: QApplication, theme: Theme) -> None:
    """Restyle the whole application."""
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: theme.window,
        QPalette.ColorRole.WindowText: theme.text,
        QPalette.ColorRole.Base: theme.panel,
        QPalette.ColorRole.AlternateBase: theme.raised,
        QPalette.ColorRole.Text: theme.text,
        QPalette.ColorRole.Button: theme.raised,
        QPalette.ColorRole.ButtonText: theme.text,
        QPalette.ColorRole.Highlight: theme.accent,
        QPalette.ColorRole.HighlightedText: theme.accent_text,
        QPalette.ColorRole.PlaceholderText: theme.muted,
        QPalette.ColorRole.Link: theme.accent,
        QPalette.ColorRole.LinkVisited: theme.accent,
    }
    for role, value in roles.items():
        palette.setColor(role, QColor(value))
    application.setStyle("Fusion")  # draws arrows and check boxes from the palette
    application.setPalette(palette)
    application.setStyleSheet(style_sheet(theme))
