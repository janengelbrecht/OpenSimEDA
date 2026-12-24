"""Draws large sheets with the graphics card and prints figures as JSON. Run by ``test_canvas.py``.

It needs a real display, which the other tests must not have, so it is a
program of its own. It draws into memory: a window that is covered by others
would not be painted, and nothing is shown on the screen.

    python -m tests.gl_probe <parts> <width> <height> [picture prefix]
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections.abc import Callable
from typing import cast

os.environ["OPENSIMEDA_OPENGL"] = "0"  # the views themselves are drawn in software; this program provides OpenGL

import numpy as np  # noqa: E402
from PySide6.QtCore import QPoint, QRectF, QSize  # noqa: E402
from PySide6.QtGui import QImage, QOffscreenSurface, QOpenGLContext, QPainter, QSurfaceFormat  # noqa: E402
from PySide6.QtOpenGL import QOpenGLFramebufferObject, QOpenGLFramebufferObjectFormat, QOpenGLPaintDevice  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from core.editing import DragPlan  # noqa: E402
from core.models import Point, Project, Schematic  # noqa: E402
from core.symbols import BUILTIN_SYMBOLS  # noqa: E402
from ui.document import Document  # noqa: E402
from ui.scene import SchematicScene  # noqa: E402
from ui.theme import DARK  # noqa: E402
from ui.view import SchematicView  # noqa: E402


def large_sheet(count: int) -> Schematic:
    """Return a sheet with many wired parts."""
    sheet = Schematic("Main")
    names = ("resistor", "capacitor", "npn", "opamp", "diode", "nmos")
    for index in range(count):
        x, y = index % 40 * 140, index // 40 * 120
        part = sheet.place(BUILTIN_SYMBOLS[names[index % len(names)]], Point(x, y), reference=f"U{index}")
        at = part.pin_position(1)
        sheet.add_wire_path([at, Point(at.x, at.y - 20), Point(at.x + 60, at.y - 20)])
    return sheet


def main() -> None:
    count, width, height = (int(text) for text in sys.argv[1:4])
    application = QApplication([])
    wanted = QSurfaceFormat()
    wanted.setSamples(4)
    context, surface = QOpenGLContext(), QOffscreenSurface()
    surface.create()
    if not context.create() or not context.makeCurrent(surface):
        print(json.dumps({"skipped": "no OpenGL"}))
        return
    gl = context.functions()
    kind = QOpenGLFramebufferObjectFormat()
    kind.setSamples(4)
    kind.setAttachment(QOpenGLFramebufferObject.Attachment.CombinedDepthStencil)
    target = QOpenGLFramebufferObject(QSize(width, height), kind)

    document = Document()
    document.project = Project.single(large_sheet(count))
    scene = SchematicScene(document, "Main", DARK)
    view = SchematicView(scene)
    view.resize(width, height)
    view.viewport().resize(width, height)
    application.processEvents()
    view.fit()

    def draw(at_once: bool = True) -> float:
        start = time.perf_counter()
        target.bind()
        device = QOpenGLPaintDevice(width, height)
        painter = QPainter(device)
        painter.setRenderHints(view.renderHints())
        if at_once:
            view.paint_at_once(painter)
        else:
            view.render(painter, QRectF(0, 0, width, height), view.viewport().rect())
        painter.end()
        gl.glFinish()
        return (time.perf_counter() - start) * 1000

    def frames(change: Callable[[int], object]) -> float:
        times = []
        for index in range(20):
            change(index)
            times.append(draw())
        return round(statistics.median(times), 2)

    def pixels() -> np.ndarray[tuple[int, ...], np.dtype[np.uint8]]:
        image = target.toImage().convertToFormat(QImage.Format.Format_RGB32)
        data = np.frombuffer(image.constBits(), dtype=np.uint8)
        return cast("np.ndarray[tuple[int, ...], np.dtype[np.uint8]]", data.reshape(height, width, 4)[:, :, :3].copy())

    figures: dict[str, object] = {"renderer": gl.glGetString(0x1F01), "first": round(draw(), 1)}
    figures["failed"] = view._renderer.has_failed
    figures["zoom"] = frames(lambda index: view.zoom_by(1.01 if index % 2 else 1 / 1.01))
    figures["bytes"] = view._renderer.size_in_bytes
    view.zoom_by(1 / view.zoom)
    figures["pan"] = frames(lambda _index: view._pan(QPoint(7, 3)))
    scene.select([next(iter(scene.sheet.components))])
    figures["drag"] = frames(lambda index: scene.selectedItems()[0].moveBy(10, 0))
    start = time.perf_counter()
    plan = DragPlan(scene.sheet, scene.selected_ids)
    figures["plan"] = round((time.perf_counter() - start) * 1000, 1)
    start = time.perf_counter()
    plan.paths(Point(200, 60))
    figures["route"] = round((time.perf_counter() - start) * 1000, 1)
    scene.clearSelection()
    scene.refresh()
    draw()
    fast = pixels().astype(int)
    if len(sys.argv) > 4:
        target.toImage().save(f"{sys.argv[4]}-fast.png")
    draw(at_once=False)
    slow = pixels().astype(int)
    if len(sys.argv) > 4:
        target.toImage().save(f"{sys.argv[4]}-slow.png")
    background = np.array(slow[0, 0])
    figures["drawn_fast"] = round(float((np.abs(fast - background).max(axis=2) > 60).mean()), 5)
    figures["drawn_slow"] = round(float((np.abs(slow - background).max(axis=2) > 60).mean()), 5)
    figures["difference"] = round(float(np.abs(fast - slow).mean()), 3)
    print(json.dumps(figures), flush=True)
    view._renderer.release()
    # In this order: nothing of OpenGL or of the window may outlive the application.
    del view, scene, plan, target
    context.doneCurrent()
    del gl, context, surface
    del application


if __name__ == "__main__":
    main()