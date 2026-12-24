"""Blocks that are locked with a password."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.api import Circuit
from core.engine.bindings import NgspiceError, load_library
from core.locked import LockError, is_locked, lock, unlock
from core.models import Component, ModelError, NetlistGenerator, Point, PortDirection, Project, Schematic, SymbolKind, TextKind
from core.production import take_apart
from core.symbols import make_box_symbol
from io_parsers.formats import export_file
from tests.test_instrument_ui import wired
from ui.document import Document

SECRET = "correct horse"


def exercise() -> Project:
    """A divider with a transistor in it, used twice."""
    child = Schematic("Secret")
    wired(child, "resistor", 0, 0, "in", "hidden", value="1.234k")
    wired(child, "resistor", 100, 0, "hidden", "0", value="3k")
    wired(child, "npn", 200, 0, "out", "hidden", "0", value="QSECRET")
    child.add_text(".model QSECRET NPN(BF=150)", Point(0, 200), TextKind.DIRECTIVE)
    for name, port in (("in", PortDirection.INPUT), ("out", PortDirection.OUTPUT)):
        next(label for label in child.labels.values() if label.name == name).port = port
    top = Schematic("Main")
    for number, (x, net) in enumerate(((0, "o1"), (400, "o2")), start=1):
        block = top.place(make_box_symbol("Secret", ["in"], ["out"], kind=SymbolKind.BLOCK), Point(x, 0), reference=f"X{number}")
        block.sheet = "Secret"
        top.add_label("a", block.pin_position(1))
        top.add_label(net, block.pin_position(2))
        wired(top, "resistor", x, 300, "a", net, value="100k")
    wired(top, "voltage", 700, 0, "a", "0", value="DC 1")
    top.add_text(".dc V1 0 2 0.5", Point(0, 500), TextKind.DIRECTIVE)
    project = Project.single(top)
    project.add_sheet(child)
    return project


def block_of(project: Project) -> Component:
    part = project.root_sheet.find_component("X1")
    assert part is not None
    return part


def test_nothing_of_the_contents_can_be_read(tmp_path: Path) -> None:
    locked = lock(exercise(), "Secret", SECRET)
    assert list(locked.sheets) == ["Main"] and is_locked(block_of(locked))
    locked.save(tmp_path / "a.osim")
    file = (tmp_path / "a.osim").read_text("utf-8")
    netlist = NetlistGenerator(locked).generate()
    for text in (file, netlist.text):
        assert not any(word in text for word in ("QSECRET", "hidden", "1.234k", SECRET))
    assert "1.234k" in "\n".join(netlist.lines)  # what the simulator gets
    assert "locked" in " ".join(item.message for item in take_apart(locked).diagnostics)
    with pytest.raises(ModelError):
        export_file(locked, tmp_path / "a.asc")


def test_the_password_brings_it_back(tmp_path: Path) -> None:
    project = exercise()
    lock(project, "Secret", SECRET).save(tmp_path / "a.osim")
    locked = Project.load(tmp_path / "a.osim")
    with pytest.raises(LockError, match="wrong"):
        unlock(locked, block_of(locked), "correct Horse")
    assert unlock(locked, block_of(locked), SECRET).to_dict() == project.to_dict()


def test_a_changed_file_is_noticed() -> None:
    locked = lock(exercise(), "Secret", SECRET)
    text = json.dumps(locked.to_dict())
    start = text.index('\\"data\\": \\"') + 14
    text = text[:start] + ("A" if text[start] != "A" else "B") + text[start + 1 :]
    damaged = Project.from_dict(json.loads(text))
    with pytest.raises(LockError):
        unlock(damaged, block_of(damaged), SECRET)


def test_what_cannot_be_locked() -> None:
    project = exercise()
    for name, password in (("Main", SECRET), ("Secret", "")):
        with pytest.raises(LockError):
            lock(project, name, password)
    project.sheets["Secret"].add_text(".include mine.lib", Point(0, 300), TextKind.DIRECTIVE)
    with pytest.raises(LockError, match="another file"):
        lock(project, "Secret", SECRET)


def test_locking_is_one_step_to_undo() -> None:
    document = Document()
    document.project = exercise()
    before = document.project.to_dict()
    document.exchange(lock(document.project, "Secret", SECRET), "Lock Block")
    assert "Secret" not in document.project.sheets
    document.undo_stack.undo()
    assert document.project.to_dict() == before
    document.undo_stack.redo()
    assert is_locked(block_of(document.project)) and "Secret" not in document.project.sheets


def test_a_locked_block_works_as_before() -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    project = exercise()
    plain, locked = Circuit(project).run(), Circuit(lock(project, "Secret", SECRET)).run()
    assert locked["V(o1)"] == pytest.approx(plain["V(o1)"]) and locked["V(o2)"] == pytest.approx(plain["V(o1)"])
    assert "V(x1.hidden)" in plain.names()
    assert not [name for name in locked.names() if "hidden" in name or "x_" in name]
