"""Opens every example, draws it, simulates it, and compares with the theory of the circuit."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QMenu

from core.api import Circuit
from core.code.blocks import is_code, source_of
from core.code.compilers import missing_compiler
from core.engine.bindings import NgspiceError, load_library
from core.models import NetlistGenerator
from io_parsers.formats import import_file
from tests.conftest import HOME, is_part
from tests.test_ui import settings, view_of, window  # noqa: F401
from tools.build_examples import EXAMPLES, FOLDER, SPECIAL
from ui.main_window import EXAMPLE_NAMES, MainWindow

FIGURES = {item.name: item.figures for item in EXAMPLES} | {name: figures for name, (_, figures) in SPECIAL.items()}
FILES = sorted(path for path in FOLDER.rglob("*") if path.stem in FIGURES)


def name_of(path: Path) -> str:
    return f"{path.parent.name}/{path.name}"


def test_there_are_several_in_every_format() -> None:
    folders = {path.parent.name for path in FILES}
    assert folders == set(EXAMPLE_NAMES)
    for folder in folders:
        assert sum(path.parent.name == folder for path in FILES) >= 4, folder


@pytest.mark.parametrize("path", FILES, ids=name_of)
def test_an_example_gives_what_theory_says(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    circuit = Circuit.open(path)
    for part in circuit.project.root_sheet.components.values():
        if is_code(part) and (language := source_of(part)[0]) in ("c", "cpp", "veriloga"):
            monkeypatch.setenv("OPENSIMEDA_HOME", str(HOME))
            if missing_compiler(language) or not (HOME / "code" / "zig").is_dir():
                pytest.skip("no compiler that is ready")
    circuit.allow_code()
    results = circuit.run()
    for name, (expected, tolerance) in FIGURES[path.stem].items():
        assert results.figure(name) == pytest.approx(expected, rel=tolerance), name


@pytest.mark.parametrize("path", [path for path in FILES if path.suffix != ".osim"], ids=name_of)
def test_an_example_is_read_without_complaints(path: Path) -> None:
    result = import_file(path)
    assert not [item.message for item in result.diagnostics if item.severity.name != "INFO"]
    sheet = result.project.root_sheet
    assert sum(is_part(part) for part in sheet.components.values()) >= 2
    assert not [item.message for item in NetlistGenerator(result.project).generate().diagnostics if item.severity.name != "INFO"]


def test_examples_hold_no_paths_of_the_maker() -> None:
    for path in FOLDER.rglob("*.*"):
        text = path.read_bytes().lower()
        assert b"appdata" not in text and b"users\\" not in text and b"users/" not in text, path


def test_examples_open_from_the_menu(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(window, "_may_discard", lambda: True)  # what is imported counts as not saved
    window._fill_examples_menu()
    menus = {action.text(): action.menu() for action in window.examples_menu.actions()}
    assert set(menus) == set(EXAMPLE_NAMES.values())
    folder = window._folder()
    for menu in menus.values():
        assert isinstance(menu, QMenu)
        entries = menu.actions()
        assert len(entries) >= 4 and all(len(entry.text()) > 5 for entry in entries)
        entries[0].trigger()
        assert view_of(window).schematic.sheet.components
    assert window._folder() == folder