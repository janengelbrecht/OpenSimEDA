"""Small input dialogs."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.completion import Names, TextRole
from core.models import PortDirection, TextKind
from ui.items import make_font
from ui.spice_edit import SpiceEdit
from ui.theme import DARK, Theme

PORT_CHOICES: tuple[tuple[str, PortDirection | None], ...] = (
    ("Net label", None),
    ("Input port", PortDirection.INPUT),
    ("Output port", PortDirection.OUTPUT),
    ("Bidirectional port", PortDirection.BIDIRECTIONAL),
)
TEXT_CHOICES: tuple[tuple[str, TextKind], ...] = (
    ("SPICE directive", TextKind.DIRECTIVE),
    ("Comment", TextKind.COMMENT),
)


class LabelDialog(QDialog):
    """Asks for the name and type of a net label."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Place Label")
        self.name_field = QLineEdit()
        self.name_field.setPlaceholderText("out")
        self.type_field = QComboBox()
        for text, _ in PORT_CHOICES:
            self.type_field.addItem(text)
        self.global_box = QCheckBox("Connects on all sheets")
        self.global_box.setToolTip("For supplies and the like. The name in the netlist starts with $G_, as in LTspice.")
        self.name_field.setToolTip("Write a bus like DATA[0..7]")
        layout = QFormLayout(self)
        layout.addRow("Name", self.name_field)
        layout.addRow("Type", self.type_field)
        layout.addRow(self.global_box)
        self.type_field.currentIndexChanged.connect(lambda index: self.global_box.setEnabled(PORT_CHOICES[index][1] is None))
        buttons = _buttons(self)
        layout.addRow(buttons)
        accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        accept.setEnabled(False)
        self.name_field.textChanged.connect(lambda text: accept.setEnabled(bool(text.strip())))

    @property
    def values(self) -> tuple[str, PortDirection | None]:
        """The name and the port direction."""
        name, port = self.name_field.text().strip(), PORT_CHOICES[self.type_field.currentIndex()][1]
        is_global = self.global_box.isChecked() and port is None and not name.casefold().startswith("$g_")
        return f"$G_{name}" if is_global else name, port


class TextDialog(QDialog):
    """Asks for a directive or comment."""

    def __init__(self, parent: QWidget | None = None, theme: Theme = DARK, names: Names | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Place Text")
        self.resize(460, 240)
        self.type_field = QComboBox()
        for text, _ in TEXT_CHOICES:
            self.type_field.addItem(text)
        self.text_field = SpiceEdit(theme, names or Names(), TextRole.DIRECTIVE)
        self.text_field.setFont(make_font(9, mono=True))
        self.text_field.setPlaceholderText(".tran 1u 5m")
        self.type_field.currentIndexChanged.connect(self._on_type)
        layout = QVBoxLayout(self)
        layout.addWidget(self.type_field)
        layout.addWidget(self.text_field)
        buttons = _buttons(self)
        layout.addWidget(buttons)
        accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        accept.setEnabled(False)
        self.text_field.textChanged.connect(
            lambda: accept.setEnabled(bool(self.text_field.toPlainText().strip()))
        )
        self.text_field.setFocus()

    def _on_type(self, index: int) -> None:
        self.text_field.role = TextRole.DIRECTIVE if TEXT_CHOICES[index][1] is TextKind.DIRECTIVE else TextRole.PLAIN

    @property
    def values(self) -> tuple[str, TextKind]:
        """The text and its kind."""
        return self.text_field.toPlainText().strip(), TEXT_CHOICES[self.type_field.currentIndex()][1]


@dataclass(frozen=True)
class _Field:
    title: str
    default: str = ""
    choices: tuple[str, ...] = ()
    key: str = ""
    """Written before the value, as in ``Tstop=5m``."""
    is_optional: bool = False


@dataclass(frozen=True)
class _Form:
    title: str
    card: str
    fields: tuple[_Field, ...]
    note: str


_SWEEP = (_Field("Sweep", choices=("dec", "oct", "lin")), _Field("Points", "20"), _Field("From (Hz)", "1"),
          _Field("To (Hz)", "1meg"))  # fmt: skip
_RANGE = (_Field("From"), _Field("To"), _Field("Increment"))
ANALYSIS_FORMS = (
    _Form("Transient", ".tran", (_Field("Print step", "1u"), _Field("Stop time", "5m"),
          _Field("Start saving at", is_optional=True), _Field("Largest step", is_optional=True)),
          "Voltages and currents as functions of time."),
    _Form("AC sweep", ".ac", _SWEEP, "Small-signal response. Give a source an AC value, as in DC 0 AC 1."),
    _Form("DC sweep", ".dc", (_Field("Source", "V1"), *_RANGE), "Varies a source."),
    _Form("Operating point", ".op", (), "The DC state, which can be shown on the sheet."),
    _Form("Noise", ".noise", (_Field("Output", "V(out)"), _Field("Input source", "V1"), *_SWEEP),
          "Gives onoise_spectrum and inoise_spectrum."),
    _Form("Poles and zeros", ".pz", (_Field("Input +", "in"), _Field("Input -", "0"), _Field("Output +", "out"), _Field("Output -", "0"),
          _Field("Input is a", choices=("vol", "cur")), _Field("Find", choices=("pz", "pol", "zer"))),
          "Of the small-signal response between two pairs of nets. They tell how fast the circuit is, and whether it is stable."),
    _Form("Sensitivity", ".sens", (_Field("Output", "V(out)"),),
          "Tells which parts matter most for a voltage in the operating point."),
    _Form("Transfer function", ".tf", (_Field("Output", "V(out)"), _Field("Input source", "V1")),
          "DC gain, with the input and output resistance."),
    _Form("Frequency response in time", ".fra", (_Field("Longest time to settle", "5m", key="Tstop"),
          _Field("Largest step", key="dTmax", is_optional=True)),
          "For circuits that switch. Place a Frequency response analyser where the feedback loop is to be broken."),
    _Form("Parameter sweep", ".step param", (_Field("Parameter"), *_RANGE),
          "Repeats the analyses. Write the parameter in braces as a value, e.g. {R}."),
    _Form("Component sweep", ".step", (_Field("Component", "R1"), *_RANGE), "Repeats the analyses for other values."),
    _Form("Temperature sweep", ".step temp", _RANGE, "Repeats the analyses, in degrees Celsius."),
    _Form("Monte Carlo", ".mc", (_Field("Runs", "100"), _Field("Distribution", choices=("gauss", "uniform"))),
          "Varies all parts that have a Tolerance in their properties."),
    _Form("Worst case", ".wc", (_Field("Quantity", "V(out)", is_optional=True),),
          "Finds the extremes within the tolerances. Without a quantity, all corners are simulated."),
    _Form("Fourier", ".four", (_Field("Fundamental (Hz)", "1k"), _Field("Harmonics", "9"), _Field("Signal", "V(out)")),
          "Harmonics and THD of a transient analysis, written to the log."),
    _Form("Sound file", ".wave", (_Field("File", "out.wav"), _Field("Bits", choices=("16", "8", "24", "32")),
          _Field("Samples per second", "44.1k"), _Field("Signal", "V(out)")),
          "Writes a signal of a transient analysis next to the project. Full scale is 1 V."),
)  # fmt: skip


_MAIN = frozenset({".tran", ".ac", ".dc", ".op", ".noise", ".pz", ".sens", ".tf", ".fra"})
_OFF = "* "  # makes a directive a comment


class AnalysisDialog(QDialog):
    """Asks what to simulate and writes the directive.

    Args:
        present: The directives on the sheet, with one or more lines each; their values are filled in.
    """

    def __init__(self, present: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Set Up Analysis")
        self.setMinimumWidth(420)
        self._present = [line for text in present for line in text.splitlines()]
        self.type_field = QComboBox()
        self.type_field.addItems([form.title for form in ANALYSIS_FORMS])
        self._note, self._preview = QLabel(), QLabel()
        self._note.setWordWrap(True)
        self._preview.setFont(make_font(9, mono=True))
        self.others_box = QCheckBox("Also run the other analyses on the sheet")
        self.others_box.setToolTip("Otherwise they are turned into comments. Choose their type here to turn them on again.")
        self._rows = QFormLayout()
        self._inputs: list[QLineEdit | QComboBox] = []
        buttons = _buttons(self)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        layout = QVBoxLayout(self)
        for part in (self.type_field, self._note):
            layout.addWidget(part)
        layout.addLayout(self._rows)
        layout.addWidget(self.others_box)
        layout.addStretch()
        layout.addWidget(self._preview)
        layout.addWidget(buttons)
        self.type_field.currentIndexChanged.connect(lambda _index: self._show_form())
        used = [index for index, form in enumerate(ANALYSIS_FORMS) if find_directive(form.card, self._present) is not None]
        self.type_field.setCurrentIndex(used[0] if used else 0)
        self._show_form()

    @property
    def card(self) -> str:
        """The start of the directive, such as ``.step param``."""
        return ANALYSIS_FORMS[self.type_field.currentIndex()].card

    @property
    def directive(self) -> str:
        """The directive as filled in."""
        texts = [field.text().strip() if isinstance(field, QLineEdit) else field.currentText() for field in self._inputs]
        fields = ANALYSIS_FORMS[self.type_field.currentIndex()].fields
        if any(field.key for field in fields):
            return " ".join([self.card, *(f"{field.key}={text}" for field, text in zip(fields, texts) if text)])
        while texts and not texts[-1]:
            texts.pop()
        # Values are told apart by their order, so a gap must be filled.
        return " ".join([self.card, *(text or "0" for text in texts)])

    @property
    def is_alone(self) -> bool:
        """Whether the other analyses are to be turned off."""
        return self.card in _MAIN and not self.others_box.isChecked()

    def field(self, title: str) -> QLineEdit | QComboBox:
        """Return an input field by its title."""
        titles = [field.title for field in ANALYSIS_FORMS[self.type_field.currentIndex()].fields]
        return self._inputs[titles.index(title)]

    def _show_form(self) -> None:
        form = ANALYSIS_FORMS[self.type_field.currentIndex()]
        while self._rows.rowCount():
            self._rows.removeRow(0)
        self._note.setText(form.note)
        others = _MAIN - {form.card}
        self.others_box.setVisible(form.card in _MAIN and any(find_directive(card, self._present) for card in others))
        line = find_directive(form.card, self._present) or find_directive(form.card, [_turned_on(line) for line in self._present])
        words = [] if line is None else line.split()[len(form.card.split()) :]
        self._inputs = []
        for index, field in enumerate(form.fields):
            text = words[index] if index < len(words) else "" if words else field.default
            if field.key:
                given = {name.casefold(): value for name, _, value in (word.partition("=") for word in words)}
                text = given.get(field.key.casefold(), "" if words else field.default)
            widget: QLineEdit | QComboBox
            if field.choices:
                widget = QComboBox()
                widget.addItems(list(field.choices))
                widget.setCurrentIndex(max(0, widget.findText(text.lower())))
                widget.currentIndexChanged.connect(lambda _index: self._update())
            else:
                widget = QLineEdit(text)
                widget.setPlaceholderText("optional" if field.is_optional else "")
                widget.textChanged.connect(lambda _text: self._update())
            self._inputs.append(widget)
            self._rows.addRow(field.title, widget)
        self._update()

    def _update(self) -> None:
        fields = ANALYSIS_FORMS[self.type_field.currentIndex()].fields
        self._accept.setEnabled(all(
            field.is_optional or not isinstance(widget, QLineEdit) or bool(widget.text().strip())
            for field, widget in zip(fields, self._inputs)
        ))  # fmt: skip
        self._preview.setText(self.directive)


def find_directive(card: str, lines: list[str]) -> str | None:
    """Return the first directive of a kind, such as ``.step param``."""
    wanted = card.split()
    for line in lines:
        words = line.lower().split()
        if words[: len(wanted)] == wanted and not (card == ".step" and words[1:2] in (["param"], ["temp"])):
            return line
    return None


def _turned_on(line: str) -> str:
    return line.lstrip("* \t") if line.startswith("*") else line


def write_directive(texts: list[str], card: str, directive: str, is_alone: bool = False) -> list[str] | None:
    """Write a directive into the texts of a sheet, in place of the one of its kind.

    Args:
        texts: The directives on the sheet, with one or more lines each.
        card: The kind of directive, such as ``.ac``.
        directive: The new directive.
        is_alone: Whether to turn other analyses into comments.

    Returns:
        The texts to use instead, or None if none of them is a natural place for it.
    """
    blocks = [text.splitlines() for text in texts]
    if is_alone:
        for lines in blocks:
            turns_off = False
            for index, line in enumerate(lines):
                word = line.lower().split(maxsplit=1)[0] if line.strip() else ""
                turns_off = (turns_off and word.startswith("+")) or (word in _MAIN and word != card)
                if turns_off:
                    lines[index] = _OFF + line
    for is_on in (True, False):  # one that is turned off is turned on again
        for lines in blocks:
            candidates = lines if is_on else [_turned_on(line) for line in lines]
            if (old := find_directive(card, candidates)) is not None:
                lines[candidates.index(old)] = directive
                return ["\n".join(lines) for lines in blocks]
    if card in _MAIN:
        for lines in blocks:
            places = [index for index, line in enumerate(lines) if (_turned_on(line).lower().split() or [""])[0] in _MAIN]
            if places:
                lines.insert(places[0], directive)
                return ["\n".join(lines) for lines in blocks]
    return None


class NetlistDialog(QDialog):
    """Shows a generated netlist."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("SPICE Netlist")
        self.resize(640, 480)
        self.text_field = QPlainTextEdit(text)
        self.text_field.setFont(make_font(9, mono=True))
        self.text_field.setReadOnly(True)
        self.text_field.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        QVBoxLayout(self).addWidget(self.text_field)


class LockDialog(QDialog):
    """Asks twice for the password of a block that is to be locked."""

    def __init__(self, sheet: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Lock {sheet}")
        text = QLabel(
            "Others will be able to connect and simulate the block, but not to see what is inside. If you forget the password, the drawing "
            "is lost, so keep a copy.\n\nThe lock is meant for exercises. An expert who studies this program can find the netlist."
        )
        text.setWordWrap(True)
        self.password_field, self.again_field = QLineEdit(), QLineEdit()
        layout = QFormLayout(self)
        layout.addRow(text)
        layout.addRow("Password", self.password_field)
        layout.addRow("Once more", self.again_field)
        buttons = _buttons(self)
        layout.addRow(buttons)
        self._accept = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept.setEnabled(False)
        for field in (self.password_field, self.again_field):
            field.setEchoMode(QLineEdit.EchoMode.Password)
            field.textChanged.connect(self._check)

    def _check(self) -> None:
        self._accept.setEnabled(bool(self.password_field.text()) and self.password_field.text() == self.again_field.text())


class ErrorReportDialog(QDialog):
    """Shows all that a report about an error will have in it, before it is saved."""

    def __init__(self, report: str, has_circuit: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Pack Error Report")
        self.resize(720, 520)
        text = QLabel("This is saved as a file that you can send to those who maintain the program. Nothing is sent by itself. "
                      "Names of people and folders have been taken out; look it through, and change what you like.")  # fmt: skip
        text.setWordWrap(True)
        self.text_field = QPlainTextEdit(report)
        self.text_field.setFont(make_font(9, mono=True))
        self.circuit_box = QCheckBox("Include the circuit that is open, with its texts and scripts")
        self.circuit_box.setEnabled(has_circuit)
        layout = QVBoxLayout(self)
        for widget in (text, self.text_field, self.circuit_box, _buttons(self)):
            layout.addWidget(widget)


def _buttons(dialog: QDialog) -> QDialogButtonBox:
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    return buttons
