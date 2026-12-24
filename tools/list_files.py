"""Lists the files that belong in the repository on GitHub, and what each group is for.

    python -m tools.list_files                    writes FILLISTE.md
    python -m tools.list_files --copy FOLDER      also copies the files to a new folder, ready for upload

The list is made from what is on disk, so run it again after each milestone.
"""

from __future__ import annotations

import argparse
import shutil
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = "FILLISTE.md"


@dataclass(frozen=True)
class Group:
    """Files with one purpose."""

    title: str
    about: str
    patterns: tuple[str, ...]


GROUPS = (
    Group("Programmet", "Skal med. Uden disse filer starter programmet ikke.",
          ("main.py", "requirements.txt", "pyproject.toml", "LICENSE", "core/**/*", "io_parsers/**/*", "ui/**/*")),
    Group("ngspice (Windows)", "Skal med, for at der kan simuleres på Windows. Mapperne skal hedde præcis dette.",
          ("Spice64_dll/dll-vs/*.dll", "Spice64_dll/lib/ngspice/*.cm", "Spice64/bin/sndfile.dll", "Spice64/bin/samplerate.dll", "Spice64/docs/COPYING")),
    Group("Eksempler", "Skal med. Åbnes fra File > Open Example.", ("examples/README.md", "examples/**/[0-9]*", "examples/**/*.asy")),
    Group("Test og værktøjer", "Skal med, hvis andre skal kunne udvikle på programmet. Programmet kører uden.",
          ("tests/**/*", "tools/**/*", "modeller.txt")),
    Group("Dokumentation og opsætning af Git", "Bør med.", ("README.md", TARGET, ".gitignore", ".gitattributes")),
)  # fmt: skip


def files_of(group: Group, root: Path = ROOT) -> list[str]:
    """Return the files of a group, relative to the project and with forward slashes."""
    found = {
        path.relative_to(root).as_posix()
        for pattern in group.patterns
        for path in root.glob(pattern)
        if path.is_file() and "__pycache__" not in path.parts
    }
    if TARGET in group.patterns:
        found.add(TARGET)  # may not have been written yet
    return sorted(found, key=str.casefold)


def tree(files: Sequence[str]) -> Iterator[str]:
    """Draw the folders and files in ASCII, folders first."""
    folders: dict[str, list[str]] = {}
    names = []
    for file in files:
        first, slash, rest = file.partition("/")
        if slash:
            folders.setdefault(first, []).append(rest)
        else:
            names.append(first)
    entries = [(f"{name}/", folders[name]) for name in sorted(folders, key=str.casefold)]
    entries += [(name, []) for name in sorted(names, key=str.casefold)]
    for index, (name, inside) in enumerate(entries):
        is_last = index == len(entries) - 1
        yield ("\\-- " if is_last else "+-- ") + name
        for line in tree(inside):
            yield ("    " if is_last else "|   ") + line


_NOTES = """
## Skal ikke uploades

| Hvad | Hvorfor |
|---|---|
| `.venv/` | Python-pakker. Andre laver deres egen med `pip install -r requirements.txt` |
| `.mypy_cache/`, `.pytest_cache/`, `__pycache__/` | Midlertidige filer |
| `models/` | 260 MB i 35.789 filer fra mange kilder uden samlet licens. Bruges kun til at bygge `library/` igen |
| `library/` | De 371 dele. Over halvdelen af modellerne har forbeholdte rettigheder. Programmet virker uden, men kun med de indbyggede symboler |
| Resten af `Spice64/` | Konsolprogrammet, eksempler og dokumentation. Bruges kun af nogle af testene, som springes over uden |
| Resten af `Spice64_dll/` | `.osdi`-modeller, header og importbibliotek. Programmet indlæser dem ikke |
| `CLAUDE.md`, `PROJECT_STATE.md`, `Hvad der mangler.txt`, `claude prompt.md`, `kravspecifikation.txt`, `hvad programmet også skal kunne.txt`, `automatiseret test tilsidst.txt` | Dine egne noter. Programmet bruger dem ikke |
| `user/` og filen `portable` | Findes kun i den bærbare udgave (`python -m tools.build_portable MAPPE`) |
| `*.osim` i rodmappen | Dine egne projekter |

`.gitignore` holder alt dette ude, hvis du bruger `git add .`. Trækker du
filer ind i browseren, gælder `.gitignore` ikke; brug da kopien nedenfor.

## Licenser: tjek, før du gør det offentligt

- **`library/`**: `library/SOURCES.md` viser for hver af de 371 dele, hvor modellen
  er fra, og hvad kilden siger om at kopiere den. **Over halvdelen har "All rights
  reserved" eller et forbud mod videregivelse i kilden**, de fleste fra LTspices
  egne standardfiler (Analog Devices). Derfor er `library/` ikke med på
  listen. Behold mappen på din egen maskine. Eksemplerne på listen er
  tjekket og indeholder ingen af modellerne.
- **ngspice** har blandede licenser, mest BSD. De står i `Spice64/docs/COPYING`,
  som skal med.
- **`sndfile.dll`**, **`samplerate.dll`** og **`libomp140.x86_64.dll`** følger
  med ngspice, men har deres egne licenser, som ikke står i `COPYING`. Tjek dem.
- **`LICENSE`** er GNU AGPL v3, som allerede lå i mappen.

## Sådan gør du

En ren kopi med kun de rigtige filer, klar til upload (mappen må ikke findes i forvejen):

```powershell
.\\.venv\\Scripts\\python.exe -m tools.list_files --copy "$HOME\\Desktop\\OpenSimEDA-upload"
```

Sådan installerer andre programmet bagefter (Python 3.11 eller nyere):

```powershell
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\.venv\\Scripts\\python.exe main.py
```

På Linux bruges systemets `libngspice` i stedet for DLL-filerne. Det er ikke prøvet.
"""


def document(root: Path = ROOT) -> str:
    """Return the list as Markdown."""
    listed = [(group, files_of(group, root)) for group in GROUPS]
    everything = sorted({file for _, files in listed for file in files}, key=str.casefold)

    def size(files: Sequence[str]) -> str:
        total = sum((root / file).stat().st_size for file in files if (root / file).is_file()) / 1e6
        return f"{total:.1f}".replace(".", ",") + " MB"

    lines = ["# Filer til GitHub", "", "Lavet af `python -m tools.list_files`. Kør den igen, når der er kommet nye filer.", ""]
    lines += [f"I alt {len(everything)} filer, {size(everything)}. Ingen fil er i nærheden af GitHubs grænse på 100 MB.", ""]
    lines += ["| Gruppe | Filer | Størrelse | |", "|---|---|---|---|"]
    lines += [f"| {group.title} | {len(files)} | {size(files)} | {group.about} |" for group, files in listed]
    lines += ["", "## Hvor filerne skal ligge", "", "```", "OpenSimEDA/", *tree(everything), "```", _NOTES.rstrip()]
    lines += ["", "## Filliste"]
    for group, files in listed:
        lines += ["", f"### {group.title}", "", "```", *files, "```"]
    return "\n".join(lines) + "\n"


def main() -> None:
    """Write the list, and copy the files if asked to."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--copy", type=Path, metavar="FOLDER", help="copy the files to this folder, which must not exist")
    folder: Path | None = parser.parse_args().copy
    (ROOT / TARGET).write_text(document(), encoding="utf-8", newline="\n")
    print(f"wrote {TARGET}")
    if folder is None:
        return
    if folder.exists():
        parser.error(f"{folder} exists already; name a new folder")
    files = [file for group in GROUPS for file in files_of(group)]
    for file in files:
        (folder / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / file, folder / file)
    print(f"copied {len(files)} files to {folder}")


if __name__ == "__main__":
    main()
