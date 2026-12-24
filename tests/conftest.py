"""Shared fixtures. Qt is forced off-screen before anything can import it."""

from __future__ import annotations

import atexit
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Never the real one of whoever runs the tests.
os.environ["OPENSIMEDA_LIBRARY"] = str(Path(tempfile.gettempdir()) / f"opensimeda-tests-{os.getpid()}")
HOME = Path(os.environ.get("OPENSIMEDA_HOME") or Path.home() / "OpenSimEDA")  # only for tests that need a compiler
os.environ["OPENSIMEDA_HOME"] = f"{os.environ['OPENSIMEDA_LIBRARY']}-home"
for folder in ("OPENSIMEDA_LIBRARY", "OPENSIMEDA_HOME"):
    atexit.register(shutil.rmtree, os.environ[folder], True)

from core.models import Component, Netlist, Schematic, SymbolKind  # noqa: E402

@pytest.fixture(scope="session", autouse=True)
def empty_clipboard() -> Iterator[None]:
    """Empty the clipboard at the end: Qt's off-screen platform crashes on exit if it still holds something."""
    yield
    gui = sys.modules.get("PySide6.QtGui")
    if gui is not None and gui.QGuiApplication.instance() is not None and gui.QGuiApplication.platformName() == "offscreen":
        gui.QGuiApplication.clipboard().clear()


ROOT = Path(__file__).resolve().parent.parent
RunNgspice = Callable[..., dict[str, float]]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what needs the standard library if it is not here, as in a copy from GitHub."""
    if any((ROOT / "library").glob("*.lib")):
        return
    for item in items:
        if item.get_closest_marker("standard_library") is not None:
            item.add_marker(pytest.mark.skip(reason="the folder library/ is not here"))


def find_ngspice() -> str | None:
    """Return a console ngspice: $NGSPICE_EXE, the bundled one, or from PATH."""
    bundled = ROOT / "Spice64" / "bin" / "ngspice_con.exe"
    if override := os.environ.get("NGSPICE_EXE"):
        return shutil.which(override)
    if os.name == "nt" and bundled.is_file():
        return str(bundled)
    return shutil.which("ngspice_con") or shutil.which("ngspice")


@pytest.fixture
def run_ngspice(tmp_path: Path) -> RunNgspice:
    """Run a netlist in batch mode and return the requested expressions.

    ``analysis`` is an ngspice command such as ``op``. Skips without ngspice.
    """
    executable = find_ngspice()
    if executable is None:
        pytest.skip("no ngspice executable found")

    def run(netlist: Netlist, *expressions: str, analysis: str = "op") -> dict[str, float]:
        prints = [f"let result{i} = {text}\nprint result{i}" for i, text in enumerate(expressions)]
        control = [".control", analysis, *"\n".join(prints).splitlines(), "quit 0", ".endc"]
        deck = tmp_path / "deck.cir"
        deck.write_text("\n".join([netlist.title, *netlist.body, *control, ".end"]) + "\n", encoding="ascii")
        # The engine sets this for the DLL, and it would keep the program from its code models.
        environment = {name: value for name, value in os.environ.items() if name != "SPICE_SCRIPTS"}
        done = subprocess.run(
            [executable, "-b", str(deck)], capture_output=True, text=True, timeout=30, cwd=tmp_path, check=False, env=environment
        )
        found = dict(re.findall(r"^result(\d+) = (\S+)", done.stdout, re.MULTILINE))
        assert len(found) == len(expressions), f"{done.stdout}\n{done.stderr}\n{netlist.text}"
        return {text: float(found[str(i)]) for i, text in enumerate(expressions)}

    return run


Wiring = set[tuple[bool, frozenset[tuple[str, int]]]]


def is_part(part: Component) -> bool:
    """Tell whether it is a real part, rather than ground or a drawing."""
    return part.symbol.kind in (SymbolKind.DEVICE, SymbolKind.BLOCK, SymbolKind.INSTRUMENT)


def wiring(sheet: Schematic) -> Wiring:
    """Return which pins are connected, without regard to the names of the nets; each net tells whether it is ground."""
    connectivity = sheet.connectivity()
    nets: dict[int, tuple[bool, set[tuple[str, int]]]] = {}
    for part in sheet.components.values():
        if is_part(part):
            for pin in part.symbol.pins:
                net = connectivity.net_of_pin(part.id, pin.number)
                nets.setdefault(id(net), (net.is_ground, set()))[1].add((part.reference, pin.number))
    return {(is_ground, frozenset(pins)) for is_ground, pins in nets.values()}
