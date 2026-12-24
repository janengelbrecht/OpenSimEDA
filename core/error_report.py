"""Packs what is needed to find a mistake in the program, without names of people or folders."""

from __future__ import annotations

import getpass
import io
import platform
import re
import socket
import zipfile
from pathlib import Path

_SHORTEST = 3  # letters; replacing shorter names would destroy the text


def anonymous(text: str, user: str | None = None, home: Path | None = None, computer: str | None = None) -> str:
    """Return a text without the home folder, the name of the user and that of the computer.

    What follows the home folder in a path is left out too, except for files of
    the program itself and of Python: the names of folders can tell a lot.
    """
    home = home or Path.home()
    if user is None:
        try:
            user = getpass.getuser()
        except (OSError, KeyError, ImportError):
            user = home.name
    computer = socket.gethostname() if computer is None else computer
    root = str(Path(__file__).resolve().parent.parent)

    def pattern(path: str) -> str:
        return r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", path.rstrip("\\/")))

    text = re.sub(pattern(root) + r"(?=[\\/\"'\s]|$)", "<program>", text, flags=re.IGNORECASE)

    def shortened(match: re.Match[str]) -> str:
        rest = match.group(1)
        inside = re.search(r"[\\/](?:site-packages|Lib|lib|python[\d.]*)[\\/].*", rest)
        return f"<home>{inside.group(0)}" if inside is not None else "<home>/..."

    # A path ends with the line, a quotation mark or a character that no name can have.
    text = re.sub(pattern(str(home)) + r"((?:[\\/]+[^\\/:*?\"'<>|\r\n]+)*[\\/]*)", shortened, text, flags=re.IGNORECASE)
    for name, mark in ((user, "<user>"), (home.name, "<user>"), (computer, "<computer>")):
        if len(name) >= _SHORTEST:
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", mark, text, flags=re.IGNORECASE)
    return text


def system_text(versions: str = "") -> str:
    """Describe the computer, without anything that points to its owner."""
    return f"System: {platform.system()} {platform.release()} ({platform.machine()})\nPython: {platform.python_version()}\n{versions}".rstrip() + "\n"


def packed(report: str, circuit: str = "") -> bytes:
    """Return a ZIP file with the report, and the circuit if there is one."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.txt", report)
        if circuit:
            archive.writestr("circuit.osim", circuit)
    return buffer.getvalue()
