"""Splits a netlist into the circuit and its analyses, and changes values in it."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from core.code.security import BLOCK_MARK
from core.engine.session import ANALYSES
from core.models import parse_spice_value


class AnalysisError(ValueError):
    """An analysis directive that cannot be carried out."""


_IGNORED = frozenset({".print", ".plot", ".end"})
_SAVES = frozenset({".save", ".probe"})
_FRA_MARKS = ("*%fra ", "*%fraprobe ")  # see core.analysis.fra
_MEASURES = frozenset({".meas", ".measure"})


@dataclass
class Deck:
    """A netlist taken apart. Continuation lines have been joined."""

    circuit: list[str] = field(default_factory=list)
    analyses: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    measures: list[str] = field(default_factory=list)
    fouriers: list[str] = field(default_factory=list)
    saves: list[str] = field(default_factory=list)
    waves: list[str] = field(default_factory=list)
    analysers: list[str] = field(default_factory=list)
    """What describes the frequency response analysers in the circuit."""
    monte_carlo: str = ""
    worst_case: str = ""
    warnings: list[str] = field(default_factory=list)


def parse_deck(body: Iterable[str]) -> Deck:
    """Sort the lines of :attr:`Netlist.body`; raises AnalysisError on conflicts."""
    deck = Deck()
    in_control = False
    depth = 0
    for line in join_continuations(body):
        card = line.split(maxsplit=1)[0].lower() if line.strip() else "*"
        depth += (card == ".subckt") - (card == ".ends")
        if card == ".control":
            in_control = True
            deck.warnings.append(".control blocks are not supported and have been skipped")
        elif card == ".endc":
            in_control = False
        elif line.startswith(BLOCK_MARK) and not in_control:
            deck.circuit.append(line)  # a comment to ngspice, but not to the engine
        elif line.startswith(_FRA_MARKS) and not in_control:
            if depth:
                deck.warnings.append("a frequency response analyser only works on the top-level sheet")
            else:
                deck.analysers.append(line)
        elif in_control or card in _IGNORED or card.startswith("*"):
            continue
        elif card in ANALYSES:
            deck.analyses.append(line)
        elif card == ".step":
            deck.steps.append(line)
        elif card in _SAVES:
            deck.saves.append(line)
        elif card in _MEASURES:
            deck.measures.append(line)
        elif card == ".wave":
            deck.waves.append(line)
        elif card == ".four":
            deck.fouriers.append(line)
        elif card in (".mc", ".wc"):
            if deck.monte_carlo or deck.worst_case:
                raise AnalysisError("use only one .mc or .wc directive")
            if card == ".mc":
                deck.monte_carlo = line
            else:
                deck.worst_case = line
        else:
            deck.circuit.append(line)
    return deck


def without_commands(lines: Iterable[str]) -> list[str]:
    """Return a netlist without its ``.control`` sections, which are never carried out."""
    kept: list[str] = []
    in_control = False
    for line in lines:
        card = line.split(maxsplit=1)[0].lower() if line.strip() else ""
        in_control = in_control or card == ".control"
        if not in_control:
            kept.append(line)
        in_control = in_control and card != ".endc"
    return kept


def join_continuations(lines: Iterable[str]) -> list[str]:
    """Return logical lines, with ``+`` lines appended to the one before."""
    joined: list[str] = []
    for line in lines:
        if line.lstrip().startswith("+") and joined:
            joined[-1] += " " + line.lstrip()[1:].strip()
        else:
            joined.append(line)
    return joined


# --------------------------------------------------------------------------- #
# Changing values
# --------------------------------------------------------------------------- #

_VALUE = r"(?:\{[^}]*\}|'[^']*'|[^\s,()]+)"
_TOKEN_RE = re.compile(r"\{[^}]*\}|'[^']*'|\([^()]*\)|[^\s({']+(?:\([^()]*\))?")


def set_parameter(lines: list[str], name: str, value: float) -> list[str]:
    """Return the circuit with a ``.param`` given another value."""
    pattern = re.compile(rf"(?<![\w.]){re.escape(name)}\s*=\s*{_VALUE}", re.IGNORECASE)
    result: list[str] = []
    found, depth = False, 0
    for line in lines:
        card = line.split(maxsplit=1)[0].lower() if line.strip() else ""
        depth += (card == ".subckt") - (card == ".ends")
        if card == ".param" and depth == 0:
            line, count = pattern.subn(f"{name}={value!r}", line)
            found = found or count > 0
        result.append(line)
    return result if found else [f".param {name}={value!r}", *result]


def set_temperature(lines: list[str], value: float) -> list[str]:
    """Return the circuit at another temperature in degrees Celsius."""
    kept = [line for line in lines if not line.lower().split(maxsplit=1)[:1] == [".temp"]]
    return [*kept, f".temp {value!r}"]


def set_model_parameter(lines: list[str], model: str, name: str, value: float) -> list[str]:
    """Return the circuit with a parameter of a ``.model`` changed."""
    pattern = re.compile(rf"(?<![\w.]){re.escape(name)}\s*=\s*{_VALUE}", re.IGNORECASE)

    def change(line: str) -> str:
        line = pattern.sub("", line).rstrip()
        # The last value counts if a parameter is given twice.
        return f"{line[:-1]} {name}={value!r})" if line.endswith(")") else f"{line} {name}={value!r}"

    result, found = [], False
    for line in lines:
        words = re.split(r"[\s(]+", line.strip(), maxsplit=2)
        if len(words) > 1 and words[0].lower() == ".model" and words[1].casefold() == model.casefold():
            line, found = change(line), True
        result.append(line)
    if not found:
        raise AnalysisError(f"there is no .model called {model!r} to change")
    return result


def set_element(lines: list[str], element: str, value: float) -> list[str]:
    """Return the circuit with another value for an R, C, L, V or I element."""
    return _change_element(lines, element, lambda _old: repr(value), default=repr(value))


def scale_element(lines: list[str], element: str, factor: float) -> list[str]:
    """Return the circuit with the value of an element multiplied."""

    def scale(old: str) -> str:
        try:
            return repr(parse_spice_value(old) * factor)
        except ValueError:
            return f"{{({old.strip(chr(123) + chr(125) + chr(39))})*{factor!r}}}"

    return _change_element(lines, element, scale, default=None)


def _change_element(lines: list[str], element: str, change: object, default: str | None) -> list[str]:
    assert callable(change)
    wanted = element.casefold()
    for index, line in enumerate(lines):
        if not line.split(maxsplit=1)[:1] or line.split(maxsplit=1)[0].casefold() != wanted:
            continue
        tokens = _TOKEN_RE.findall(line)
        kind = wanted[0]
        position = 3
        if kind in "vi":
            if len(tokens) > 3 and tokens[3].casefold() == "dc":
                position = 4
            elif len(tokens) == 3 or not _is_value(tokens[3]):
                # Only a waveform: give it a DC value, or refuse to scale it.
                if default is None:
                    raise AnalysisError(f"{element} has no DC value to vary")
                return [*lines[:index], " ".join([*tokens[:3], "DC", default, *tokens[3:]]), *lines[index + 1 :]]
        elif kind not in "rcl":
            raise AnalysisError(f"the value of {element} cannot be varied; use a parameter in braces")
        if len(tokens) <= position:
            raise AnalysisError(f"{element} has no value to vary")
        tokens[position] = change(tokens[position])
        return [*lines[:index], " ".join(tokens), *lines[index + 1 :]]
    raise AnalysisError(f"there is no element called {element!r} on the top-level sheet")


def _is_value(token: str) -> bool:
    if token[0] in "{'":
        return True
    try:
        parse_spice_value(token)
    except ValueError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Ammeters
# --------------------------------------------------------------------------- #

_CURRENT_RE = re.compile(r"@([^\[]+)\[(\w+)\]")
_PIN_OF_PARAMETER = {"i": 1, "id": 1, "current": 1, "ic": 1, "ig": 2, "is": 3, "ie": 3}


def add_ammeters(lines: list[str], vectors: Iterable[str]) -> tuple[list[str], dict[str, tuple[str, int]]]:
    """Insert 0 V sources that measure what ``vectors`` such as ``@r1[i]`` name.

    ngspice delivers no device currents in small-signal analyses, but it does
    deliver the currents of voltage sources.

    Returns:
        The new circuit, and for each vector its replacement and sign.
    """
    wanted: dict[str, list[tuple[str, int]]] = {}
    for vector in vectors:
        if match := _CURRENT_RE.fullmatch(vector):
            name, parameter = match.group(1).casefold(), match.group(2)
            pin = _PIN_OF_PARAMETER.get(parameter)
            if parameter == "ib":
                pin = 2 if name.startswith("q") else 4
            if pin is not None:
                wanted.setdefault(name, []).append((vector, pin))
    p_channel = {
        words[1].casefold()
        for line in lines
        if (words := re.split(r"[\s(]+", line.strip()))[0].lower() == ".model"
        and len(words) > 2
        and words[2].lower() in ("pmos", "pjf")
    }
    result: list[str] = []
    replacements: dict[str, tuple[str, int]] = {}
    depth = 0
    for line in lines:
        words = line.split()
        card = words[0].casefold() if words else ""
        depth += (card == ".subckt") - (card == ".ends")
        for vector, pin in wanted.get(card, ()) if depth == 0 else ():
            meter = f"vi:{card}:{pin}"
            result.append(f"{meter} {words[pin]} {card}:{pin} 0")
            words[pin] = f"{card}:{pin}"
            # Keep to ngspice's sign for P-channel devices.
            flipped = card[0] in "mj" and any(word.casefold() in p_channel for word in words[4:])
            replacements[vector] = (f"{meter}#branch", -1 if flipped else 1)
        result.append(" ".join(words) if card in wanted and depth == 0 else line)
    return result, replacements
