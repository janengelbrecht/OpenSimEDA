"""Tests of how the sheet is drawn: speed, likeness, and what happens without a graphics card."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import QPointF
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest

from core.models import Point, Schematic
from core.symbols import BUILTIN_SYMBOLS as S
from tests.gl_probe import large_sheet
from tests.test_models import divider
from tests.test_ui import LEFT, at, fill, part, real_window, settings, view_of, window  # noqa: F401
from ui import sheet_gl
from ui.items import make_font
from ui.main_window import MainWindow
from ui.sheet_gl import Atlas, Geometry, SheetRenderer, is_plain, triangulate

ROOT = Path(__file__).resolve().parent.parent
FRAME = 1000 / 60  # milliseconds


def probe(*arguments: str, software: bool = False) -> dict[str, Any]:
    environment = {key: value for key, value in os.environ.items() if key not in ("QT_QPA_PLATFORM", "OPENSIMEDA_OPENGL")}
    if software:
        environment["QT_OPENGL"] = "software"
    if sys.platform.startswith("linux") and not environment.get("DISPLAY"):
        pytest.skip("no display")
    done = subprocess.run([sys.executable, "-m", "tests.gl_probe", *arguments], cwd=ROOT, env=environment, capture_output=True,
                          text=True, timeout=100, check=False)  # fmt: skip
    assert done.returncode == 0, done.stderr
    figures: dict[str, Any] = json.loads(done.stdout.splitlines()[-1])
    if "skipped" in figures:
        pytest.skip(figures["skipped"])
    return figures


def test_a_thousand_parts_are_drawn_at_60_frames_per_second() -> None:
    figures = probe("1000", "1400", "800")
    assert not figures["failed"]
    if "llvmpipe" not in figures["renderer"]:
        assert max(figures["zoom"], figures["pan"], figures["drag"]) < FRAME
    assert figures["bytes"] < 40e6, "a graphics card in the processor uses the memory of the computer"
    assert figures["plan"] < 250, "starting to drag must not be felt"
    # Both ways of drawing give the same picture, apart from the smoothing of texts.
    assert figures["drawn_fast"] == pytest.approx(figures["drawn_slow"], rel=0.15) and figures["drawn_slow"] > 0.02
    assert figures["difference"] < 4


@pytest.mark.skipif(sys.platform != "win32", reason="Qt has its own software OpenGL on Windows only")
def test_the_processor_can_do_the_work_of_the_graphics_card() -> None:
    figures = probe("300", "1000", "700", software=True)
    assert not figures["failed"] and figures["drawn_fast"] > 0.01


def test_without_opengl_everything_is_drawn_all_the_same(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, large_sheet(200))
    assert not view.is_accelerated and not view.draws_at_once
    image = view.viewport().grab().toImage()
    colors = {image.pixel(x, y) for x in range(0, image.width(), 5) for y in range(0, image.height(), 5)}
    assert len(colors) > 10


def test_a_graphics_card_that_fails_is_given_up(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, large_sheet(200))
    view.is_accelerated = True
    assert view.draws_at_once
    view.zoom_by(5 / view.zoom)
    assert not view.draws_at_once, "close up, texts are sharpest one by one"
    view.fit()
    view._renderer.has_failed = True
    assert not view.draws_at_once


@pytest.mark.parametrize("points,area", [
    ([(0, 0), (4, 0), (4, 4), (0, 4)], 16),
    ([(0, 0), (0, 4), (4, 4), (4, 0), (0, 0)], 16),  # the other way round, and closed
    ([(0, 0), (6, 0), (6, 6), (3, 1), (0, 6)], 36 - 15),
    ([(0, 0), (1, 0)], 0),
])  # fmt: skip
def test_polygons_become_triangles(points: list[tuple[float, float]], area: float) -> None:
    table = np.array(points, dtype=float)
    corners = triangulate(table)
    assert len(corners) % 3 == 0
    total = 0.0
    for a, b, c in zip(corners[::3], corners[1::3], corners[2::3]):
        (ax, ay), (bx, by), (cx, cy) = table[a], table[b], table[c]
        total += abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) / 2
    assert total == pytest.approx(area)


def test_the_atlas_grows_and_keeps_characters_apart(window: MainWindow) -> None:  # noqa: F811
    atlas = Atlas()
    font: QFont = make_font()
    first = atlas.text(font, "Ab b", 10, 20, "value", 14)
    assert len(first) == 3 * 6, "a space has no picture"
    assert first[:, 0].min() >= 8 and first[:, 2].min() > 0
    height = atlas.image.height()
    atlas.text(font, "".join(chr(code) for code in range(0x100, 0x900)), 0, 0, "value", 14)
    assert atlas.image.height() > height and atlas.generation > 0
    assert atlas._glyph(font, "A")[:2] == atlas._glyph(font, "A")[:2]


def test_unchanged_items_are_not_measured_again(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, divider())
    renderer, scene = SheetRenderer(), view.schematic
    renderer.update(scene.part_items, scene.junction_items, scene.open_pins)
    before = dict(renderer._geometry)
    changed = part(view, "R1").id
    scene.update_item(changed, "Value", lambda item: setattr(item, "value", "47k"))
    renderer.update(scene.part_items, scene.junction_items, scene.open_pins)
    assert {key for key, item in renderer._geometry.items() if item is not before.get(key)} == {changed}


def test_what_changes_by_itself_is_not_kept_on_the_card(window: MainWindow) -> None:  # noqa: F811
    sheet = Schematic("s")
    led, resistor = sheet.place(S["led"], Point(0, 0)), sheet.place(S["resistor"], Point(100, 0))
    off = sheet.place(S["resistor"], Point(200, 0))
    off.enabled = False
    scene = fill(window, sheet).schematic
    assert [is_plain(scene.item_for(item.id)) for item in (led, resistor, off)] == [False, True, False]
    geometry = Geometry(scene.item_for(resistor.id), Atlas())
    assert len(geometry.lines) and len(geometry.texts)
    assert geometry.lines[:, 0].min() > 80, "in sheet coordinates"


# -- dragging -------------------------------------------------------------------------------------- #


def test_wires_are_routed_while_a_part_is_dragged(window: MainWindow) -> None:  # noqa: F811
    view = fill(window, divider())
    scene = view.schematic
    QTest.mousePress(view.viewport(), LEFT, pos=at(view, 100, 0))
    QTest.mouseMove(view.viewport(), at(view, 130, -20))
    QTest.mouseMove(view.viewport(), at(view, 160, -40))
    path = scene.preview.path()
    points = [(path.elementAt(i).x, path.elementAt(i).y, path.elementAt(i).isMoveTo()) for i in range(path.elementCount())]  # type: ignore[attr-defined]
    assert points and scene.hidden_wires, "the old wires are not shown meanwhile"
    for (ax, ay, _), (bx, by, starts) in zip(points, points[1:]):
        assert starts or ax == bx or ay == by, "only right angles"
    QTest.mouseRelease(view.viewport(), LEFT, pos=at(view, 160, -40))
    assert scene.preview.path().isEmpty() and not scene.hidden_wires
    assert scene.connectivity.net_of_pin(part(view, "R1").id, 2).name == "out"


def test_the_alt_key_and_the_move_command_tear_parts_off(window: MainWindow) -> None:  # noqa: F811
    from PySide6.QtCore import Qt

    view = fill(window, divider())
    scene, alt = view.schematic, Qt.KeyboardModifier.AltModifier
    QTest.mousePress(view.viewport(), LEFT, alt, at(view, 100, 0))
    for x in (130, 200):
        scene.modifiers = alt
        QTest.mouseMove(view.viewport(), at(view, x, -200))
    QTest.mouseRelease(view.viewport(), LEFT, alt, at(view, 200, -200))
    assert part(view, "R1").position == Point(200, -200)
    assert len(scene.connectivity.net_of_pin(part(view, "R1").id, 1).pins) == 1
    window.undo_action.trigger()

    scene.select([part(view, "R1").id])
    window.move_action.trigger()
    assert scene.tool.name == "move"
    QTest.mouseMove(view.viewport(), at(view, 100, 0))
    QTest.mouseMove(view.viewport(), at(view, 100, -200))
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert part(view, "R1").position == Point(100, 0) and scene.item_for(part(view, "R1").id).pos() == QPointF(100, 0)
    scene.select([part(view, "R1").id])
    window.move_action.trigger()
    scene.tool.move(QPointF(100, 0))
    scene.tool.press(QPointF(100, -200))
    assert part(view, "R1").position == Point(100, -200) and scene.tool.name == "select"
    assert len(scene.connectivity.net_of_pin(part(view, "R1").id, 1).pins) == 1


def test_a_graphics_card_can_be_turned_off(window: MainWindow, settings: Any) -> None:  # noqa: F811
    assert window.graphics_action.isChecked()
    window.graphics_action.trigger()
    assert settings.value("graphics") == "false"
    assert sheet_gl._LARGEST_TEXTURE >= 4096