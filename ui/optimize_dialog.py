"""The dialog that finds component values for what the circuit should do."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.analysis.deck import AnalysisError
from core.analysis.measure import parse_measurement
from core.api import Circuit
from core.models import ModelError, Project, format_spice_value, parse_spice_value
from core.optimize import SERIES, Goal, GoalKind, Variable
from ui.document import Document
from ui.script_process import ScriptProcess

_ANY = "Any value"
_LETTERS = "RCL"
_REACH = 10.0  # the range offered is this many times smaller and larger
_USE, _NAME, _PRESENT, _LOW, _HIGH, _SERIES, _BEST = range(7)
_MEASURE, _KIND, _TARGET, _WEIGHT, _FIGURE = range(5)
_HELP = (
    "Choose what may be changed, and what is wanted. A measurement is the name of a .meas directive on the sheet, "
    "or the words of one, such as MAX V(out). The analysis on the sheet is run again and again."
)


class OptimizeDialog(QDialog):
    """Asks for values and goals, runs the search, and writes the result on the sheet.

    Args:
        selected: References of the parts that are ticked to begin with.
    """

    def __init__(
        self, document: Document, selected: set[str] | None = None, process: ScriptProcess | None = None,
        parent: QWidget | None = None,
    ) -> None:  # fmt: skip
        super().__init__(parent)
        self.setWindowTitle("Find Component Values")
        self.resize(780, 600)
        self._document = document
        self._circuit = Circuit(document.project)
        self._sent: dict[str, Any] = {}
        self.values: dict[str, float] = {}  # the best so far
        self.process = process or ScriptProcess()
        self.process.setParent(self)
        self.process.progressed.connect(self._on_progress)
        self.process.finished.connect(self._on_finished)

        help_text = QLabel(_HELP)
        help_text.setWordWrap(True)
        self.parts_table = self._table(["Change", "Part", "Now", "From", "To", "Values", "Found"], 170)
        self.goals_table = self._table(["Measurement", "Wanted", "Target", "Weight", "Found"], 110)
        self.goals_table.horizontalHeader().setSectionResizeMode(_MEASURE, QHeaderView.ResizeMode.Stretch)
        self._fill_parts(selected or set())
        self.add_goal()
        add, remove = QPushButton("Add Goal"), QPushButton("Remove Goal")
        add.clicked.connect(lambda _on=False: self.add_goal())
        remove.clicked.connect(lambda _on=False: self._remove_goal())
        goal_bar = QHBoxLayout()
        goal_bar.addWidget(QLabel("Goals"))
        goal_bar.addStretch(1)
        goal_bar.addWidget(add)
        goal_bar.addWidget(remove)
        self.budget_field = QSpinBox()
        self.budget_field.setRange(10, 5000)
        self.budget_field.setValue(200)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        self.start_button, self.apply_button, close = QPushButton("Start"), QPushButton("Use Values"), QPushButton("Close")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(lambda _on=False: self.process.stop() if self.process.is_busy else self.start())
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(lambda _on=False: self.apply())
        close.clicked.connect(self.reject)
        for button in (add, remove, self.apply_button, close):
            button.setAutoDefault(False)
        self.status = QLabel()
        self.status.setWordWrap(True)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("Most simulations"))
        bottom.addWidget(self.budget_field)
        bottom.addWidget(self.progress, 1)
        for button in (self.start_button, self.apply_button, close):
            bottom.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addWidget(help_text)
        layout.addWidget(self.parts_table, 3)
        layout.addLayout(goal_bar)
        layout.addWidget(self.goals_table, 2)
        layout.addWidget(self.status)
        layout.addLayout(bottom)

    @staticmethod
    def _table(titles: list[str], height: int) -> QTableWidget:
        table = QTableWidget(0, len(titles))
        table.setHorizontalHeaderLabels(titles)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().hide()
        table.setMinimumHeight(height)
        return table

    # -- values ------------------------------------------------------------------------ #

    def _candidates(self) -> list[tuple[str, float]]:
        """Return the parts and parameters that have a number."""
        names = [part.reference for part in self._circuit if part.reference[:1].upper() in _LETTERS and part.enabled]
        for line in self._circuit.directives:
            if line.strip().casefold().startswith(".param"):
                names += [word.split("=")[0].strip() for word in line.replace(" =", "=").split()[1:] if "=" in word]
        found = []
        for name in dict.fromkeys(names):
            try:
                value = self._circuit.value_of(name)
            except ModelError:
                continue  # an expression
            if value > 0:
                found.append((name, value))
        return found

    def _fill_parts(self, selected: set[str]) -> None:
        for name, value in self._candidates():
            row = self.parts_table.rowCount()
            self.parts_table.insertRow(row)
            for column, text in ((_USE, ""), (_NAME, name), (_PRESENT, format_spice_value(value)),
                                 (_LOW, format_spice_value(value / _REACH)), (_HIGH, format_spice_value(value * _REACH)), (_BEST, "")):  # fmt: skip
                item = QTableWidgetItem(text)
                if column == _USE:
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked if name in selected else Qt.CheckState.Unchecked)
                elif column not in (_LOW, _HIGH):
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self.parts_table.setItem(row, column, item)
            series = QComboBox()
            series.addItems([*SERIES, _ANY])
            series.setCurrentText("E12" if name[:1].upper() in "CL" else "E24")
            self.parts_table.setCellWidget(row, _SERIES, series)

    def _text(self, table: QTableWidget, row: int, column: int) -> str:
        item = table.item(row, column)
        return item.text().strip() if item is not None else ""

    def _number(self, table: QTableWidget, row: int, column: int, what: str) -> float:
        text = self._text(table, row, column)
        try:
            return parse_spice_value(text)
        except ValueError:
            raise ModelError(f"{what}: {text!r} is not a number such as 4.7k") from None

    def variables(self) -> list[Variable]:
        """Return what may be changed. Raises :class:`ModelError` if a range is not valid."""
        found = []
        for row in range(self.parts_table.rowCount()):
            tick, series = self.parts_table.item(row, _USE), self.parts_table.cellWidget(row, _SERIES)
            if tick is not None and tick.checkState() is Qt.CheckState.Checked and isinstance(series, QComboBox):
                name = self._text(self.parts_table, row, _NAME)
                low, high = (self._number(self.parts_table, row, column, name) for column in (_LOW, _HIGH))
                found.append(Variable(name, low, high, "" if series.currentText() == _ANY else series.currentText()))
        return found

    # -- goals --------------------------------------------------------------------------- #

    def _measurements(self) -> list[str]:
        names = []
        for line in self._circuit.directives:
            if line.strip().casefold().startswith((".meas ", ".measure ")):
                try:
                    names.append(parse_measurement(line).name)
                except AnalysisError:
                    continue  # reported when it is run
        return names

    def add_goal(self, measurement: str = "", kind: GoalKind = GoalKind.EQUALS, target: str = "", weight: str = "1") -> None:
        """Add a line for a goal."""
        row = self.goals_table.rowCount()
        self.goals_table.insertRow(row)
        measure, wanted = QComboBox(), QComboBox()
        measure.setEditable(True)
        measure.addItems(self._measurements())
        measure.setCurrentText(measurement or measure.itemText(row))
        field = measure.lineEdit()
        if isinstance(field, QLineEdit):
            field.setPlaceholderText("e.g. MAX V(out)")
        wanted.addItems([item.value for item in GoalKind])
        wanted.setCurrentText(kind.value)
        self.goals_table.setCellWidget(row, _MEASURE, measure)
        self.goals_table.setCellWidget(row, _KIND, wanted)
        for column, text in ((_TARGET, target), (_WEIGHT, weight), (_FIGURE, "")):
            item = QTableWidgetItem(text)
            if column == _FIGURE:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.goals_table.setItem(row, column, item)

    def _remove_goal(self) -> None:
        row = self.goals_table.currentRow()
        self.goals_table.removeRow(row if row >= 0 else self.goals_table.rowCount() - 1)

    def goals(self) -> list[Goal]:
        """Return what is wanted. Raises :class:`ModelError` if something is missing."""
        found = []
        for row in range(self.goals_table.rowCount()):
            measure, wanted = self.goals_table.cellWidget(row, _MEASURE), self.goals_table.cellWidget(row, _KIND)
            assert isinstance(measure, QComboBox) and isinstance(wanted, QComboBox)
            text, kind = measure.currentText().strip(), GoalKind(wanted.currentText())
            if not text:
                raise ModelError("every goal needs a measurement")
            target = self._number(self.goals_table, row, _TARGET, text) if kind.has_target else 0.0
            found.append(Goal(text, kind, target, self._number(self.goals_table, row, _WEIGHT, text)))
        return found

    # -- the search ------------------------------------------------------------------------- #

    def start(self) -> bool:
        """Start the search; returns False, and says why, if something is missing."""
        try:
            variables, goals = self.variables(), self.goals()
            if not variables or not goals:
                raise ModelError("Tick at least one part, and add a goal.")
        except ModelError as exc:
            self._say(str(exc))
            return False
        self.values = {}
        self._show({}, [])
        self._sent = self._document.project.to_dict()
        budget = self.budget_field.value()
        self.progress.setRange(0, budget)
        self.progress.setValue(0)
        request = {
            "action": "optimize", "budget": budget,
            "variables": [{"name": v.name, "low": v.low, "high": v.high, "series": v.series} for v in variables],
            "goals": [{"measurement": g.measurement, "kind": g.kind.value, "target": g.target, "weight": g.weight} for g in goals],
        }  # fmt: skip
        self._say("Simulating\u2026")
        self.process.start(self._document.project, request)
        self.start_button.setText("Stop")
        self.apply_button.setEnabled(False)
        return True

    def _say(self, text: str) -> None:
        self.status.setText(text[:1].upper() + text[1:])

    def _on_progress(self, progress: Mapping[str, Any]) -> None:
        self.progress.setValue(int(progress["runs"]))
        if "values" in progress:
            self.values = dict(progress["values"])
            self._show(self.values, progress["figures"])
        if "misses" in progress:
            worst = max(progress["misses"], default=0.0)
            fit = "All goals are met" if worst < 1e-3 else f"The goal that is missed most is off by {100 * worst:.2g} %"
            self._say(f"{fit}, after {progress['runs']} simulations.")

    def _show(self, values: Mapping[str, float], figures: list[float]) -> None:
        for row in range(self.parts_table.rowCount()):
            value = values.get(self._text(self.parts_table, row, _NAME))
            if (item := self.parts_table.item(row, _BEST)) is not None:
                item.setText("" if value is None else format_spice_value(value))
        for row in range(self.goals_table.rowCount()):
            if (item := self.goals_table.item(row, _FIGURE)) is not None:
                item.setText(f"{figures[row]:.5g}" if row < len(figures) and math.isfinite(figures[row]) else "")

    def _on_finished(self, error: str, _project: object) -> None:
        self.start_button.setText("Start")
        self.apply_button.setEnabled(bool(self.values))
        self.progress.setValue(self.progress.maximum())
        if error == "Stopped." and self.values:
            self._say("Stopped. The values are the best that were found until then.")
        elif error:
            self._say(error)

    def apply(self) -> bool:
        """Write the values that were found on the sheet."""
        if self._document.project.to_dict() != self._sent:
            self._say("The circuit was changed after the search began. Start again.")
            return False
        changed = Project.from_dict(self._sent)
        Circuit(changed).set_values(self.values)
        self._document.take_over(changed, "Use found values")
        self.accept()
        return True

    def done(self, result: int) -> None:
        self.process.close()
        super().done(result)
