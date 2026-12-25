"""The file formats of other programs: which there are, and how to tell them apart."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from core.models import Diagnostic, Project, Severity
from core.locked import is_locked
from io_parsers import kicad, ltspice, microcap, multisim, qspice, qucs, spice
from io_parsers.common import ExportResult, ImportResult, ParseError, read_text


@dataclass(frozen=True, slots=True)
class FileFormat:
    """One format.

    Attributes:
        name: What to call it in menus.
        suffixes: Of its files, in lower case; the first is used for new ones.
        read: Makes a project of a file. Raises :class:`ParseError` or ``OSError``.
        export: Turns a project into files, the first of which gets the given name;
            None for a format that can only be read.
    """

    name: str
    suffixes: tuple[str, ...]
    read: Callable[[Path], ImportResult]
    export: Callable[[Project, str], ExportResult] | None

    @property
    def file_filter(self) -> str:
        """The format as an entry in a file dialog."""
        return f"{self.name} ({' '.join(f'*{suffix}' for suffix in self.suffixes)})"


def read_circuit(path: Path) -> ImportResult:
    """Read a ``.cir`` file, which may be a netlist, one from Multisim, or a circuit of Micro-Cap."""
    text = read_text(path)
    if microcap.is_microcap(text):
        return microcap.read_project(path)
    if multisim.is_multisim_netlist(text):
        return multisim.read_netlist_file(path)
    return spice.read_project(path)


FORMATS = (
    FileFormat("SPICE netlist", (".cir", ".net", ".sp", ".ckt", ".spice"), read_circuit, spice.export_project),
    FileFormat("LTspice schematic", (".asc",), ltspice.read_project, ltspice.export_project),
    FileFormat("QSPICE schematic", (".qsch",), qspice.read_project, qspice.export_project),
    FileFormat("KiCad schematic", (".kicad_sch",), kicad.read_project, kicad.export_project),
    FileFormat("Qucs-S schematic", (".sch",), qucs.read_project, qucs.export_project),
    FileFormat("Micro-Cap circuit", (".cir",), read_circuit, microcap.export_project),
    FileFormat("Multisim design", multisim.SUFFIXES, multisim.read_project, None),
)


def format_of(path: Path) -> FileFormat:
    """Return the format of a file, judged by its name.

    Raises:
        ParseError: if no format has such names.
    """
    for item in FORMATS:
        if path.suffix.lower() in item.suffixes:
            return item
    known = ", ".join(suffix for item in FORMATS for suffix in item.suffixes)
    raise ParseError(f"{path.name} has an unknown type; {known} can be read")


def import_file(path: Path) -> ImportResult:
    """Read a file from another program.

    Raises:
        ParseError: if it does not follow its format.
        OSError: if it cannot be read.
    """
    result = format_of(path).read(path)
    result.project.folder = path.resolve().parent  # where the files that it names are
    return result


def _without_buses(project: Project) -> tuple[Project, list[Diagnostic]]:
    """Return a copy without buses. Their wires are connected by name, so only the drawing is poorer."""
    if not any(wire.is_bus for sheet in project.sheets.values() for wire in sheet.wires.values()):
        return project, []
    copy = Project.from_dict(project.to_dict())
    copy.folder = project.folder
    found = [Diagnostic(Severity.INFO, "The buses were left out. The wires that branch off are connected by their names.")]
    for sheet in copy.sheets.values():
        if pins := sheet.drop_buses():
            message = f"sheet {sheet.name!r}: {pins} pins of blocks were connected to buses, and are not in the file"
            found.append(Diagnostic(Severity.WARNING, message, sheet=sheet.name))
    return copy, found


def export_file(project: Project, path: Path, kind: FileFormat | None = None) -> tuple[list[Path], ExportResult]:
    """Write a project for another program, and return the files that were written.

    Sheets and symbols get files of their own next to ``path`` where the format
    needs them. ``kind`` tells which format is meant if several use the suffix.

    Raises:
        ParseError: if no format has such names, or it can only be read.
        OSError: if a file cannot be written.
    """
    kind = kind or format_of(path)
    if kind.export is None:
        raise ParseError(f"{kind.name} files can be read, but not written")
    locked = [part.reference for sheet in project.sheets.values() for part in sheet.components.values() if is_locked(part)]
    if locked:
        raise ParseError(f"{', '.join(locked)}: locked blocks work only in OpenSimEDA, so the circuit cannot be written for other programs")
    lost: list[Diagnostic] = []
    if kind.suffixes != FORMATS[0].suffixes:  # a netlist has no drawing
        project, lost = _without_buses(project)
    result = kind.export(project, path.stem)
    result.diagnostics += lost
    if path.name not in result.files:  # another suffix or case than the usual
        usual = path.stem + kind.suffixes[0]
        main = usual if usual in result.files else next(iter(result.files))  # symbols may come before the drawing
        result.files = {path.name if name == main else name: data for name, data in result.files.items()}
    return result.write(path.parent), result