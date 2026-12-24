"""What in a circuit can do more than be simulated, and whether the user has allowed it.

Code blocks are programs. ngspice has commands of its own too, among them one
that starts other programs, and a netlist or a model file can contain them. The
engine refuses all of this until its exact text has been approved, whoever asks
for the simulation.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from core.errors import NgspiceError
from core.spice_text import decode_text

COMMANDS = "control"
"""Takes the place of a language for commands of ngspice."""

BLOCK_MARK = "*%code "
"""Begins the comment in a netlist that holds a code block."""

_COMMAND_RE = re.compile(r"^[ \t]*\.control\b|^\*#(?!#)|^\*ng_script", re.IGNORECASE | re.MULTILINE)
_PROCESS_RE = re.compile(r"^[^*\n].*\b(?:d_process|d_cosim)\b|^(?:d_process|d_cosim)\b", re.IGNORECASE | re.MULTILINE)
_INCLUDE_RE = re.compile(r"^[ \t]*\.(?:inc|include|lib)[ \t]+(?:\"([^\"\n]+)\"|'([^'\n]+)'|(\S+))", re.IGNORECASE | re.MULTILINE)
_DEEPEST = 20

_approved: set[str] = set()


class NotApprovedError(NgspiceError):
    """The circuit contains something that the user has not allowed."""


@dataclass(frozen=True)
class Finding:
    """Something that needs the approval of the user."""

    mark: str
    title: str
    text: str


def digest(language: str, source: str) -> str:
    """Return the mark by which a source is recognized."""
    return hashlib.sha256(f"{language}\n{source}".encode()).hexdigest()


def approve(marks: Iterable[str]) -> None:
    """Allow sources to be compiled and run in this process, by their marks."""
    _approved.update(marks)


def approved() -> tuple[str, ...]:
    """Return the marks of what may run, for another process."""
    return tuple(sorted(_approved))


def is_approved(mark: str) -> bool:
    """Tell whether a source may run."""
    return mark in _approved


def forget() -> None:
    """Withdraw all approvals."""
    _approved.clear()


def harmless(deck: Sequence[str]) -> list[str]:
    """Return a deck in which no comment is a command.

    ngspice carries out what follows ``*#``, and takes a deck with a certain
    title for a script. Neither is of use here, and people do not expect it.
    """
    lines = [f"* {line[1:]}" if line.startswith("*#") else line for line in deck]
    if lines and lines[0].lstrip().lower().startswith("*ng_script"):
        lines[0] = "Untitled"
    return lines


def findings(deck: Sequence[str]) -> list[Finding]:
    """Return everything in a deck that needs approval, whether it has it or not."""
    from core.code.blocks import LANGUAGES, specs  # which itself needs this module

    found: dict[str, Finding] = {}
    for spec in specs(deck).values():
        mark = digest(spec.language, spec.source)
        found.setdefault(mark, Finding(mark, f"{spec.reference} ({LANGUAGES.get(spec.language, spec.language)})", spec.source))
    commands = _commands([line for line in harmless(deck) if not line.startswith(BLOCK_MARK)])
    if commands:
        mark = digest(COMMANDS, commands)
        found[mark] = Finding(mark, "Commands for ngspice in the circuit", commands)
    for path, text in _included("\n".join(deck)):
        mark = digest(COMMANDS, text)
        found.setdefault(mark, Finding(mark, f"Commands for ngspice in {path.name}", text))
    return list(found.values())


def missing(deck: Sequence[str]) -> list[Finding]:
    """Return what in a deck has not been approved."""
    return [item for item in findings(deck) if not is_approved(item.mark)]


def require_approval(deck: Sequence[str]) -> None:
    """Refuse a deck with anything that has not been approved.

    Raises:
        NotApprovedError: naming what it is.
    """
    if waiting := missing(deck):
        names = ", ".join(item.title for item in waiting)
        raise NotApprovedError(f"the circuit contains code that has not been approved, so it does not run: {names}")


def _commands(lines: Iterable[str]) -> str:
    """Return the control sections, and the models that start programs."""
    found: list[str] = []
    is_inside = False
    for line in lines:
        card = (line.split(None, 1) or [""])[0].lower()
        is_inside = is_inside or card.startswith(".control")
        if is_inside or _PROCESS_RE.match(line):
            found.append(line.strip())
        if card.startswith(".endc"):
            is_inside = False
    return "\n".join(found)


def _included(text: str) -> list[tuple[Path, str]]:
    """Return the included files that contain commands, with those lines."""
    found: dict[Path, str] = {}
    known: set[Path] = set()
    waiting = [(name, 0) for name in _includes(text)]
    while waiting:
        name, depth = waiting.pop()
        path = Path(name)
        try:
            status = path.stat()
        except OSError:
            continue  # ngspice will complain
        if path in known or depth > _DEEPEST:
            continue
        known.add(path)
        commands, others = _scan(path, status.st_mtime_ns, status.st_size)
        if commands:
            found[path] = commands
        waiting += [(str(path.parent / other), depth + 1) for other in others]
    return sorted(found.items())


def _includes(text: str) -> list[str]:
    return ["".join(match.groups("")) for match in _INCLUDE_RE.finditer(text)]


@lru_cache(maxsize=512)
def _scan(path: Path, _stamp: int, _size: int) -> tuple[str, tuple[str, ...]]:
    """Return the commands in a file, and the files it includes."""
    try:
        text = decode_text(path.read_bytes())
    except OSError:
        return "", ()
    text = text.replace("\r\n", "\n")
    commands = ""
    if _COMMAND_RE.search(text) or _PROCESS_RE.search(text):
        lines = text.split("\n")
        commands = "\n".join(filter(None, (_commands(lines), *(line for line in lines if re.match(r"\*#(?!#)|\*ng_script", line, re.IGNORECASE)))))
    return commands, tuple(_includes(text))
