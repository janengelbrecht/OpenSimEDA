"""Writes library/SOURCES.md: where each model of the library is from, and what its source says about copying it.

    python -m tools.library_sources

It needs the folder models/, from which the library was made. It looks for notices at the top of each source file,
in the comments right before the model, and inside the model. It reports what it finds; it is no legal advice.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "library" / "SOURCES.md"
_ABOVE = 45  # lines before a model that are taken to be about it


@dataclass(frozen=True)
class Terms:
    """What a source says about copying."""

    title: str
    about: str
    pattern: str = ""


OWN = Terms("Made for this program", "Written for OpenSimEDA, or worked out from figures of data sheets. Under the licence of the program.")
FREE = Terms("May be passed on, but not sold", "The notice allows copying and distribution, but not reselling, which the licence of the program would allow.", r"may be copied,? and distributed")  # fmt: skip
CLOSED = Terms("Rights reserved", "The source reserves all rights, or forbids passing the model on without permission.",
               r"all rights (are )?reserved|proprietary|non-?transfer|without the consent|may be copied without|unpublished")  # fmt: skip
OTHER = Terms("Other terms", "There is a copyright notice near the model or elsewhere in the file, or a reference to terms in another file.", r"copyright|\(c\)|licen[sc]e")
SILENT = Terms("No notice found", "Nothing about copying was found in the file. That does not mean that it is free.")
_ORDER = (OWN, FREE, OTHER, CLOSED, SILENT)


@dataclass(frozen=True)
class Entry:
    """A part of the library, with the file that it is from; none if it was made here."""

    name: str
    source: str
    original: str


def entries(folder: Path) -> Iterator[Entry]:
    """Read the notes of all parts."""
    for file in sorted(folder.glob("*.lib")):
        for line in file.read_text("utf-8").splitlines():
            if line.startswith("*# "):
                data = json.loads(line[3:])
                note = data.get("note", "")
                match = re.search(r"From ([^\"]+?\.\w+)(?:, (\S+?))?\.?(?=\s|$)", note)
                if match is None and not re.search(r"Made for OpenSimEDA|Approximate", note):
                    raise ValueError(f"{data['name']}: the note does not tell where it is from: {note!r}")
                yield Entry(data["name"], match.group(1) if match else "", (match.group(2) if match else "") or data.get("model", ""))


def notices(lines: Sequence[str], model: str) -> str:
    """Return the comments that are about a model, and those at the top of its file."""
    start = re.compile(rf"\s*\.(?:model|subckt)\s+{re.escape(model)}\b", re.IGNORECASE)
    found = [line for line in lines[:_ABOVE] if line.lstrip()[:1] in "*;$|"]
    for number, line in enumerate(lines):
        if start.match(line):
            above = []
            for other in reversed(lines[max(0, number - _ABOVE) : number]):
                if other.strip() and other.lstrip()[:1] not in "*;$|+":
                    break  # another model, which the lines above may be about
                above.append(other)
            inside = []
            if ".subckt" in line.lower():
                for other in lines[number + 1 :]:
                    if other.lower().lstrip().startswith(".ends"):
                        break
                    if other.lstrip()[:1] in "*;$|":
                        inside.append(other)
            found += [*reversed(above), *inside]
            break
    return re.sub(r"[\s*|;$]+", " ", " ".join(found))


def terms_of(text: str) -> Terms:
    """Return what a notice amounts to; a permission counts more than the usual phrases around it."""
    return next((terms for terms in (FREE, CLOSED, OTHER) if re.search(terms.pattern, text, re.IGNORECASE)), SILENT)


def report(found: Sequence[Entry], models: Path) -> str:
    """Return the document."""
    groups: dict[Terms, dict[str, list[str]]] = {terms: {} for terms in _ORDER}
    files: dict[str, list[str]] = {}
    for entry in found:
        if not entry.source:
            groups[OWN].setdefault("OpenSimEDA", []).append(entry.name)
            continue
        if entry.source not in files:
            files[entry.source] = (models / entry.source).read_bytes().decode("latin-1").splitlines()
        terms = terms_of(notices(files[entry.source], entry.original))
        if terms is SILENT:  # the notice may be further away
            comments = " ".join(line for line in files[entry.source] if line.lstrip()[:1] in "*;$|")
            terms = SILENT if terms_of(comments) is SILENT else OTHER
        groups[terms].setdefault(entry.source, []).append(entry.name)
    lines = [
        "# Where the models of the library are from", "",
        "Made by `python -m tools.library_sources`. It lists what was found in the source files, and is no legal advice.", "",
        "**The licence of the program (AGPL 3) does not cover the models of others.** The parameters of a model may or may not be protected; "
        "that differs between countries. Whoever publishes this folder is responsible for having the right to.", "",
        "| Terms | Parts |", "|---|---|",
        *(f"| {terms.title} | {sum(map(len, groups[terms].values()))} |" for terms in _ORDER), "",
    ]  # fmt: skip
    for terms in _ORDER:
        if groups[terms]:
            lines += [f"## {terms.title}", "", terms.about, "", "| Source | Parts |", "|---|---|"]
            lines += [f"| {source} | {', '.join(names)} |" for source, names in sorted(groups[terms].items(), key=lambda item: -len(item[1]))]
            lines.append("")
    return "\n".join(lines)


def main() -> None:
    """Write the document."""
    TARGET.write_text(report(list(entries(ROOT / "library")), ROOT / "models"), "utf-8", newline="\n")
    print(f"wrote {TARGET}")


if __name__ == "__main__":
    main()
