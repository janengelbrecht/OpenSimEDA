"""The manual and the test circuits: all links lead somewhere, and all circuits run."""

from __future__ import annotations

import re
from collections.abc import Iterator

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, QUrl
from pytestqt.qtbot import QtBot

from core.api import Circuit
from core.completion import CARDS
from core.engine.bindings import NgspiceError, load_library
from core.library import Library
from core.manual import page_of_part, page_of_text, pages, search
from core.models import Component, Point, Schematic
from core.symbols import BUILTIN_SYMBOLS
from core.test_circuits import TestCircuit, circuit_for
from tests.test_instrument_ui import wired
from tests.test_ui import fill, real_window, settings, view_of, window  # noqa: F401
from ui.help import ManualWindow, example_of
from ui.main_window import MainWindow

_STILL = frozenset({"switch", "button", "changeover", "potentiometer", "seven_segment", "seven_segment_ca"})  # until someone operates them


@pytest.fixture
def ngspice() -> Iterator[None]:
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))
    yield


def works(made: TestCircuit, name: str) -> None:
    results = Circuit(made.project).run()
    for trace in made.traces:
        values = np.asarray(results[trace])
        assert np.isfinite(values).all(), (name, trace)
        assert values.size == 1 or name in _STILL or np.ptp(np.abs(values)) > 0 or np.ptp(values.real) > 0, (name, trace)


def test_all_links_lead_to_a_page() -> None:
    known = pages()
    for page in known.values():
        assert page.title and page.text.strip(), page.key
        for link in re.findall(r"\(page:([^)]+)\)", page.text):
            assert link in known, (page.key, link)
    assert not [card for card in CARDS if card not in known]
    assert all(f"part:{name}" in known for name in BUILTIN_SYMBOLS)


@pytest.mark.standard_library
def test_pages_are_found() -> None:
    assert page_of_text(" .MEASURE tran x MAX V(a)") == ".meas" and page_of_text("* text") == "values"
    library = Library()
    assert page_of_part(Component.create(library["BC547"].symbol_def(), "Q1"), library["BC547"].symbol) == "part:npn"
    assert search("monte carlo")[0].key == ".mc"
    assert not search("zzzzz")


def test_the_examples_of_the_directives_run(ngspice: None) -> None:
    found = {page.key: made for page in pages().values() if page.example and (made := example_of(page)) is not None}
    assert len(found) >= 18
    for key, made in found.items():
        works(made, key)


@pytest.mark.parametrize("third", range(3))
def test_each_part_has_a_circuit_that_runs(ngspice: None, third: int) -> None:
    for name, symbol in list(BUILTIN_SYMBOLS.items())[third::3]:
        made = circuit_for(Component.create(symbol, "X1"))
        assert (made is None) == (name == "ground" or name.startswith("custom")), name
        if made is not None:
            works(made, name)
    for part in list(Library())[third::3]:
        made = circuit_for(Component.create(part.symbol_def(), "X1"), part.category, part.symbol)
        assert made is not None, part.name
        connectivity = made.project.root_sheet.connectivity()
        for component in made.project.root_sheet.components.values():
            for pin in component.symbol.pins:
                assert pin.name != "GND" or connectivity.net_of_pin(component.id, pin.number).is_ground, part.name
        works(made, part.name)


def test_the_window_of_the_manual(qtbot: QtBot) -> None:
    manual = ManualWindow()
    qtbot.addWidget(manual)
    assert manual.key == "start" and not manual.back_button.isEnabled()
    manual._on_link(QUrl("page:.tran"))
    assert manual.key == ".tran" and "largest step" in manual.text.toPlainText() and not manual.example_button.isHidden()
    manual._on_link(QUrl("https://example.com"))
    manual.open("nowhere")
    assert manual.key == ".tran"
    manual._on_link(QUrl("page:part:fra"))
    assert manual.key == "part:fra"
    manual.back()
    manual.back()
    assert manual.key == "start"
    manual.search_field.setText("oscilloscope")
    assert manual.tree.topLevelItemCount() >= 1


def test_f1_tells_about_what_is_under_the_mouse(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    sheet = Schematic("Main")
    part = wired(sheet, "capacitor", 0, 0, "a", "0", value="1n")
    scope = wired(sheet, "oscilloscope2", 300, 0, "a", "")
    text = sheet.add_text(".tran 1u 1m", sheet_point := Point(0, 200))
    view = fill(window, sheet)

    def screen(x: float, y: float) -> QPoint:
        return view.viewport().mapToGlobal(view.mapFromScene(QPointF(x, y)))

    monkeypatch.setattr("ui.main_window.QApplication.widgetAt", lambda _position: view.viewport())
    assert window.help_key(screen(0, 0)) == "part:capacitor"
    assert text.text and window.help_key(screen(sheet_point.x + 10, sheet_point.y - 4)) in (".tran", "drawing")
    panel = window.instruments.open("Main", scope.id)
    monkeypatch.setattr("ui.main_window.QApplication.widgetAt", lambda _position: panel)
    assert window.help_key(QPoint(0, 0)) == "part:oscilloscope2"
    monkeypatch.setattr("ui.main_window.QApplication.widgetAt", lambda _position: window.waveforms)
    assert window.help_key(QPoint(0, 0)) == "graph"
    window.help_action.trigger()
    assert window.manual is not None and window.manual.key == "graph"


@pytest.mark.standard_library
def test_an_example_opens_and_runs(real_window: MainWindow, qtbot: QtBot) -> None:  # noqa: F811
    window = real_window
    window.explain(".ac")
    assert window.manual is not None
    window.manual.example_button.click()
    qtbot.waitUntil(lambda: window.simulation.has_valid_results and bool(window.waveforms.results), timeout=15000)
    assert [trace.text for trace in window.waveforms.traces] == ["V(out)"] and not window.waveforms.traces[0].error
    assert not window.document.is_modified  # nobody is asked to save it
    window.open_test_of("part:BC547")
    qtbot.waitUntil(lambda: not window.simulation.is_active, timeout=15000)
    assert "BC547" in window.document.title and view_of(window).schematic.sheet.find_component("Q1") is not None
