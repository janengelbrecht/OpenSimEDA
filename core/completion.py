"""Suggests how to go on while the user types directives, values and net names."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum, auto

from core.models import Schematic, bus_members

CARDS = (
    ".ac", ".dc", ".four", ".fra", ".func", ".global", ".ic", ".include", ".lib", ".meas", ".model", ".nodeset", ".noise", ".op",
    ".options", ".param", ".pz", ".save", ".sens", ".step", ".subckt", ".ends", ".temp", ".tf", ".tran", ".wave",
)  # fmt: skip
_WORDS = {
    ".ac": ("dec", "oct", "lin"),
    ".noise": ("dec", "oct", "lin"),
    ".step": ("param", "list", "dec", "oct", "temp"),
    ".tran": ("startup", "uic"),
    ".fra": ("Tstop=", "Tstart=", "dTmax=", "uic"),
    ".pz": ("vol", "cur", "pz", "pol", "zer"),
    ".meas": ("tran", "ac", "dc", "op", "noise", "FIND", "WHEN", "AT", "TRIG", "TARG", "VAL", "AVG", "MAX", "MIN", "PP", "RMS",
              "INTEG", "DERIV", "FROM", "TO", "TD", "RISE", "FALL", "CROSS", "PARAM"),
    ".options": ("reltol", "abstol", "vntol", "chgtol", "trtol", "gmin", "method", "maxord", "itl1", "itl2", "itl4", "temp",
                 "tnom", "rshunt", "cshunt"),
}  # fmt: skip
_WORDS[".measure"], _WORDS[".option"] = _WORDS[".meas"], _WORDS[".options"]
_MODEL_TYPES = ("D", "NPN", "PNP", "NMOS", "PMOS", "VDMOS", "NJF", "PJF", "R", "C", "L", "SW", "CSW")
_FUNCTIONS = ("abs(", "cos(", "exp(", "ln(", "log10(", "max(", "min(", "pow(", "sin(", "sqrt(", "tan(")
_SOURCES = ("SINE(", "PULSE(", "PWL(", "EXP(", "SFFM(", "DC ", "AC 1")
_MODELS_OF = {
    "D": ("D",), "Q": ("NPN", "PNP"), "M": ("NMOS", "PMOS", "VDMOS"), "J": ("NJF", "PJF"), "S": ("SW",), "W": ("CSW",),
    "X": ("SUBCKT",),
}  # fmt: skip
_DEFINITION = re.compile(r"\s*\.(?:model\s+(\S+)\s+(?:ako:\S+\s+)?([A-Za-z]+)|subckt\s+(\S+))", re.IGNORECASE)
_PARAMETER = re.compile(r"([A-Za-z_]\w*)\s*(?:\([^)]*\)\s*)?=")


class TextRole(Enum):
    """What is being typed."""

    DIRECTIVE = auto()
    VALUE = auto()
    NET = auto()
    PLAIN = auto()


@dataclass
class Names:
    """What there is in a circuit to refer to."""

    nets: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    parameters: list[str] = field(default_factory=list)
    models: dict[str, str] = field(default_factory=dict)
    """The type of each model, such as ``NPN`` or ``SUBCKT``."""

    @classmethod
    def of(cls, sheet: Schematic) -> Names:
        """Collect the names on a sheet."""
        nets = {label.name for label in sheet.labels.values()}
        for name in list(nets):
            nets.update(bus_members(name))
        names = cls(sorted(nets, key=str.casefold), sorted(part.reference for part in sheet.components.values() if part.symbol.prefix))
        cards = [line for text in sheet.directives() for line in text.splitlines()]
        for part in sheet.components.values():
            for card in part.symbol.models.values():
                cards += card.splitlines()
        for line in cards:
            if match := _DEFINITION.match(line):
                names.models.setdefault(match.group(1) or match.group(3), (match.group(2) or "SUBCKT").upper())
            elif line.lower().lstrip().startswith(".param"):
                names.parameters += [name for name in _PARAMETER.findall(line) if name not in names.parameters]
        return names


def _starting(token: str, words: Iterable[str]) -> list[str]:
    start = token.casefold()
    return [word for word in dict.fromkeys(words) if word.casefold().startswith(start) and word.casefold() != start]


def complete(before: str, role: TextRole, names: Names, prefix: str = "") -> tuple[int, list[str]]:
    """Suggest what may follow.

    Args:
        before: The text up to the cursor.
        prefix: The SPICE letter of the part whose value is typed.

    Returns:
        How many characters before the cursor to replace, and by what.
    """
    line = before.rsplit("\n", 1)[-1]
    if role is TextRole.PLAIN:
        return 0, []
    if role is TextRole.NET:
        return len(line), _starting(line, names.nets)
    if role is TextRole.DIRECTIVE and re.fullmatch(r"\s*\.\w*", line):
        token = line.lstrip()
        return len(token), _starting(token, CARDS)
    match = re.search(r"[\w$]*$", line)
    token = match.group() if match is not None else ""
    ahead = line[: len(line) - len(token)]
    if re.search(r"\bV\((?:[^()]*,)?\s*$", ahead, re.IGNORECASE):
        return len(token), _starting(token, names.nets)
    if re.search(r"\bI\(\s*$", ahead, re.IGNORECASE):
        return len(token), _starting(token, names.references)
    if ahead.count("{") > ahead.count("}"):
        return len(token), _starting(token, [*names.parameters, *_FUNCTIONS])
    if role is TextRole.VALUE:
        kinds = _MODELS_OF.get(prefix.upper(), ())
        words = [name for name, kind in names.models.items() if kind in kinds]
        if prefix.upper() in ("V", "I") and not ahead.strip():
            words += _SOURCES
        if prefix.upper() == "B":
            words += [*_FUNCTIONS, "V=", "I="]
        return len(token), _starting(token, words)
    cards = ahead.lower().split()
    if not cards:
        return 0, []
    if cards[0] == ".model":
        return len(token), _starting(token, _MODEL_TYPES) if len(cards) == 2 else []
    if cards[0] == ".param":
        return len(token), _starting(token, [*names.parameters, *_FUNCTIONS]) if "=" in ahead else []
    words = list(_WORDS.get(cards[0], ()))
    if cards[0] == ".step" and cards[-1] == "param":
        words = names.parameters
    elif cards[0] == ".dc":
        words = [name for name in names.references if name[0].upper() in "VIR"]
    return len(token), _starting(token, words)