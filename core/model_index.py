"""A searchable index of a folder with model files, however large.

The names, and where they are, go into an SQLite file. The files themselves are
only read again when one of their models is used.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from core.library import Definition, LibraryError, definitions, plain_name
from core.spice_text import decode_text

_PATTERN = re.compile(r"^[ \t]*\.(model|subckt)[ \t]+([^\s(]+)[ \t(]*(\w*)", re.IGNORECASE | re.MULTILINE)
# Anything else may hold models: collections use suffixes such as .lb5 and .dio.
_NOT_TEXT = frozenset(
    ".asc .asy .plt .html .htm .pdf .zip .rar .7z .gif .jpg .jpeg .png .bmp .ico .wav .log .djvu .exe .dll .bak .raw .doc"
    " .docx .xls .xlsx .m .as .chm .hlp .db .sqlite".split()
)
_LARGEST = 100_000_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, path TEXT UNIQUE, stamp INTEGER, size INTEGER);
CREATE TABLE IF NOT EXISTS models (key TEXT, name TEXT, kind TEXT, file INTEGER);
CREATE INDEX IF NOT EXISTS models_by_key ON models (key);
CREATE INDEX IF NOT EXISTS models_by_file ON models (file);
"""


@dataclass(frozen=True)
class IndexEntry:
    """A model that was found in a file."""

    name: str
    kind: str
    path: Path


class ModelIndex:
    """The index in one SQLite file. Each call opens it, so any thread may call."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _open(self) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=20)
            connection.executescript(_SCHEMA)
        except (OSError, sqlite3.Error) as exc:
            raise LibraryError(f"cannot open the model index {self.path}: {exc}") from exc
        return connection

    def build(
        self, folder: Path, progress: Callable[[int, int], None] | None = None, is_cancelled: Callable[[], bool] | None = None
    ) -> int:
        """Index a folder, reading only files that have changed since the last time.

        Args:
            progress: Called with the number of files that are done, and of all.
            is_cancelled: Tells if the work should stop; what is done is kept.

        Returns:
            The number of models in the index.
        """
        folder = folder.resolve()
        found = list(_text_files(folder))
        with closing(self._open()) as connection:
            try:
                known = {path: (number, stamp, size) for number, path, stamp, size in connection.execute("SELECT * FROM files")}
                below = str(folder) + os.sep
                gone = {path for path in known if path.startswith(below)} - {path for path, _, _ in found}
                for path in gone:
                    _forget(connection, known[path][0])
                for done, (path, stamp, size) in enumerate(found, start=1):
                    if is_cancelled is not None and is_cancelled():
                        break
                    if path not in known or known[path][1:] != (stamp, size):
                        if path in known:
                            _forget(connection, known[path][0])
                        _read(connection, path, stamp, size)
                    if done % 200 == 0:
                        connection.commit()
                    if progress is not None and (done % 50 == 0 or done == len(found)):
                        progress(done, len(found))
                connection.commit()
            except sqlite3.Error as exc:
                raise LibraryError(f"cannot write the model index: {exc}") from exc
        return len(self)

    def __len__(self) -> int:
        if not self.path.is_file():
            return 0
        with closing(self._open()) as connection:
            return int(connection.execute("SELECT count(*) FROM models").fetchone()[0])

    def search(self, text: str, limit: int = 50) -> list[IndexEntry]:
        """Return models whose name contains the text; those that start with it come first."""
        key = plain_name(text)
        if len(key) < 2 or not self.path.is_file():
            return []
        query = (
            "SELECT name, kind, path FROM (SELECT * FROM models WHERE {} GROUP BY key, file ORDER BY length(key), key LIMIT ?)"
            " JOIN files ON files.id = file ORDER BY length(key), key, path"
        )
        with closing(self._open()) as connection:
            try:
                rows = connection.execute(query.format("key >= ? AND key < ?"), (key, key + "\uffff", limit)).fetchall()
                if len(rows) < limit:
                    condition = "key LIKE ? AND NOT (key >= ? AND key < ?)"
                    rows += connection.execute(
                        query.format(condition), (f"%{key}%", key, key + "\uffff", limit - len(rows))
                    ).fetchall()
            except sqlite3.Error as exc:
                raise LibraryError(f"cannot read the model index: {exc}") from exc
        return [IndexEntry(name, kind, Path(path)) for name, kind, path in rows]


def read_entry(entry: IndexEntry) -> tuple[Definition, str]:
    """Return a model, and the text of its file.

    Raises:
        LibraryError: if the file is gone, or has changed.
    """
    try:
        text = decode_text(entry.path.read_bytes())
    except OSError as exc:
        raise LibraryError(f"cannot read {entry.path}: {exc.strerror}") from exc
    for item in definitions(text, is_strict=False):
        if item.name.casefold() == entry.name.casefold():
            return item, text
    raise LibraryError(f"{entry.name} is no longer in {entry.path.name}, or is damaged there")


def _text_files(folder: Path) -> Iterator[tuple[str, int, int]]:
    for place, _, names in os.walk(folder):
        for name in names:
            if os.path.splitext(name)[1].lower() in _NOT_TEXT:
                continue
            path = os.path.join(place, name)
            try:
                status = os.stat(path)
            except OSError:
                continue
            if status.st_size <= _LARGEST:
                yield path, status.st_mtime_ns, status.st_size


def _forget(connection: sqlite3.Connection, number: int) -> None:
    connection.execute("DELETE FROM models WHERE file = ?", (number,))
    connection.execute("DELETE FROM files WHERE id = ?", (number,))


def _read(connection: sqlite3.Connection, path: str, stamp: int, size: int) -> None:
    try:
        text = decode_text(Path(path).read_bytes())
    except OSError:
        return
    number = connection.execute("INSERT INTO files (path, stamp, size) VALUES (?, ?, ?)", (path, stamp, size)).lastrowid
    rows = []
    for match in _PATTERN.finditer(text):
        kind = "SUBCKT" if match.group(1).lower() == "subckt" else match.group(3).upper()
        rows.append((plain_name(match.group(2)), match.group(2), kind, number))
    connection.executemany("INSERT INTO models VALUES (?, ?, ?, ?)", rows)