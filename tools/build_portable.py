"""Makes a folder with the program and its own Python, which runs from a USB stick without being installed.

    python -m tools.build_portable FOLDER

Windows only. The folder must not exist. Nothing is fetched: Python and the packages are copied from this computer.
Start it with OpenSimEDA.bat. Everything that is saved by the program itself ends up in program/user.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

from tools.list_files import GROUPS, ROOT, files_of

_PACKAGES = ("PySide6_Essentials", "shiboken6", "numpy", "scipy", "pyqtgraph", "PyOpenGL", "colorama")
"""What the program imports. PySide6_Addons, with a whole web browser, is not needed."""
_LEAVE_OUT = shutil.ignore_patterns("__pycache__", "site-packages", "test", "idlelib", "turtledemo", "ensurepip", "tkinter", "lib2to3")
_RUNTIME = ("python.exe", "pythonw.exe", "*.dll", "LICENSE.txt")
_START = """@echo off
rem Starts OpenSimEDA from wherever this folder is. No installation and no administrator is needed.
start "" "%~dp0python\\pythonw.exe" -E -s "%~dp0program\\main.py" %*
"""
_ABOUT = """OpenSimEDA, portable

Start OpenSimEDA.bat. The program needs no installation, and leaves nothing on the computer except what you save there.
Settings, your own parts and backups are in program\\user. To update, replace everything but that folder.
"""


def package_files(name: str) -> Iterator[tuple[Path, Path]]:
    """Yield the files of an installed package, with their places below site-packages."""
    for file in importlib.metadata.files(name) or ():
        if ".." not in file.parts and "__pycache__" not in file.parts and not {"tests", "examples"} & set(file.parts[1:2]):
            yield Path(str(file.locate())), Path(*file.parts)


def build(target: Path) -> int:
    """Make the folder and return its size in bytes."""
    if sys.platform != "win32":
        raise SystemExit("this works on Windows only")
    if target.exists():
        raise SystemExit(f"{target} exists already")
    python, base = target / "python", Path(sys.base_prefix)
    python.mkdir(parents=True)
    for pattern in _RUNTIME:
        for file in base.glob(pattern):
            shutil.copy2(file, python / file.name)
    for folder in ("DLLs", "Lib"):
        shutil.copytree(base / folder, python / folder, ignore=_LEAVE_OUT)
    for name in _PACKAGES:
        for source, place in package_files(name):
            goal = python / "Lib" / "site-packages" / place
            goal.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, goal)
    program = target / "program"
    for group in GROUPS[:4]:
        for relative in files_of(group):
            goal = program / relative
            goal.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, goal)
    (program / "portable").write_text("This file tells the program to keep everything in the folder user.\n", "utf-8")
    (target / "OpenSimEDA.bat").write_text(re.sub(r"\n", "\r\n", _START), "ascii", newline="")
    (target / "README.txt").write_text(_ABOUT, "ascii")
    return sum(file.stat().st_size for file in target.rglob("*") if file.is_file())


def main() -> None:
    """Read the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder.resolve()
    print(f"made {folder}, {build(folder) / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
