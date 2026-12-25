"""The open project, with undo."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QUndoCommand, QUndoStack

from core.models import Component, NetLabel, Project, Schematic, TextItem, Wire

FILE_SUFFIX = ".osim"

Item = Component | Wire | NetLabel | TextItem


def copy_item(item: Item) -> Item:
    """Return an independent copy; symbol definitions are shared."""
    if isinstance(item, Component):
        return replace(item, params=dict(item.params), attributes=dict(item.attributes))
    return replace(item)


_T = TypeVar("_T")


def _share(mine: dict[str, _T], theirs: dict[str, _T]) -> dict[str, _T]:
    return {key: theirs[key] if theirs.get(key) == item else item for key, item in mine.items()}


@dataclass(frozen=True)
class _SheetState:
    """The contents of a sheet at one moment."""

    components: dict[str, Component]
    wires: dict[str, Wire]
    labels: dict[str, NetLabel]
    texts: dict[str, TextItem]

    @classmethod
    def of(cls, sheet: Schematic) -> _SheetState:
        return cls(
            {key: replace(c, params=dict(c.params), attributes=dict(c.attributes)) for key, c in sheet.components.items()},
            {key: replace(wire) for key, wire in sheet.wires.items()},
            {key: replace(label) for key, label in sheet.labels.items()},
            {key: replace(text) for key, text in sheet.texts.items()},
        )

    def sharing(self, other: _SheetState) -> _SheetState:
        """Return this state, reusing equal items of ``other`` to save memory."""

        return _SheetState(
            _share(self.components, other.components),
            _share(self.wires, other.wires),
            _share(self.labels, other.labels),
            _share(self.texts, other.texts),
        )

    def restore(self, sheet: Schematic) -> None:
        fresh = _SheetState.of(Schematic("", self.components, self.wires, self.labels, self.texts))
        sheet.components, sheet.wires = fresh.components, fresh.wires
        sheet.labels, sheet.texts = fresh.labels, fresh.texts


class _EditCommand(QUndoCommand):
    """One change to the contents of a sheet, already carried out."""

    def __init__(self, document: Document, sheet: str, text: str, before: _SheetState, after: _SheetState) -> None:
        super().__init__(text)
        self._document = document
        self._sheet = sheet
        self._before = before
        self._after = after
        self._done = True

    def redo(self) -> None:
        if self._done:
            self._done = False  # QUndoStack.push calls redo at once
        else:
            self._after.restore(self._document.project.sheets[self._sheet])
        self._document.sheet_changed.emit(self._sheet)

    def undo(self) -> None:
        self._before.restore(self._document.project.sheets[self._sheet])
        self._document.sheet_changed.emit(self._sheet)


_Settings = tuple[str, dict[str, str], dict[str, str]]  # value, params, attributes


class _TuneCommand(QUndoCommand):
    """A change to the settings of one part; a series of them is one step."""

    def __init__(self, document: Document, sheet: str, part: Component, before: _Settings, after: _Settings) -> None:
        super().__init__(f"Adjust {part.reference}")
        self._document = document
        self._place = (sheet, part.id)
        self._before = before
        self._after = after
        self._changed = self._differences(before, after)

    @staticmethod
    def _differences(before: _Settings, after: _Settings) -> frozenset[str]:
        """Return the names of the settings that differ."""
        changed = {"value"} if before[0] != after[0] else set()
        for old, new in ((before[1], after[1]), (before[2], after[2])):
            changed |= {key for key in {*old, *new} if old.get(key) != new.get(key)}
        return frozenset(changed)

    def id(self) -> int:
        return 1

    def mergeWith(self, other: QUndoCommand) -> bool:
        if not isinstance(other, _TuneCommand) or (other._place, other._changed) != (self._place, self._changed):
            return False
        self._after = other._after
        self.setObsolete(self._before == self._after)
        return True

    def _set(self, settings: _Settings) -> None:
        sheet, part_id = self._place
        part = self._document.project.sheets[sheet].components[part_id]
        is_electrical = (part.value, part.params) != settings[:2]
        part.value, part.params, part.attributes = settings[0], dict(settings[1]), dict(settings[2])
        self._document.component_tuned.emit(sheet, part_id, is_electrical)

    def redo(self) -> None:
        self._set(self._after)

    def undo(self) -> None:
        self._set(self._before)


class _SheetListCommand(QUndoCommand):
    """Adds or removes a whole sheet."""

    def __init__(self, document: Document, text: str, after: dict[str, Schematic]) -> None:
        super().__init__(text)
        self._document = document
        self._before = dict(document.project.sheets)
        self._after = after

    def redo(self) -> None:
        self._document.project.sheets = dict(self._after)
        self._document.sheets_changed.emit()

    def undo(self) -> None:
        self._document.project.sheets = dict(self._before)
        self._document.sheets_changed.emit()


class Document(QObject):
    """Owns the project. All changes go through :meth:`edit`.

    Signals:
        sheet_changed: The name of a sheet whose contents changed.
        sheets_changed: Sheets were added or removed.
        replaced: Another project was opened.
        scripts_changed: A script was changed, added or removed.
        component_tuned: Sheet and id of a part whose settings changed, and
            whether that changes the circuit.
    """

    sheet_changed = Signal(str)
    sheets_changed = Signal()
    replaced = Signal()
    scripts_changed = Signal()
    saved = Signal()
    component_tuned = Signal(str, str, bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.project = Project.single(Schematic("Main"))
        self.path: Path | None = None
        self.undo_stack = QUndoStack(self)
        self._editing = False
        self._has_new_scripts = False
        self._is_spare = False  # whether nothing is lost with it as it was opened
        self._imported_as = ""  # the name of a file from another program, until saved

    @property
    def is_modified(self) -> bool:
        return bool(self._imported_as and not self._is_spare) or self._has_new_scripts or not self.undo_stack.isClean()

    @property
    def title(self) -> str:
        return self.path.stem if self.path else self._imported_as or "Untitled"

    @contextmanager
    def edit(self, sheet_name: str, text: str) -> Iterator[Schematic]:
        """Change a sheet as one undo step.

        If the block raises, the sheet is restored. Nothing is recorded if
        nothing changed. Nested calls join the outer step.
        """
        sheet = self.project.sheets[sheet_name]
        if self._editing:
            yield sheet
            return
        before = _SheetState.of(sheet)
        self._editing = True
        try:
            yield sheet
        except BaseException:
            before.restore(sheet)
            raise
        finally:
            self._editing = False
        after = _SheetState.of(sheet).sharing(before)
        if after != before:
            self.undo_stack.push(_EditCommand(self, sheet_name, text, before, after))

    def tune(
        self,
        sheet_name: str,
        component_id: str,
        value: str | None = None,
        params: dict[str, str] | None = None,
        attributes: dict[str, str] | None = None,
    ) -> None:
        """Change settings of one part, as when a knob is turned.

        This is much faster than :meth:`edit`, as nothing else is looked at.
        Changes to the same setting right after each other make one undo step.
        """
        part = self.project.sheets[sheet_name].components[component_id]
        before = (part.value, dict(part.params), dict(part.attributes))
        after = (
            before[0] if value is None else value,
            before[1] if params is None else dict(params),
            before[2] if attributes is None else dict(attributes),
        )
        if after != before:
            self.undo_stack.push(_TuneCommand(self, sheet_name, part, before, after))

    def add_sheet(self, name: str) -> None:
        """Add an empty sheet; raises SchematicError if the name is taken."""
        trial = Project(dict(self.project.sheets), self.project.root)
        trial.add_sheet(Schematic(name))
        self.undo_stack.push(_SheetListCommand(self, f"Add sheet {name}", trial.sheets))

    def remove_sheet(self, name: str) -> None:
        """Remove a sheet other than the top level."""
        if name == self.project.root:
            raise ValueError("the top-level sheet cannot be removed")
        sheets = {key: sheet for key, sheet in self.project.sheets.items() if key != name}
        self.undo_stack.push(_SheetListCommand(self, f"Remove sheet {name}", sheets))

    def new(self) -> None:
        """Start an empty project."""
        self._replace(Project.single(Schematic("Main")), None)

    def open(self, path: Path) -> None:
        """Open a project file; on errors the present project stays open."""
        self._replace(Project.load(path), path)

    def import_project(self, project: Project, title: str, is_spare: bool = False) -> None:
        """Show a project from another program; it has to be saved under a new name.

        A spare one was made by this program and can be made again, so nobody is asked to save it unless it is changed.
        """
        self._replace(project, None, title, is_spare)

    def _replace(self, project: Project, path: Path | None, title: str = "", is_spare: bool = False) -> None:
        self.project, self.path, self._imported_as, self._is_spare = project, path, title, is_spare
        self._has_new_scripts = False
        self.undo_stack.clear()
        self.replaced.emit()

    def set_script(self, name: str, text: str | None) -> None:
        """Write a script of the project, or remove it. This is not a step to undo: the editor has its own."""
        if self.project.scripts.get(name) == text:
            return
        if text is None:
            del self.project.scripts[name]
        else:
            self.project.scripts[name] = text
        self._has_new_scripts = True
        self.scripts_changed.emit()

    def take_over(self, project: Project, text: str) -> None:
        """Take over the contents of the sheets from a changed copy, as one step to undo."""
        self.undo_stack.beginMacro(text)
        for name, sheet in self.project.sheets.items():
            if name in project.sheets and project.sheets[name] != sheet:
                with self.edit(name, text) as present:
                    _SheetState.of(project.sheets[name]).restore(present)
        self.undo_stack.endMacro()

    def exchange(self, project: Project, text: str) -> None:
        """Take over the sheets of a changed copy, which may have more or fewer of them, as one step to undo."""
        self.undo_stack.beginMacro(text)
        present = self.project.sheets
        if any(name not in present for name in project.sheets):
            self.undo_stack.push(_SheetListCommand(self, text, {**project.sheets, **present}))
        self.take_over(project, text)
        present = self.project.sheets
        if any(name not in project.sheets for name in present):
            self.undo_stack.push(_SheetListCommand(self, text, {name: sheet for name, sheet in present.items() if name in project.sheets}))
        self.undo_stack.endMacro()

    def recover(self, project: Project, path: Path | None, title: str) -> None:
        """Show a project from a backup. It has to be saved again, to where it came from."""
        self._replace(project, path, "" if path is not None else title)
        self._has_new_scripts = True

    def save(self, path: Path | None = None) -> None:
        """Save to ``path``, or to where the project came from."""
        target = path or self.path
        if target is None:
            raise ValueError("a path is needed for the first save")
        self.project.save(target)
        self.path, self._imported_as, self._has_new_scripts = target, "", False
        self.undo_stack.setClean()
        self.saved.emit()
