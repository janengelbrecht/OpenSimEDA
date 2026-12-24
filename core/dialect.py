"""Turns the SPICE dialect of LTspice, QSPICE and Multisim into that of ngspice.

:func:`translate` is the last step in making a netlist. It changes only what
ngspice would reject or, worse, silently get wrong: ``limit(x,a,b)`` and diodes
with ``Ron`` give wrong results without any message.

ngspice has a compatibility mode of its own, ``ngbehavior=ltpsa``, which is not
used: it covers half of this, and breaks ``limit()`` in ``.param``.

What is added gets a ``#`` in its node names. These stay out of the list of
signals. The element itself keeps its name, so that its current can be measured.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from core.laplace import LaplaceError, circuit
from core.sound import sound_samples
from core.spice_text import closing, decode_text, map_calls, split_arguments, split_parameters, split_tokens

_MAX_INCLUDE = 4 * 1024 * 1024
_MAX_DEPTH = 8
_OPAQUE = frozenset({"v", "i"})
_NUMBER = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?[a-z]*", re.IGNORECASE)

# What ngspice knows about passive parts. All else is from LTspice.
_NATIVE = {
    "r": frozenset("r ac tc tc1 tc2 tce temp dtemp m scale l w noisy noise".split()),
    "c": frozenset("c q ic tc tc1 tc2 temp dtemp m scale l w bv_max".split()),
    "l": frozenset("l ic tc tc1 tc2 temp dtemp m scale nt".split()),
}
_PARASITES = frozenset("rser rpar cpar lser rlshunt".split())
_BEHAVIORAL = "ic tripdv tripdt laplace window nfft mtol rpar cpar tc1 tc2 temp dtemp m".split()
_BEHAVIORAL_NATIVE = frozenset("tc1 tc2 temp dtemp".split())
_IDEAL_DIODE = frozenset("ron roff vfwd vrev rrev".split())
_DROPPED_CARDS = {
    ".backanno": "", ".ferret": "files are not downloaded",
    ".net": "place a network analyser on the sheet instead", ".machine": "state machines are not supported",
    ".savebias": "bias points are not saved", ".loadbias": "bias points are not loaded",
    ".bode": "the .bode analysis is not supported",
}  # fmt: skip
_GATES = frozenset({"and", "or", "xor", "buf", "schmitt", "srflop", "dflop"})
_SPECIAL = _GATES | {"varistor", "modulate", "modulator", "phasedet", "samplehold", "counter", "ota"}
_HOLDING = frozenset({"samplehold", "modulate", "modulator", "phasedet"})


@dataclass(frozen=True)
class Note:
    """Something to tell the user. ``element`` is a name in the netlist, or empty."""

    message: str
    element: str = ""
    is_warning: bool = True


@dataclass
class Translation:
    """A translated deck."""

    lines: list[str]
    notes: list[Note] = field(default_factory=list)


def translate(lines: Sequence[str], folders: Sequence[Path] = ()) -> Translation:
    """Translate a deck without title and ``.end``.

    Args:
        folders: Where to look for the sound files that sources use.
    """
    return _Translator(folders).run(lines)


def _logical(lines: Iterable[str]) -> list[list[str]]:
    """Group each line with its continuations."""
    groups: list[list[str]] = []
    for line in lines:
        if line.lstrip().startswith("+") and groups:
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


def _join(group: Sequence[str]) -> str:
    """Return one line, without comments at the end."""
    parts = [group[0], *(line.lstrip()[1:] for line in group[1:])]
    return " ".join(part.partition(";")[0].strip() for part in parts).strip()


def _is_zero(text: str) -> bool:
    match = _NUMBER.fullmatch(text.strip("{}' "))
    return match is not None and float(match.group(1)) == 0


def _inner(text: str) -> str:
    """Return an expression without the braces or quotes around it."""
    text = text.strip()
    if len(text) > 1 and ((text[0] == "{" and closing(text, 0) == len(text) - 1) or (text[0] == text[-1] == "'")):
        return text[1:-1]
    return text


class _Translator:
    def __init__(self, folders: Sequence[Path] = ()) -> None:
        self._folders = folders
        self._fastest = 0.0  # samples per second of the sound files
        self._notes: list[Note] = []
        self._functions: set[str] = set()
        self._constants: set[str] = set()  # parameters called something that is also built in
        self._scope: tuple[str, ...] = ()  # the subcircuits around the line
        self._models: dict[tuple[tuple[str, ...], str], list[_ModelCard]] = {}
        self._subcircuits: dict[str, _Subcircuit] = {}
        self._inductors: set[tuple[tuple[str, ...], str]] = set()
        self._given: dict[str, dict[str, str]] = {}  # what the instances of each subcircuit set
        self._metered: set[tuple[tuple[str, ...], str]] = set()  # parts with an ammeter in front
        self._measured: set[tuple[tuple[str, ...], str, str]] = set()  # pins of transistors used in formulas
        self._parameters: set[str] = set()  # all of them, whatever their subcircuit
        self._out: list[str] = []
        self._name = ""  # of the element being translated
        self._helpers = 0

    def _note(self, message: str, is_warning: bool = True, element: str | None = None) -> None:
        note = Note(message, self._name if element is None else element, is_warning)
        if note not in self._notes:
            self._notes.append(note)

    def run(self, lines: Sequence[str]) -> Translation:
        """Translate a whole deck."""
        names = {match.group(1).lower() for line in lines if (match := _SUBCKT_RE.match(line))}
        groups = _logical(self._with_files(lines, 0, names))
        joined = [_join(group) for group in groups]
        repeated = _repeated_definitions(joined)
        for index, line in enumerate(joined):
            if index not in repeated:
                self._learn(line)
        self._scope = ()
        in_control = False
        for index, (group, line) in enumerate(zip(groups, joined)):
            if index in repeated:
                continue
            card = line.split(None, 1)[0].lower() if line else ""
            if card in (".control", ".endc"):
                in_control = card == ".control"
            start = len(self._out)
            if in_control or not line or line[0] in "*#$":
                self._out.extend(group)
                continue
            self._name = "" if line[0] == "." else line.split(None, 1)[0]
            self._helpers = 0
            self._line(card, line)
            if self._out[start:] == [line] and line[0] != ".":
                self._out[start:] = group  # nothing was changed
        self._rename_currents()
        self._follow_sound()
        return Translation(self._out, self._notes)

    def _rename_currents(self) -> None:
        """Let ``I(D1)`` mean the ammeter in front of what was put in the place of D1."""
        if not self._metered:
            return
        self._scope = ()

        def meter(match: re.Match[str]) -> str:
            name = match.group(1)
            return f"I(V_{name})" if (self._scope, name.lower()) in self._metered else match.group(0)

        for index, line in enumerate(self._out):
            self._enter(line)
            if "(" in line and line[0] not in "*.":
                self._out[index] = re.sub(r"(?<![\w.])I\(\s*([ds]\w*)\s*\)", meter, line, flags=re.IGNORECASE)

    # -- files ------------------------------------------------------------------ #

    def _with_files(self, lines: Iterable[str], depth: int, names: set[str]) -> list[str]:
        """Put included files that need translation in the place of their names.

        ``names`` are the subcircuits of the netlist itself. ngspice cannot cope
        with files that define them again.
        """
        result: list[str] = []
        for line in lines:
            match = re.match(r"\s*\.inc(?:lude)?\s+(?:[\"']([^\"']+)[\"']|(\S+))\s*$", line, re.IGNORECASE)
            path = Path(match.group(1) or match.group(2)) if match and depth < _MAX_DEPTH else None
            library = _library(path) if path is not None else None
            if library is not None and path is not None and library.is_encrypted:
                self._note(f"{path.name} is encrypted by its maker, and only works in LTspice")
            if library is None or not (library.is_foreign or library.names & names):
                result.append(line)
            else:
                result.extend(self._with_files(library.lines, depth + 1, names))
        return result

    def _enter(self, line: str) -> None:
        """Keep track of the subcircuit that a line is in."""
        if match := _SUBCKT_RE.match(line):
            self._scope = (*self._scope, match.group(1).lower())
        elif re.match(r"\.ends\b", line, re.IGNORECASE):
            self._scope = self._scope[:-1]

    def _learn(self, line: str) -> None:
        """Note what is defined, and how it is used."""
        self._enter(line)
        lowered = line.lower()
        if lowered[0:1] not in (".", "*"):
            for pin, part in _PIN_CURRENT_RE.findall(lowered):
                self._measured.add((self._scope, part, pin))
        if match := re.match(r"\.func\s+(\w+)", lowered):
            self._functions.add(match.group(1))
        elif match := _MODEL_RE.match(line):
            values = _model_values(match.group(3))
            cards = self._models.setdefault((self._scope, match.group(1).lower()), [])
            cards.append(_ModelCard(match.group(2).lower(), values, f"{match.group(1)}{f'_{len(cards)}' if cards else ''}"))
        elif match := _SUBCKT_RE.match(line):
            _, defaults = split_parameters(split_tokens(line))
            self._subcircuits[match.group(1).lower()] = _Subcircuit({name.lower() for name in defaults})
            self._parameters |= {name.lower() for name in defaults}
        elif lowered.startswith(".param"):
            body = {name.lower(): value for name, value in _parameters(line).items()}
            self._parameters |= body.keys()
            self._constants |= body.keys() & {"pi", "temp"}
            if self._scope and (owner := self._subcircuits.get(self._scope[-1])) is not None:
                owner.inside.update(body)
        elif lowered.startswith("l"):
            self._inductors.add((self._scope, lowered.split(None, 1)[0]))
        elif lowered.startswith("x"):
            rest, given = split_parameters(split_tokens(line))
            values = {name.lower(): value for name, value in given.items()}
            if rest:  # there may be nothing but parameters in a damaged file
                self._given[rest[-1].lower()] = values | self._given.get(rest[-1].lower(), {})

    def _model_of(self, name: str, kinds: Iterable[str]) -> _ModelCard | None:
        """Look a model up, first in the subcircuit and then around it.

        In LTspice a switch and a diode can have models of the same name.
        """
        for size in range(len(self._scope), -1, -1):
            for card in self._models.get((self._scope[:size], name.lower()), ()):
                if card.kind in kinds:
                    return card
        return None

    # -- lines ------------------------------------------------------------------ #

    def _line(self, card: str, line: str) -> None:
        self._enter(line)
        if card[:1] in ("v", "i") and len(parts := line.split(None, 3)) == 4:
            line = " ".join([*parts[:3], _INFIX_VALUE.sub(_plain_number, parts[3])])
        elif "=" in line:
            line = _INFIX_SETTING.sub(_plain_number, line)
        if card in _DROPPED_CARDS:
            self._out.append(f"* {line}")
            if reason := _DROPPED_CARDS[card]:
                self._note(f"{card} is ignored: {reason}")
        elif card == ".tran":
            self._out.append(self._transient(line))
        elif card in (".ac", ".noise"):
            self._out.append(self._small_signal(line))
        elif card in (".param", ".params"):
            self._parameter_line(line)
        elif card == ".func":
            self._out.append(self._expression(line, _has_signals(line)))
        elif card == ".model":
            if model := self._model(line):
                self._out.append(model)
        elif card == ".subckt":
            self._out.append(self._header(self._in_braces(line)))
        elif card in (".ic", ".nodeset"):
            self._out.append(self._in_braces(line))
        elif card.startswith("."):
            self._out.append(line)
        else:
            self._element(line)

    def _transient(self, line: str) -> str:
        words = line.split()
        extra = [word for word in words[1:] if word[0].isalpha() and word.lower() != "uic"]
        for word in extra:
            if word.lower() == "startup":
                self._note("startup is ignored: the sources are on from the beginning")
        return " ".join(word for word in words if word not in extra) if extra else line

    def _small_signal(self, line: str) -> str:
        match = re.match(r"(\.ac|\.noise\s.*?)\s+list\s+(\S+)(\s+\S.*)?$", line, re.IGNORECASE)
        if match is None:
            return line
        if match.group(3):
            self._note("a list of frequencies is not supported; only the first one is used")
        return f"{match.group(1)} lin 1 {match.group(2)} {match.group(2)}"

    def _parameter_line(self, line: str) -> None:
        moved = self._given.get(self._scope[-1], {}) if self._scope else {}
        values = _parameters(line)
        if not values:
            self._out.append(self._expression(line, False))
            return
        kept = {name: value for name, value in values.items() if name.lower() not in moved}
        if kept:
            # Values with spaces are only understood reliably in braces.
            texts = {name: self._expression(value, False) for name, value in kept.items()}
            text = " ".join(f"{name}={{{v}}}" if " " in v and v[0] != "{" else f"{name}={v}" for name, v in texts.items())
            same = re.sub(r"\s*=\s*", "=", text) == re.sub(r"\s*=\s*", "=", line.split(None, 1)[1])
            self._out.append(line if same else f".param {text}")

    def _header(self, line: str) -> str:
        """Declare all parameters that are given from outside.

        In LTspice an instance can also change what is set with ``.param``
        inside the subcircuit, which ngspice would silently ignore.
        """
        if not self._scope:
            return line  # it has no name; ngspice tells so
        name = self._scope[-1]
        subcircuit, given = self._subcircuits.get(name), self._given.get(name, {})
        if subcircuit is None:
            return line
        missing = {key: value for key, value in given.items() if key not in subcircuit.declared}
        if not missing:
            return line
        added = []
        for key, value in missing.items():
            default = self._expression(subcircuit.inside.get(key, value), False)
            added.append(f"{key}={default if _NUMBER.fullmatch(default) else '{' + _inner(default) + '}'}")
        return " ".join([line, *(["params:"] if not subcircuit.declared else []), *added])

    def _model(self, line: str) -> str:
        line = self._in_braces(line)
        match = _MODEL_RE.match(line)
        if match is None:
            return line
        name, kind = match.group(1), match.group(2).lower()
        junk = r"mfg|mfr|pn" + (r"|type" if kind == "d" else "")
        line = re.sub(rf"\s*\b(?:{junk})\s*=\s*(?:\"[^\"]*\"|[^\s)]+)", "", line, flags=re.IGNORECASE)
        line = re.sub(r"\s+noiseless\b(\s*=\s*\S+)?", "", line, flags=re.IGNORECASE)
        if kind == "lpnp":
            params = match.group(3).strip()
            params = params[1:-1] if params.startswith("(") else params
            return f".model {name} pnp({params} subs=-1)"
        found = self._model_of(name, (kind,))
        if found is None:
            return line
        if kind in ("nigbt", "pigbt"):
            return ""  # each instance gets its own parts
        if kind == "vdmos":
            # Left out, these are 0 in LTspice, but 1.4 nF and more in ngspice.
            missing = [f"{key}={value}" for key, value in _VDMOS_DEFAULTS.items() if key not in found.values]
            if missing:
                line = f"{line.rstrip(' )') if '(' in line else line + '('} {' '.join(missing)})"
        if not _is_ideal(found):
            return f".model {found.name} {line.split(None, 2)[2]}" if found.name != name else line
        return ""  # nothing is left that uses it

    # -- elements --------------------------------------------------------------- #

    def _element(self, line: str) -> None:
        kind = line[0].lower()
        change = {
            "r": self._passive, "c": self._passive, "l": self._passive, "v": self._source, "i": self._source,
            "b": self._behavioral, "e": self._controlled, "g": self._controlled, "d": self._diode, "a": self._special,
            "s": self._switch, "k": self._coupling, "q": self._transistor, "m": self._field_effect, "j": self._field_effect,
            "z": self._gated,
        }.get(kind)  # fmt: skip
        if change is None:
            self._out.append(self._in_braces(line))
        else:
            change(line)

    def _node(self, suffix: str) -> str:
        return f"{self._name}#{suffix}"

    def _passive(self, line: str) -> None:
        kind, native = line[0].lower(), _NATIVE[line[0].lower()]
        tokens = split_tokens(line)
        if len(tokens) > 3 and tokens[3].lower() in self._parameters and self._model_of(tokens[3], native_kinds(kind)) is None:
            tokens[3] = f"{{{tokens[3]}}}"  # QSPICE does not ask for braces
            line = " ".join(tokens)
        elif len(tokens) > 3 and (is_formula(tokens[3]) or _INFIX.fullmatch(tokens[3])):
            tokens[3] = _INFIX.sub(_plain_number, tokens[3]) if _INFIX.fullmatch(tokens[3]) else f"{{{tokens[3]}}}"
            line = " ".join(tokens)
        if len(tokens) < 4 or not any(re.search(r"[={']|^noiseless$", token, re.I) for token in tokens[3:]):
            self._out.append(line)
            return
        name, start, end = tokens[:3]
        kept, extra, unknown = [], dict[str, str](), []
        for token in tokens[3:]:
            key, equals, value = token.partition("=")
            key = key.strip().lower()
            if key == "noiseless":
                self._note(f"{name}: the noise of parts marked noiseless is included", False)
            elif not equals or not re.fullmatch(r"[a-z_]\w*", key):
                kept.append(self._in_braces(token))
            elif key in _PARASITES and kind != "r":
                extra[key] = self._in_braces(value)
            elif (kind, key) in (("r", "r"), ("c", "q"), ("c", "c"), ("l", "l")):
                kept.append(self._formula(key, value, start, end))
            elif key in native:
                kept.append(self._in_braces(token))
            elif key == "flux":
                self._note("inductors given by their flux are not supported")
                kept.append(token)
            else:
                unknown.append(key)
        if unknown:
            self._note(f"{name}: not simulated: {', '.join(unknown)}", False)
        if not any(not _is_zero(value) for value in extra.values()):
            self._out.append(" ".join([name, start, end, *kept]))
            return
        multiplier = next((token[2:] for token in kept if token.lower().startswith("m=")), "")
        inside = start
        series = [("rser", "R", "s"), ("lser", "L", "l")] if kind == "c" else [("rser", "R", "s")]
        added = []
        for key, letter, suffix in series:
            if key in extra and not _is_zero(extra[key]):
                node = self._node(suffix)
                added.append(f"{letter}_{name}_{key} {inside} {node} {_divided(extra[key], multiplier)}")
                if key == "lser" and "rlshunt" in extra and not _is_zero(extra["rlshunt"]):
                    added.append(f"R_{name}_rlshunt {inside} {node} {_divided(extra['rlshunt'], multiplier)}")
                inside = node
        self._out.append(" ".join([name, inside, end, *kept]))
        self._out += added
        self._across(extra, start, end, multiplier)

    def _across(self, extra: dict[str, str], start: str, end: str, multiplier: str = "") -> None:
        """Add the parasites that are parallel to a whole element."""
        if "rpar" in extra and not _is_zero(extra["rpar"]):
            self._out.append(f"R_{self._name}_rpar {start} {end} {_divided(extra['rpar'], multiplier)}")
        if "cpar" in extra and not _is_zero(extra["cpar"]):
            times = f"{{({_inner(extra['cpar'])})*({_inner(multiplier)})}}" if multiplier else extra["cpar"]
            self._out.append(f"C_{self._name}_cpar {start} {end} {times}")

    def _formula(self, key: str, value: str, start: str, end: str) -> str:
        """Return a value that is given by a formula, as in ``R=1k*V(a)``."""
        if _NUMBER.fullmatch(value) or value[0] in "{'" and not _has_signals(value):
            return self._in_braces(value) if key != "q" else f"{key}={value}"
        formula = _inner(value)
        if key == "q":  # x is the voltage across the capacitor
            formula = re.sub(r"(?<![\w.])x(?![\w(])", f"V({start},{end})", formula, flags=re.IGNORECASE)
        return f"{key}='{self._expression(formula, True)}'"

    def _source(self, line: str) -> None:
        tokens = split_tokens(self._in_braces(line))
        if len(tokens) < 4:
            self._out.append(line)
            return
        if is_formula(tokens[3]):
            tokens[3] = f"{{{self._expression(tokens[3], False)}}}"
            line = " ".join(tokens)
        extra: dict[str, str] = {}
        sound: dict[str, str] = {}
        kept = []
        is_load = False
        for token in tokens[3:]:
            key, equals, value = token.partition("=")
            if equals and key.lower() in ("wavefile", "chan"):
                sound[key.lower()] = value.strip("\"'{}")
            elif equals and key.lower() in ("trigger", "tripdv", "tripdt"):
                if key.lower() == "trigger":
                    self._note("trigger= is not supported for sources, and is left out")
            elif equals and key.lower() in _PARASITES:
                extra[key.lower()] = value
            elif line[0] in "iI" and token.lower() == "load":
                is_load = True
            else:
                kept.append(token)
        name, start, end = tokens[:3]
        text = _repeated_pwl(" ".join(kept))
        if "wavefile" in sound and (signal := self._sound(sound)):
            if line[0] in "iI":
                self._out.append(f"B_{name} {start} {end} I=V({signal})")
                self._across(extra, start, end)
                return
            inside = self._node("p")
            self._out += [f"{name} {start} {inside} DC 0 {text}".rstrip(), f"B_{name} {inside if 'rser' not in extra else self._node('s')} {end} V=V({signal})"]
            if "rser" in extra:
                self._out.append(f"R_{name}_rser {inside} {self._node('s')} {extra['rser']}")
            self._across(extra, start, end)
            return
        if is_load and len(kept) == 1 and not extra:  # a load lets go below half a volt
            drop = f"V({start},{end})/0.5"
            self._out.append(f"B_{name} {start} {end} I=({_inner(kept[0])})*(1-(1-min(max({drop},0),1))**2)")
            return
        if is_load:
            self._note("load is ignored: the source also draws current without a voltage")
        if not extra and text == " ".join(tokens[3:]):
            self._out.append(self._in_braces(line))
            return
        inside = start
        if "rser" in extra and not _is_zero(extra["rser"]):
            inside = self._node("s")
        self._out.append(f"{name} {inside} {end} {text}".rstrip())
        if inside != start:
            self._out.append(f"R_{name}_rser {start} {inside} {extra['rser']}")
        self._across(extra, start, end)

    def _sound(self, settings: dict[str, str]) -> str:
        """Read the sound file of a source; returns the node that follows it, or nothing if that fails."""
        name = settings["wavefile"].replace("\\", "/")
        path = next((folder / name for folder in self._folders if (folder / name).is_file()), Path(name))
        try:
            samples = sound_samples(path, int(settings.get("chan", "0") or 0))
        except (OSError, ValueError) as exc:
            reason = "the file was not found" if isinstance(exc, FileNotFoundError) else str(exc)
            self._note(f"wavefile={name}: {reason}, so the source gives nothing")
            return ""
        if samples.is_cut:
            self._note(f"wavefile={name}: only the first {samples.seconds:.3g} s of the sound are used")
        self._fastest = max(self._fastest, samples.rate)
        node = self._node("w")
        self._out += [
            f"A_{self._name}_w %v([{node}]) M_{self._name}_w",
            f".model M_{self._name}_w filesource(file=\"{samples.path.as_posix()}\" amploffset=[0] amplscale=[1]"
            " timeoffset=0 timescale=1 timerelative=false amplstep=false)",
        ]
        return node

    def _follow_sound(self) -> None:
        """Keep the time steps so short that no sample is skipped."""
        if not self._fastest:
            return
        from core.models import parse_spice_value  # which itself needs this module

        longest = 1 / self._fastest
        for index, line in enumerate(self._out):
            words = line.split()
            if not words or words[0].casefold() != ".tran" or len(words) < 3:
                continue
            tail = [word for word in words[3:] if word.casefold() == "uic"]
            numbers = [word for word in words[3:] if word.casefold() != "uic"]
            try:
                given = parse_spice_value(numbers[1]) if len(numbers) > 1 else 0.0
            except ValueError:
                continue
            if not 0 < given <= longest:
                self._out[index] = " ".join([*words[:3], numbers[0] if numbers else "0", f"{longest:.6g}", *tail])

    def _behavioral(self, line: str) -> None:
        match = re.match(r"(\S+\s+\S+\s+\S+)\s+([VIRP])\s*=\s*(.*)$", line, re.IGNORECASE)
        if match is None:
            self._out.append(line)
            return
        head, kind = match.group(1), match.group(2).upper()
        formula = re.sub(r"\s+(?:nojacob|noiseless)\b(\s*=\s*\S+)?", "", match.group(3), flags=re.IGNORECASE)
        name, start, end = head.split()
        options, extra, transfer = list[str](), dict[str, str](), ""
        if found := re.search(r"\s+laplace\s*=\s*(.*)$", formula, re.IGNORECASE):
            formula, transfer = formula[: found.start()], _transfer(found.group(1))
        while option := _OPTION_RE.search(formula):
            key, value = option.group(1).lower(), option.group(2)
            formula = formula[: option.start()].rstrip()
            if key in ("rpar", "cpar"):
                extra[key] = value
            elif key in _BEHAVIORAL_NATIVE:
                options.insert(0, f"{key}={value}")
        formula = self._expression(_inner(formula), True)
        if transfer and (output := self._filter(transfer, f"B_{name}_in {{}} 0 V={formula}")):
            formula = f"V({output})"
        if kind in "RP":
            formula = f"V({start},{end})/({formula})" if kind == "R" else f"({formula})/V({start},{end})"
            kind = "I"
        self._out.append(" ".join([f"{name} {start} {end} {kind}={formula}", *options]))
        self._across(extra, start, end)

    def _controlled(self, line: str) -> None:
        if found := _LAPLACE_RE.match(line):
            head, plus, minus, rest = found.groups()
            output = self._filter(_transfer(rest), f"E_{self._name}_in {{}} 0 {plus} {minus} 1")
            self._out.append(f"{head} {output} 0 1" if output else f"{head} {plus} {minus} 1")
            return
        line = re.sub(r"\s+noiseless\s*$", "", line, flags=re.IGNORECASE)
        if line[0] in "gG" and (one_way := _ONE_WAY_RE.match(line)):
            head, plus, minus, gain, rest = one_way.groups()
            options = {key.lower(): value for key, value in split_parameters(split_tokens(rest))[1].items()}
            direction = _inner(options.get("dir", "0"))
            if _is_zero(direction):
                self._out.append(f"{head} {plus} {minus} {self._in_braces(gain)}")
                return
            sign, side = ("-", "min") if direction.startswith("-") else ("", "max")
            formula = f"{side}(V({plus},{minus})-({options.get('vto', '0')}),0)"
            self._out.append(f"{head} value={{{sign}({_inner(self._in_braces(gain))})*{formula}*{formula}}}")
            return
        table = re.match(r"(\S+\s+\S+\s+\S+)\s+([^\s{(]+)\s+([^\s{(]+)\s+(?:table|tbl)\s*=?\s*\((.*)\)\s*$", line, re.I)
        if table is not None:
            points = _points(table.group(4))
            value = self._expression(_table([f"V({table.group(2)},{table.group(3)})", *points]), True)
            self._out.append(f"{table.group(1)} value={{{value}}}")
            return
        match = re.match(r"(\S+\s+\S+\s+\S+)\s+value\s*=?\s*(.*)$", line, re.IGNORECASE)
        if match is None:
            self._out.append(self._in_braces(line))
            return
        formula = match.group(2).strip()
        if formula[:1] == "{" and (end := closing(formula, 0)) > 0:
            formula, rest = formula[1:end], formula[end + 1 :]
        else:
            formula, rest = _inner(formula), ""
        self._out.append(f"{match.group(1)} value={{{self._expression(formula, True)}}}{rest}")

    def _filter(self, transfer: str, source: str) -> str:
        """Add a transfer function; ``source`` is a line that feeds the node ``{}``. Returns the output."""
        start = self._node("in")
        try:
            lines, output = circuit(self._expression(transfer, False), self._name, start, self._node("s"))
        except LaplaceError as exc:
            self._note(f"{self._name}: the Laplace expression is ignored: {exc}")
            return ""
        self._out += [source.format(start), *lines]
        return output

    def _ammeters(self, tokens: list[str], pins: str) -> None:
        """Put a source in front of each pin whose current is used in a formula."""
        for index, pin in enumerate(pins, start=1):
            if (self._scope, tokens[0].lower(), pin) in self._measured:
                inside = self._node(pin)
                self._out.append(f"V_{tokens[0]}_{pin} {tokens[index]} {inside} 0")
                tokens[index] = inside

    def _field_effect(self, line: str) -> None:
        line = self._in_braces(line)
        tokens = split_tokens(line)
        before = list(tokens)
        self._ammeters(tokens, "dgs")
        self._out.append(line if tokens == before else " ".join(tokens))

    def _gated(self, line: str) -> None:
        """Make an IGBT of a MOSFET that drives a wide PNP transistor."""
        tokens = split_tokens(self._in_braces(line))
        found = self._model_of(tokens[4], ("nigbt", "pigbt")) if len(tokens) > 4 else None
        if found is None:
            self._ammeters(tokens, "dgs")
            self._out.append(" ".join(tokens))
            return
        name, collector, gate, emitter = tokens[:4]
        self._note(f"{name}: the IGBT is an approximation; its switching losses are not exact", False)
        value = {key: _inner(found.values.get(key, default)) for key, default in _IGBT_DEFAULTS.items()}
        area = _inner(next((t[5:] for t in tokens[5:] if t.lower().startswith("area=")), value["area"]))
        # The holes spread through the base, which some of them do not get through.
        spread = f"(2*0.02585*({value['mun']})*({value['mup']})*1e-4/(({value['mun']})+({value['mup']})))"
        length = f"(({value['wb']})/sqrt({spread}*({value['tau']})))"
        gain = f"max(2/(exp({length})+exp(-{length})-2),0.01)"
        n, p, sign = ("pnp", "nchan", "") if found.kind == "nigbt" else ("npn", "pchan", "-")
        inside, mos, wide = self._node("b"), f"{name}#mos", f"{name}#bjt"
        self._out += [
            f"M_{name} {inside} {gate} {emitter} {mos}", f"Q_{name} {emitter} {inside} {collector} {wide}",
            f"R_{name}_b {inside} {collector} 1meg",
            f".model {mos} vdmos({p} vto={{{sign}({value['vt']})}} kp={{{value['kp']}}} cgs={{({value['cgs']})*({area})*1e4}}"
            f" cgdmax={{({value['coxd']})*({value['agd']})*1e4}} cgdmin={{0.02*({value['coxd']})*({value['agd']})*1e4}} a=0.5"
            " cjo=0 is=1e-14)",
            f".model {wide} {n}(is=1e-14 bf={{{gain}}} tf={{({value['tau']})/{gain}}} br=0.01)",
        ]  # fmt: skip

    def _diode(self, line: str) -> None:
        line = self._in_braces(line)
        tokens = split_tokens(line)
        found = self._model_of(tokens[3], ("d",)) if len(tokens) > 3 else None
        if found is not None and found.name.lower() != tokens[3].lower():
            tokens[3] = found.name
            line = " ".join(tokens)
        if found is None or not _is_ideal(found):
            series = next((token for token in tokens[4:] if re.match(r"n=", token, re.IGNORECASE)), None)
            if series is None:
                self._out.append(line)
            else:
                self._in_series([token for token in tokens if token is not series], _inner(series[2:]))
            return
        name, start, end = tokens[:3]
        values, node = found.values, self._node("a")
        on, off = values.get("ron", "1"), values.get("roff", "1e12")
        forward = _bent(f"V({node},{end})-({values.get('vfwd', '0')})", values.get("epsilon", "0"))
        forward = _saturated(f"{forward}/({on})", values.get("ilimit"))
        leaking = f"min(V({node},{end}),({values.get('vfwd', '0')}))"
        if "vrev" in values:
            leaking = f"max({leaking},-({values['vrev']}))"
        current = f"{leaking}/({off})+{forward}"
        if "vrev" in values:
            reverse = _bent(f"V({end},{node})-({values['vrev']})", values.get("revepsilon", "0"))
            current += "-" + _saturated(f"{reverse}/({values.get('rrev', on)})", values.get("revilimit"))
        if len(tokens) > 4:
            self._note(f"{name}: not simulated for an ideal diode: {' '.join(tokens[4:])}")
        self._metered.add((self._scope, name.lower()))
        self._out += [f"V_{name} {start} {node} 0", f"B_{name} {node} {end} I={self._expression(current, True)}"]

    def _in_series(self, tokens: list[str], count: str) -> None:
        """Make a chain of equal diodes."""
        name, start, end = tokens[:3]
        if not count.isdigit() or not 0 < int(count) <= 64:
            self._note(f"{name}: N={count} is not supported; one diode is simulated")
            count = "1"
        nodes = [start, *(self._node(str(index)) for index in range(1, int(count))), end]
        for index, (a, b) in enumerate(zip(nodes, nodes[1:])):
            self._out.append(" ".join([f"D_{name}_{index}" if index else name, a, b, *tokens[3:]]))

    def _coupling(self, line: str) -> None:
        """Give coupled inductors their full names; LTspice also takes them without the L."""
        words = self._in_braces(line).split()
        names = [word if (self._scope, word.lower()) in self._inductors else f"L_{word}" for word in words[1:-1]]
        known = all((self._scope, name.lower()) in self._inductors for name in names)
        self._out.append(" ".join([words[0], *names, words[-1]]) if known and names != words[1:-1] else line)

    def _transistor(self, line: str) -> None:
        """Name the area, without which ngspice takes five words for five nodes."""
        tokens = split_tokens(self._in_braces(line))
        before = list(tokens)
        self._ammeters(tokens, "cbe")
        if tokens != before:
            line = " ".join(tokens)
        if len(tokens) > 6 and _NUMBER.fullmatch(tokens[6]) and self._model_of(tokens[5], _BIPOLAR):
            tokens[6] = f"area={tokens[6]}"
            self._out.append(" ".join(tokens))
        else:
            self._out.append(self._in_braces(line))

    def _switch(self, line: str) -> None:
        """Replace a switch with a gradual transition, a voltage drop or a current limit."""
        tokens = split_tokens(line)
        inline = len(tokens) > 5 and "=" in tokens[5]
        if inline:  # QSPICE does not need a model
            card = _ModelCard("sw", _model_values(" ".join(tokens[5:])), f"{tokens[0]}#model")
            self._models[self._scope, card.name.lower()] = [card]
            tokens = [*tokens[:5], card.name]
            line = " ".join(tokens)
        found = self._model_of(tokens[5], ("sw",)) if len(tokens) > 5 else None
        values = found.values if found is not None else {}
        if found is not None and found.name.lower() != tokens[5].lower():
            tokens[5] = found.name
            line = " ".join(tokens)
        special = {"vser", "ilimit", "level", "epsilon", "oneway"} & values.keys()
        is_smooth = values.get("vh", "").strip("{( ").startswith("-")
        if inline and not is_smooth:
            kept = " ".join(f"{key}={values[key]}" for key in ("ron", "roff", "vt", "vh") if key in values)
            self._out.append(f".model {tokens[5]} sw({kept})")
        if not is_smooth and not special:
            self._out.append(line)
            return
        if not is_smooth:
            self._note(f"{tokens[0]}: {', '.join(sorted(special))} only works for switches with a negative Vh")
            self._out.append(line)
            return
        name, start, end, plus, minus = tokens[:5]
        ammeter = self._node("a")
        self._metered.add((self._scope, name.lower()))
        self._out.append(f"V_{name} {start} {ammeter} 0")
        start = ammeter
        on, off = values.get("ron", "1"), values.get("roff", "1e12")
        across = f"(V({plus},{minus})-({values.get('vt', '0')}))/abs({values['vh']})"
        if _inner(values.get("level", "1")) == "2":
            part = f"(0.5+atan({across})/3.141592653589793)"
        else:
            limited = f"min(max({across},-1),1)"
            part = f"(0.5+0.75*{limited}-0.25*({limited})**3)"
        conductance = f"exp({part}*ln(({off})/({on})))/({off})"
        drop, series = f"V({start},{end})", values.get("vser", "0")
        has_drop = not _is_zero(series) or "oneway" in values
        if has_drop:  # such a switch only lets current through from the second pin
            drop = _bent(f"V({end},{start})-({series})", values.get("epsilon", "0"))
        current = f"{drop}*{conductance}"
        if _inner(values.get("level", "1")) == "2":
            current = _saturated(current, values.get("ilimit"))
        elif "ilimit" in values:
            current = f"min(max({current},-({values['ilimit']})),({values['ilimit']}))"
        if has_drop:
            current = f"V({start},{end})*1e-12-({current})"
        self._out.append(f"B_{name} {start} {end} I={self._expression(current, True)}")

    # -- the A devices of LTspice ----------------------------------------------- #

    def _special(self, line: str) -> None:
        tokens = split_tokens(line)
        if len(tokens) < 10 or "[" in line or tokens[9].lower() not in _SPECIAL:
            self._out.append(line)  # made for ngspice
            return
        name, nodes, kind = tokens[0], tokens[1:9], tokens[9].lower()
        if kind == "ota":
            self._amplifier(name, nodes, tokens[10:])
            return
        if kind == "varistor":
            if any(token.lower().startswith("table") for token in tokens[10:]):
                self._note(f"{name}: the table of a varistor is not supported, and is ignored")
            _, given = split_parameters(tokens[10:])
            clamp = {key.lower(): value for key, value in given.items()}.get("rclamp", "1")
            level, drop = f"abs(V({nodes[0]},{nodes[1]}))", f"V({nodes[6]},{nodes[7]})"
            current = f"(max({drop}-{level},0)+min({drop}+{level},0))/({clamp})"
            self._out.append(f"B_{name} {nodes[6]} {nodes[7]} I={current}")
            return
        _, params = split_parameters(tokens[10:])
        values = {key.lower(): _inner(value) for key, value in params.items()}
        common = nodes[7] if not nodes[7].upper().startswith("NC_") else "0"
        high, low = values.get("vhigh", "1"), values.get("vlow", "0")
        middle = values.get("ref", f"(({high})+({low}))/2")

        def voltage(node: str) -> str:
            return f"V({node})" if common == "0" else f"V({node},{common})"

        def is_used(index: int) -> bool:
            return nodes[index] not in ("0", common) and not nodes[index].upper().startswith("NC_")

        if kind in _HOLDING:
            low_side = common if common != "0" else "0"
            wired = [voltage(node) if is_used(index) else "" for index, node in enumerate(nodes)]
            self._holding(kind, name, nodes, values, wired, low_side)
            return
        state = f"V({self._node('q')})>0.5"
        inputs = [f"({voltage(nodes[index])}>{middle})" for index in range(5) if is_used(index)]
        first = f"({voltage(nodes[0])}>{middle})"
        if kind == "counter":
            condition = self._counted(name, f"{voltage(nodes[0])}-({middle})", values)
        elif kind == "schmitt":
            level = voltage(nodes[0]) + (f"-{voltage(nodes[1])}" if is_used(1) else "")
            trip, width = values.get("vt", "0.5"), values.get("vh", "0")
            condition = f"{level}>({trip})+({state} ? -({width}) : ({width}))"
        elif kind == "srflop":
            condition = f"{first} ? 1 : ({voltage(nodes[1])}>{middle} ? 0 : ({state}))"
        elif kind == "dflop":
            clock = f"{voltage(nodes[2])}>{middle}"
            master = f"V({self._node('m')})>0.5"
            self._out.append(f"B_{name}_m {self._node('n')} 0 V={clock} ? ({master}) : {first}")
            self._out += [f"R_{name}_m {self._node('n')} {self._node('m')} 1k", f"C_{name}_m {self._node('m')} 0 0.2p"]
            condition = f"{clock} ? ({master}) : ({state})"
            for index, forced in ((4, 0), (3, 1)):
                if is_used(index):
                    condition = f"{voltage(nodes[index])}>{middle} ? {forced} : ({condition})"
        elif not inputs:
            condition = "0"
        elif kind == "xor":
            condition = f"({'+'.join(inputs)})==1"
        else:
            condition = (" || " if kind == "or" else " && ").join(inputs)
        self._gate_output(name, nodes, values, condition, common, high, low)

    def _counted(self, name: str, clock: str, values: dict[str, str]) -> str:
        """Divide a clock, and return the condition for a high output."""
        cycles = values.get("cycles", "2")
        if "pseudo" in values or not cycles.isdigit():
            self._note(f"{name}: only counters with a fixed number of cycles are supported")
            cycles = cycles if cycles.isdigit() else "2"
        if int(cycles) < 2:
            return f"{clock}>0"
        try:
            share = float(values.get("duty", "0.5"))
        except ValueError:
            share = 0.5
        high = min(max(round(share * int(cycles)), 1), int(cycles) - 1)
        node, model = self._node, f"{name}#"
        self._out += [
            f"B_{name}_c {node('c')} 0 V={clock}",
            f"A_{name}_a [{node('c')}] [{node('cd')}] {model}adc", f".model {model}adc adc_bridge(in_low=-1m in_high=1m)",
            f"A_{name}_f {node('cd')} {node('cq')} {model}div",
            f".model {model}div d_fdiv(div_factor={cycles} high_cycles={high} i_count=1 rise_delay=1n fall_delay=1n)",
            f"A_{name}_b [{node('cq')}] [{node('ca')}] {model}dac",
            f".model {model}dac dac_bridge(out_low=0 out_high=1 t_rise=1n t_fall=1n)",
        ]  # fmt: skip
        return f"V({node('ca')})>0.5"

    def _holding(
        self, kind: str, name: str, nodes: Sequence[str], values: dict[str, str], wired: Sequence[str], common: str
    ) -> None:
        """Make the sample-and-hold, the modulator or the phase detector.

        ``wired`` has the voltage of each terminal, or nothing if it is not in use.
        """
        node, output = self._node, nodes[6]
        high, low = values.get("vhigh", "10"), values.get("vlow", "-10")
        middle = values.get("ref", "0.5")
        rout = f"{{{values.get('rout', '1')}}}"
        if kind == "samplehold":
            signal = f"({wired[0] or '0'})-({wired[1] or '0'})"
            kept = f"V({node('q')})"
            if wired[3]:  # follows while S/H is high
                self._out.append(f"B_{name}_h {node('h')} 0 V={wired[3]}>{middle} ? {signal} : {kept}")
            else:  # takes the value at a rising edge of the clock
                clock = f"{wired[2] or '0'}>{middle}"
                self._out.append(f"B_{name}_m {node('n')} 0 V={clock} ? V({node('m')}) : {signal}")
                self._out += [f"R_{name}_m {node('n')} {node('m')} 1k", f"C_{name}_m {node('m')} 0 1p"]
                self._out.append(f"B_{name}_h {node('h')} 0 V={clock} ? V({node('m')}) : {kept}")
            self._out += [f"R_{name}_h {node('h')} {node('q')} 1k", f"C_{name}_h {node('q')} 0 1p"]
            self._out.append(f"B_{name}_o {node('o')} {common} V=min(max({kept},{low}),{high})")
            self._out.append(f"R_{name}_o {node('o')} {output} {rout}")
        elif kind.startswith("modulat"):
            space, mark = values.get("space", "0"), values.get("mark", "1")
            speed = f"({space})+(({mark})-({space}))*({wired[0] or '0'})"
            phase = self._memory("idt", [f"6.283185307179586*({speed})"])
            for index, wave in ((6, "sin"), (5, "cos")):
                if wired[index]:
                    self._out.append(f"B_{name}_{wave} {node(wave)} {common} V=({wired[1] or '1'})*{wave}({phase})")
                    self._out.append(f"R_{name}_{wave} {node(wave)} {nodes[index]} {{{values.get('rout', '1')}}}")
        else:
            model = f"{name}#"
            edge = f"clk_delay=1n reset_delay=1n rise_delay=1n fall_delay=1n ic=0"
            for pin, source, state in (("a", wired[0], "up"), ("b", wired[1], "dn")):
                self._out.append(f"B_{name}_{pin} {node(pin)} 0 V=({source or '0'})-({middle})")
                self._out.append(f"A_{name}_{state} {node('one')} {node(pin + 'd')} null {node('r')} {node(state)} null {model}dff")
            self._out += [
                f"A_{name}_1 {node('one')} {model}one", f".model {model}one d_pullup",
                f"A_{name}_i [{node('a')} {node('b')}] [{node('ad')} {node('bd')}] {model}adc",
                f".model {model}adc adc_bridge(in_low=-1m in_high=1m)", f".model {model}dff d_dff({edge})",
                f"A_{name}_r [{node('up')} {node('dn')}] {node('r')} {model}and",
                f".model {model}and d_and(rise_delay=1n fall_delay=1n)",
                f"A_{name}_o [{node('up')} {node('dn')}] [{node('ua')} {node('da')}] {model}dac",
                f".model {model}dac dac_bridge(out_low=0 out_high=1 t_rise=1n t_fall=1n)",
                f"B_{name}_o {common} {output} I=({values.get('iout', '10u')})*(V({node('ua')})-V({node('da')}))",
            ]  # fmt: skip
            for key, side in (("vhigh", "max"), ("vlow", "min")):
                if key in values:
                    self._out.append(f"B_{name}_{key} {output} {common} I={side}(V({output},{common})-({values[key]}),0)")

    def _amplifier(self, name: str, nodes: Sequence[str], options: Sequence[str]) -> None:
        """Make a transconductance amplifier, the heart of most models of op-amps."""
        values, points = dict[str, str](), list[str]()
        for token in options:
            key, _, value = token.partition("=")
            if key.lower().startswith("table"):
                points = _points(token[token.find("(") + 1 : token.rfind(")")])
            else:
                values[key.strip().lower()] = value or "1"
        if values.keys() & {"en", "enk", "in", "ink", "incm", "incmk"}:
            self._note(f"{name}: the noise of the amplifier is not simulated", False)
        common = nodes[7] if not nodes[7].upper().startswith("NC_") else "0"
        plus, minus = (common if node.upper().startswith("NC_") else node for node in (nodes[1], nodes[0]))
        source = values.get("isrc", values.get("isource", values.get("iout", "10u")))
        sink = values.get("isink", f"-({values.get('iout', '10u')})")
        difference = f"(V({plus},{minus})+({values.get('ref', '0')}))"
        wanted = f"({values.get('g', '1')})*{difference}"
        if points:
            current = _table([difference, *points])
        elif "linear" in values:
            current = wanted
        elif "asym" in values:
            current = f"({wanted}>0 ? ({source})*tanh({wanted}/({source})) : ({sink})*tanh({wanted}/({sink})))"
        else:
            middle, half = f"(({source})+({sink}))/2", f"((({source})-({sink}))/2)"
            current = f"({middle}+{half}*tanh({wanted}/{half}))"
        if not points and _is_zero(values.get("g", "1")):
            return
        for index, sign in ((6, ""), (5, "-")):
            node = nodes[index]
            if node in ("0", common) or node.upper().startswith("NC_"):
                continue
            self._out.append(f"B_{name}_{index} {common} {node} I={sign}{self._expression(current, True)}")
            for key, default, side in (("vhigh", "2", "max"), ("vlow", "0", "min")):
                limit = values.get(key, default)
                if not re.fullmatch(r"[-+]?\d+(\.\d*)?e\+?\d\d+", limit, re.IGNORECASE):  # 1e308 is no limit
                    self._out.append(f"B_{name}_{key} {node} {common} I={side}(V({node},{common})-({limit}),0)")
            if "rout" in values:
                self._out.append(f"R_{name}_{index} {node} {common} {values['rout']}")
            if "cout" in values and not _is_zero(values["cout"]):
                self._out.append(f"C_{name}_{index} {node} {common} {values['cout']}")

    def _gate_output(
        self, name: str, nodes: Sequence[str], values: dict[str, str], condition: str, common: str, high: str, low: str
    ) -> None:
        """Turn a logic value into the two outputs, with delay and finite edges."""
        before, after = self._node("d"), self._node("q")
        self._out.append(f"B_{name}_d {before} 0 V=({condition}) ? 1 : 0")
        rise = values.get("tau") or (f"({values['trise']})/2.2" if not _is_zero(values.get("trise", "0")) else "1n")
        if not _is_zero(values.get("td", "0")):
            delayed = self._node("t")
            self._out.append(f"T_{name}_td {before} 0 {delayed} 0 Z0=1k TD={{{values['td']}}}")
            self._out.append(f"R_{name}_td {delayed} 0 1k")
            before = delayed
        self._out.append(f"B_{name}_e {self._node('e')} 0 V=V({before})")
        self._out.append(f"R_{name}_q {self._node('e')} {after} 1k")
        self._out.append(f"C_{name}_q {after} 0 {{({rise})/1k}}")
        for index, on, off, suffix in ((6, high, low, "o"), (5, low, high, "i")):
            node = nodes[index]
            if node != common and node != "0" and not node.upper().startswith("NC_"):
                inside = self._node(suffix)
                self._out.append(f"B_{name}_{suffix} {inside} {common} V=({off})+(({on})-({off}))*V({after})")
                resistance = f"{{{values.get('rout', '1')}}}"
                if "rhigh" in values or "rlow" in values:
                    up, down = (values.get(key, values.get("rout", "1")) for key in ("rhigh", "rlow"))
                    up, down = (up, down) if index == 6 else (down, up)
                    resistance = f"R='V({after})>0.5 ? ({up}) : ({down})'"
                self._out.append(f"R_{name}_{suffix} {inside} {node} {resistance}")
        if "cout" in values and not _is_zero(values["cout"]):
            self._out += [f"C_{name}_{n} {nodes[n]} {common} {{{values['cout']}}}" for n in (5, 6) if nodes[n] != common]

    # -- expressions ------------------------------------------------------------ #

    def _in_braces(self, text: str) -> str:
        """Translate the expressions between braces and single quotes."""
        result, position = "", 0
        while match := re.search(r"[{']", text[position:]):
            start = position + match.start()
            end = closing(text, start) if text[start] == "{" else text.find("'", start + 1)
            if end < 0:
                break
            inside = text[start + 1 : end]
            result += text[position : start + 1] + self._expression(inside, _has_signals(inside)) + text[end]
            position = end + 1
        return result + text[position:]

    def _expression(self, text: str, has_signals: bool) -> str:
        """Translate the functions and operators; ``has_signals`` if it may use voltages."""

        def change(name: str, arguments: list[str]) -> str | None:
            if name in self._functions:
                return None
            if not has_signals and len(arguments) == 1 and name in ("u", "uramp"):
                x = arguments[0]
                return f"(({x})>0 ? 1 : 0)" if name == "u" else f"max(({x}),0)"
            if has_signals and name in _WITH_MEMORY:
                return self._memory(name, arguments)
            rule = _FUNCTIONS.get((name, len(arguments)))
            if rule is not None:
                return rule(*arguments)
            if name in ("id", "ig", "is", "ic", "ib", "ie") and len(arguments) == 1 and has_signals:
                part = arguments[0].strip()
                if (self._scope, part.lower(), name[1]) in self._measured and part[:1].lower() in "mjqz":
                    return f"I(V_{part}_{name[1]})"
            if name in ("table", "tbl") and len(arguments) >= 3 and len(arguments) % 2:
                return _table(arguments)
            if name in _UNSUPPORTED or has_signals and name in ("id", "ig", "is", "ic", "ib", "ie"):
                self._note(f"the function {name}() is not supported")
            return None

        text = map_calls(text, change, _OPAQUE)
        if "^" in text and re.search(r"[<>!&|~]|\b(?:buf|inv)\b|==", text):
            self._note("^ is taken as a power, as in PSpice; for XOR write a != b")
        if not has_signals and "pi" not in self._constants:
            text = re.sub(r"(?<![\w.])pi(?![\w(=]|\s*=[^=])", "3.141592653589793", text, flags=re.IGNORECASE)
        text = re.sub(r"(?<!&)&(?!&)", " && ", text)
        text = re.sub(r"(?<!\|)\|(?!\|)", " || ", text)
        text = text.replace("~", "!")
        if not has_signals:  # "1." is understood in most places, but not in all
            text = re.sub(r"(?<![\w.])(\d+)\.(?![\w.])", r"\1", text)
        if has_signals and "temp" not in self._constants:
            text = re.sub(r"(?<![\w.])temp(?![\w(=])", "temper", text, flags=re.IGNORECASE)
        return text

    def _memory(self, name: str, arguments: list[str]) -> str | None:
        """Make a circuit for a function that depends on the past."""
        self._helpers += 1
        node, helper = self._node(f"h{self._helpers}"), f"{self._name}_h{self._helpers}"
        if name in ("idt", "sdt"):
            # The charge of 1 F; nothing flows while the operating point is found.
            self._out += [f"B_{helper} 0 {node} I=(time > 0 ? 1 : 0)*({arguments[0]})", f"C_{helper} {node} 0 1"]
            self._out.append(f"R_{helper} {node} 0 1e12")
            return f"(V({node})+({arguments[1]}))" if len(arguments) > 1 else f"V({node})"
        if len(arguments) < 2:
            return None
        end = self._node(f"e{self._helpers}")
        self._out += [f"B_{helper} {node} 0 V={arguments[0]}", f"T_{helper} {node} 0 {end} 0 Z0=1k TD={arguments[1]}"]
        self._out.append(f"R_{helper} {end} 0 1k")
        return f"V({end})"


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #

_MODEL_RE = re.compile(r"\.model\s+(\S+)\s+(\w+)\b\s*(.*)$", re.IGNORECASE)
_SUBCKT_RE = re.compile(r"\s*\.subckt\s+(\S+)", re.IGNORECASE)
_ONE_WAY_RE = re.compile(
    r"(\S+\s+\S+\s+\S+)\s+([^\s({]+)\s+([^\s({]+)\s+(\{[^{}]*\}|[^\s={]+)\s+((?:dir|vto)\s*=.*)$", re.IGNORECASE
)
_VDMOS_DEFAULTS = {"cgs": "0", "cgdmin": "0", "cgdmax": "0", "cjo": "0"}
_INFIX = re.compile(r"(\d+)(meg|[tgkmrunpf])(\d+)[a-z]*", re.IGNORECASE)
_INFIX_VALUE = re.compile(rf"(?<![\w.#]){_INFIX.pattern}(?![\w.#])", re.IGNORECASE)
_INFIX_SETTING = re.compile(rf"(?<==){_INFIX.pattern}(?![\w.#])", re.IGNORECASE)
_PIN_CURRENT_RE = re.compile(r"(?<![\w.])i([dgsbce])\(\s*([mjqz][\w.#]*)\s*\)")
_LAPLACE_RE = re.compile(r"(\S+\s+\S+\s+\S+)\s+(\S+)\s+(\S+)\s+laplace\s*=\s*(.*)$", re.IGNORECASE)
_IGBT_DEFAULTS = {"vt": "4.7", "kp": "0.38", "wb": "9e-5", "tau": "7.1e-6", "mun": "1500", "mup": "450", "area": "1e-5",
                  "agd": "5e-6", "cgs": "1.24e-8", "coxd": "3.5e-8"}  # fmt: skip
_BIPOLAR = ("npn", "pnp", "lpnp")
_OPTION_RE = re.compile(rf"\s+({'|'.join(_BEHAVIORAL)})\s*=\s*(\{{[^{{}}]*\}}|[^\s=]+)\s*$", re.IGNORECASE)
_WITH_MEMORY = frozenset({"idt", "sdt", "delay", "absdelay"})
_UNSUPPORTED = frozenset({"idtmod", "idt", "sdt", "delay", "absdelay", "smallsig"})


@dataclass
class _Subcircuit:
    declared: set[str]  # parameters in its first line
    inside: dict[str, str] = field(default_factory=dict)  # those set with .param


@dataclass(frozen=True)
class _ModelCard:
    kind: str
    values: dict[str, str]
    name: str  # which it gets here; ngspice wants different ones for all


def _plain_number(match: re.Match[str]) -> str:
    """Turn ``4k7`` into ``4.7k``; ngspice would silently take it for 4k."""
    prefix = "" if match.group(2) in "rR" else match.group(2)
    return f"{match.group(1)}.{match.group(3)}{prefix}"


def native_kinds(kind: str) -> tuple[str, ...]:
    """Return the types of model for a resistor, capacitor or inductor."""
    return {"r": ("r", "res"), "c": ("c", "cap"), "l": ("l", "ind")}[kind]


def is_formula(value: str) -> bool:
    """Tell if a value is an expression that lacks its braces, such as ``-x`` or ``220n/2``."""
    if _NUMBER.fullmatch(value) or value[0] in "{'\"" or "=" in value or re.match(r"[A-Za-z]\w*\(", value):
        return False
    return re.fullmatch(r"[\w.()*/+-]*[*/+-][\w.()*/+-]*", value) is not None and re.search(r"[\w)]", value) is not None


def _is_ideal(card: _ModelCard) -> bool:
    return card.kind == "d" and not _IDEAL_DIODE.isdisjoint(card.values) and "is" not in card.values


def _parameters(line: str) -> dict[str, str]:
    """Return what a ``.param`` line sets, by name.

    Values may have spaces in them, and the ``=`` may be missing.
    """
    body = line.split(None, 1)[1] if len(line.split(None, 1)) > 1 else ""
    starts = [match for match in re.finditer(r"([A-Za-z_]\w*)\s*=(?!=)", body) if _depth(body, match.start()) == 0]
    if not starts:
        match = re.match(r"([A-Za-z_]\w*)\s+(\S.*)$", body)
        return {match.group(1): match.group(2)} if match else {}
    ends = [match.start() for match in starts[1:]] + [len(body)]
    return {match.group(1): body[match.end() : end].strip(" ,") for match, end in zip(starts, ends)}


def _model_values(text: str) -> dict[str, str]:
    """Return the parameters of a model; ``ilimit 2n`` is the same as ``ilimit=2n``."""
    text = text.strip()
    if text.startswith("(") and closing(text, 0) == len(text) - 1:
        text = text[1:-1]
    values: dict[str, str] = {}
    name = ""
    for token in split_tokens(text.lstrip("(") if text.count("(") > text.count(")") else text):
        key, equals, value = token.partition("=")
        if name and not equals and _NUMBER.fullmatch(token):
            values[name] = token
            name = ""
        else:
            name = "" if equals else key.lower()
            values[key.lower()] = value.rstrip(",")
    return values


def _depth(text: str, end: int) -> int:
    return text.count("(", 0, end) + text.count("{", 0, end) - text.count(")", 0, end) - text.count("}", 0, end)


def _points(text: str) -> list[str]:
    """Split a table, written with commas, spaces or pairs in brackets."""
    text = text.strip()
    if text.startswith("(") and not text.endswith("}"):
        text = re.sub(r"\)\s*,?\s*\(", ",", text).strip("()")
    return [word for part in split_arguments(text) for word in split_tokens(part)]


def _repeated_definitions(lines: Sequence[str]) -> set[int]:
    """Return the lines of subcircuits that have been defined before."""
    known: set[str] = set()
    skipped: set[int] = set()
    depth = skipping = 0
    for index, line in enumerate(lines):
        if match := _SUBCKT_RE.match(line):
            depth += 1
            if depth == 1 and match.group(1).lower() in known:
                skipping = 1
            known |= {match.group(1).lower()} if depth == 1 else set()
        if skipping:
            skipped.add(index)
        if re.match(r"\.ends\b", line, re.IGNORECASE):
            depth = max(0, depth - 1)
            skipping = skipping if depth else 0
    return skipped


def _has_signals(text: str) -> bool:
    return re.search(r"(?<![\w.])(?:[vi]\s*\(|time\b)", text, re.IGNORECASE) is not None


def _divided(value: str, by: str) -> str:
    return f"{{({_inner(value)})/({_inner(by)})}}" if by else value


def _repeated_pwl(text: str) -> str:
    """Translate a list of points that is repeated for ever."""
    pattern = r"\bpwl\s*\(?\s*repeat\s+forever\s*\(([^()]*)\)\s*endrepeat\s*\)?"
    return re.sub(pattern, r"PWL(\1) r=0", text, flags=re.IGNORECASE)


def _condition(text: str) -> str:
    """Return a condition; in LTspice a number is true above 0.5."""
    return text if re.search(r"[<>!&|~]|==", text) else f"({text})>0.5"


def _bent(drop: str, width: str) -> str:
    """Return a voltage where it is positive, with a gradual start of a given width."""
    positive = f"max({drop},0)"
    if _is_zero(width):
        return positive
    return f"({positive}<({width}) ? {positive}*{positive}/(2*({width})) : {positive}-({width})/2)"


def _saturated(current: str, limit: str | None) -> str:
    return current if limit is None else f"({limit})*tanh({current}/({limit}))"


def _table(arguments: list[str]) -> str:
    """Interpolate between points with nested conditions, constant outside them."""
    x, points = arguments[0], list(zip(arguments[1::2], arguments[2::2]))
    result = f"({points[-1][1]})"
    for (x1, y1), (x2, y2) in reversed(list(zip(points, points[1:]))):
        line = f"({y1})+(({y2})-({y1}))*(({x})-({x1}))/(({x2})-({x1}))"
        result = f"(({x}) < ({x2}) ? {line} : {result})"
    return f"(({x}) < ({points[0][0]}) ? ({points[0][1]}) : {result})"


def _transfer(text: str) -> str:
    """Return a transfer function without what LTspice wants to know about its numerical integration."""
    return _inner(re.sub(r"\s+(?:window|nfft|mtol|noiseless)\b(\s*=\s*\S+)?", "", text, flags=re.IGNORECASE))


def _chance(number: str) -> str:
    """Return a number between 0 and 1 without any pattern, always the same for the same whole number."""
    wave = f"(sin(({number})*12.9898+4.1414)*43758.5453)"
    return f"({wave}-floor({wave}))"


def _wandering(x: str) -> str:
    """Return a value that glides from one random number to the next."""
    part = f"(({x})-floor({x}))"
    first, second = _chance(f"floor({x})"), _chance(f"floor({x})+1")
    return f"({first}+({second}-{first})*{part}*{part}*(3-2*{part}))"


def _uplim(x: str, top: str, zone: str) -> str:
    return f"(min(({x}),({top})-({zone}))+(1-exp(-max(0,({x})-({top})+({zone}))/({zone})))*({zone}))"


def _dnlim(x: str, bottom: str, zone: str) -> str:
    return f"(max(({x}),({bottom})+({zone}))-(1-exp(-max(0,({bottom})+({zone})-({x}))/({zone})))*({zone}))"


_FUNCTIONS: dict[tuple[str, int], Callable[..., str]] = {
    ("if", 3): lambda a, b, c: f"({_condition(a)} ? ({b}) : ({c}))",
    ("limit", 3): lambda x, a, b: f"min(max(({x}),min(({a}),({b}))),max(({a}),({b})))",
    ("uplim", 3): _uplim,
    ("dnlim", 3): _dnlim,
    ("buf", 1): lambda x: f"(({x})>0.5 ? 1 : 0)",
    ("inv", 1): lambda x: f"(({x})>0.5 ? 0 : 1)",
    ("stp", 1): lambda x: f"(({x})>0 ? 1 : 0)",
    ("int", 1): lambda x: f"(({x})>=0 ? floor({x}) : ceil({x}))",
    ("round", 1): lambda x: f"floor(({x})+0.5)",
    ("square", 1): lambda x: f"(({x})*({x}))",
    ("pwrs", 2): lambda x, y: f"(sgn({x})*pwr(abs({x}),({y})))",
    ("hypot", 2): lambda x, y: f"sqrt(({x})*({x})+({y})*({y}))",
    ("atan2", 2): lambda y, x: (
        f"((abs({y})<1e-30) ? (({x})<0 ? 3.141592653589793 : 0)"
        f" : 2*atan((sqrt(({x})*({x})+({y})*({y}))-({x}))/(abs({y})<1e-30 ? 1e-30 : ({y}))))"
    ),
    ("rand", 1): lambda x: _chance(f"floor({x})"),
    ("random", 1): _wandering,
    ("white", 1): lambda x: f"({_wandering(x)}-0.5)",
    ("cbrt", 1): lambda x: f"(sgn({x})*pwr(abs({x}),1/3))",
    ("fabs", 1): lambda x: f"abs({x})",
    ("arccos", 1): lambda x: f"acos({x})",
    ("arcsin", 1): lambda x: f"asin({x})",
    ("arctan", 1): lambda x: f"atan({x})",
    ("mc", 2): lambda x, y: f"aunif(({x}),({x})*({y}))",
    ("flat", 1): lambda x: f"aunif(0,({x}))",
    ("gauss", 1): lambda x: f"agauss(0,({x}),1)",
}

# A file is worth translating if it has any of this.
_FOREIGN = re.compile(
    r"\b(?:if|limit|uplim|dnlim|table|buf|inv|int|round|square|pwrs|hypot|atan2|idt|sdt|delay|mc|flat|white|rand|random|cbrt)\s*\("
    r"|\b(?:rser|rpar|cpar|lser|rlshunt|mfg|vfwd|ron|irms|vser|ilimit|dir|laplace)\s*=|\bi[dgsbce]\(|\bload\b|\bnoiseless\b|\blpnp\b|\b[np]igbt\b|^\s*[eg].*\btable\s*=?\s*\(|^\s*\.param\b"
    r"|\bpi\b|^\s*a\S*\s+(?:\S+\s+){8}[a-z]+"
    r"|^\s*\.(?:backanno|inc)|[^&]&[^&]|[^|]\|[^|]|\bpwl\s*\(?\s*repeat",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class _Library:
    lines: tuple[str, ...]
    names: frozenset[str]  # of its subcircuits
    is_foreign: bool
    is_encrypted: bool = False


def _library(path: Path) -> _Library | None:
    """Return a file of models, or None if it cannot be used here."""
    try:
        status = path.stat()
    except OSError:
        return None
    return _read_library(path, status.st_mtime_ns, status.st_size) if status.st_size <= _MAX_INCLUDE else None


@lru_cache(maxsize=32)
def _read_library(path: Path, _changed: int, _size: int) -> _Library | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"<Binary File>" in data[:64] or b"* Begin:" in data[:4096] and b"LTspice Encrypted File" in data[:4096]:
        return _Library((), frozenset(), True, True)
    text = decode_text(data)
    from core.models import to_spice_ascii  # which itself needs this module

    lines = []
    for line in text.split("\n"):
        match = re.match(r"\s*\.(?:inc|include|lib)\s+(?:[\"']([^\"']+)[\"']|(\S+))\s*$", line, re.IGNORECASE)
        if match and (inner := path.parent / (match.group(1) or match.group(2)).replace("\\", "/")).is_file():
            line = f'.include "{inner.resolve().as_posix()}"'
        elif line.strip().lower() == ".end":
            continue
        if line.strip():
            lines.append(to_spice_ascii(line.rstrip()))
    names = frozenset(match.group(1).lower() for line in lines if (match := _SUBCKT_RE.match(line)))
    return _Library(tuple(lines), names, _FOREIGN.search(text) is not None)
