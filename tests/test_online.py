"""The online library, against a server on this computer. Nothing here uses the internet."""

from __future__ import annotations

import io
import json
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from core import online
from core.engine.bindings import NgspiceLibrary
from core.model_index import ModelIndex
from core.online import DEFAULT_SOURCE, CancelledError, OnlineError, OnlineLibrary, Source
from tests.fake_ngspice import FakeNgspice
from tests.test_ui import close, make_window, view_of
from ui.main_window import MainWindow
from ui.online_dialog import OnlineDialog
from ui.theme import DARK

REVISION = "0123456789abcdef0123456789abcdef01234567"
DIODE = b".model DTEST D(IS=1n)\n"


def archive(files: dict[str, bytes], comment: str = REVISION) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as file:
        for name, content in files.items():
            file.writestr(name, content)
        file.comment = comment.encode()
    return data.getvalue()


FILES = {
    "r-main/LICENSE": b"GNU GENERAL PUBLIC LICENSE\n",
    "r-main/Models/diodes.lib": DIODE,
    "r-main/Models/opamp.sub": b".subckt OPTEST in+ in- out\nE1 out 0 in+ in- 1e5\n.ends\n",
    "r-main/setup.py": b"print('no')",
    "r-main/tool.exe": b"MZ",
}


class Server(ThreadingHTTPServer):
    """Stands in for GitHub: ``answers`` has status, headers and contents by path."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.answers: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.seen: list[tuple[str, dict[str, str]]] = []
        self.address = f"http://127.0.0.1:{self.server_address[1]}"
        about = {"description": "Test models", "license": {"name": "GNU General Public License v3.0"}, "size": 2000}
        self.answers["/repos/o/r"] = (200, {}, json.dumps(about).encode())
        self.answers["/o/r/archive/HEAD.zip"] = (302, {"Location": f"{self.address}/packed"}, b"")
        self.answers["/packed"] = (200, {}, archive(FILES))


class _Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        self.server.seen.append((self.path, dict(self.headers)))
        status, headers, data = self.server.answers.get(self.path, (404, {}, b""))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def library(server: Server, tmp_path: Path) -> OnlineLibrary:
    return OnlineLibrary(tmp_path / "online", server.address, server.address)


SOURCE = Source("o", "r")


# -- addresses ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://github.com/o/r", SOURCE),
        (" https://github.com/o/r.git/ ", SOURCE),
        ("o/r", SOURCE),
        ("github.com/o/r", SOURCE),
        ("https://github.com/o/r/tree/feature/x", Source("o", "r", "feature/x")),
        (DEFAULT_SOURCE.address, DEFAULT_SOURCE),
    ],
)
def test_addresses(text: str, expected: Source) -> None:
    assert Source.parse(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "o", "http://github.com/o/r", "https://example.com/o/r", "https://github.com.evil.org/o/r", "https://x@github.com/o/r", "../r",
     "o/..", "o/r/issues", "https://github.com/o/r/tree/../x", "o/r?x=1", "file:///c:/o/r"],
)  # fmt: skip
def test_other_addresses_are_refused(text: str) -> None:
    with pytest.raises(OnlineError):
        Source.parse(text)


# -- fetching ---------------------------------------------------------------------- #


def test_fetch_takes_out_the_models(server: Server, library: OnlineLibrary) -> None:
    told = library.describe(SOURCE)
    assert told.licence.startswith("GNU") and told.text == "Test models" and told.size == 2_048_000
    counts: list[int] = []
    found = library.fetch(SOURCE, told.licence, counts.append)
    names = sorted(path.relative_to(found.folder).as_posix() for path in found.folder.rglob("*") if path.is_file())
    assert names == ["LICENSE", "Models/diodes.lib", "Models/opamp.sub"] and found.files == 3
    assert found.revision == REVISION and found.licence_text.startswith("GNU GENERAL") and counts[-1] == len(server.answers["/packed"][2])
    assert library.collections() == [found] == [library.collection(SOURCE)]
    # Nothing about the user or the computer is told.
    assert all(headers["User-Agent"] == "OpenSimEDA" and "Cookie" not in headers for _, headers in server.seen)
    library.remove(found)
    assert not library.collections() and not found.folder.exists()


def test_dangerous_archives(server: Server, library: OnlineLibrary, tmp_path: Path) -> None:
    names = ("r/../../up.lib", "r/a/../../../up2.lib", "/abs/up3.lib", "r/c:/up4.lib", "r/nul.lib", "r\\..\\up5.lib", "r/ok:x.lib")
    server.answers["/packed"] = (200, {}, archive({name: DIODE for name in names} | {"r/binary.lib": b"\0\1\2"}))
    found = library.fetch(SOURCE)
    inside = {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*.lib")}
    base = found.folder.relative_to(tmp_path).as_posix()
    assert all(name.startswith(f"{base}/") for name in inside)
    assert f"{base}/ok_x.lib" in inside and not any("nul" in name or "binary" in name for name in inside)


def test_failures_leave_the_old_copy(server: Server, library: OnlineLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    old = library.fetch(SOURCE)
    good = server.answers["/packed"]
    for answer, said in (((200, {}, b"not a zip"), "damaged"), ((200, {}, archive({"r/readme.md": b"x"})), "no model files"),
                         ((500, {}, b""), "error 500"), ((403, {}, b""), "try again"),
                         ((302, {"Location": "http://localhost:1/x"}, b""), "not part of GitHub")):  # fmt: skip
        server.answers["/packed"] = answer
        with pytest.raises(OnlineError, match=said):
            library.fetch(SOURCE)
    server.answers["/packed"] = good
    with pytest.raises(CancelledError):
        library.fetch(SOURCE, is_cancelled=lambda: True)
    monkeypatch.setattr(online, "_LARGEST_ARCHIVE", 10)
    with pytest.raises(OnlineError, match="too large"):
        library.fetch(SOURCE)
    monkeypatch.undo()
    monkeypatch.setattr(online, "_MOST_FILES", 1)
    with pytest.raises(OnlineError, match="too large"):
        library.fetch(SOURCE)
    assert library.collections() == [old] and (old.folder / "Models" / "diodes.lib").read_bytes() == DIODE
    assert [path.name for path in library.folder.iterdir()] == ["o~r"]
    with pytest.raises(OnlineError, match="no such public"):
        library.describe(Source("o", "other"))


def test_without_a_connection(tmp_path: Path) -> None:
    library = OnlineLibrary(tmp_path, "http://127.0.0.1:9", "http://127.0.0.1:9")
    with pytest.raises(OnlineError, match="no connection"):
        library.describe(SOURCE)


# -- the dialog ----------------------------------------------------------------------- #


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def dialog(qtbot: QtBot, library: OnlineLibrary, settings: QSettings, tmp_path: Path) -> OnlineDialog:
    dialog = OnlineDialog(DARK, ModelIndex(tmp_path / "index.sqlite"), settings, library)
    qtbot.addWidget(dialog)
    dialog.source_field.setCurrentText("o/r")
    return dialog


def idle(qtbot: QtBot, dialog: OnlineDialog) -> None:
    qtbot.waitUntil(lambda: dialog._worker is None, timeout=10_000)


def test_nothing_is_asked_for_by_itself(qtbot: QtBot, server: Server, dialog: OnlineDialog) -> None:
    dialog.search_field.setText("DTEST")
    dialog.search()
    qtbot.wait(100)
    assert not server.seen and "Nothing has been fetched" in dialog.about.text()
    dialog.look_up()
    idle(qtbot, dialog)
    assert [path for path, _ in server.seen] == ["/repos/o/r"]
    assert "GNU General Public License v3.0" in dialog.about.text() and "2 MB" in dialog.about.text()


def test_fetch_search_and_choose(
    qtbot: QtBot, dialog: OnlineDialog, settings: QSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog.fetch_or_stop()
    idle(qtbot, dialog)
    assert dialog.fetch_button.text() == "Update" and settings.value("online") == SOURCE.address
    dialog.search_field.setText("test")
    dialog.search()
    assert sorted(dialog.list.item(row).text() for row in range(dialog.list.count())) == [
        "DTEST  (D)  diodes.lib", "OPTEST  (subcircuit)  opamp.sub",
    ]  # fmt: skip
    dialog.list.setCurrentRow(0)
    assert ".model DTEST" in dialog.text_view.toPlainText() or ".subckt OPTEST" in dialog.text_view.toPlainText()
    dialog.show_licence()
    assert dialog.text_view.toPlainText().startswith("GNU GENERAL") and not dialog.place_button.isEnabled()
    dialog.list.setCurrentRow(1)
    dialog._place()
    assert dialog.result() == QDialog.DialogCode.Accepted and dialog.entry is not None
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    dialog.remove()
    assert dialog.collection is None and not dialog._index.search("test") and not list(dialog.library.folder.iterdir())


def test_errors_are_shown(qtbot: QtBot, server: Server, dialog: OnlineDialog) -> None:
    dialog.source_field.setCurrentText("https://example.com/x/y")
    assert "github.com" in dialog.status.text()
    dialog.fetch_or_stop()
    assert dialog._worker is None and not server.seen
    dialog.source_field.setCurrentText("o/missing")
    dialog.fetch_or_stop()
    idle(qtbot, dialog)
    assert "no such public repository" in dialog.status.text() and dialog.fetch_button.isEnabled()


def test_a_model_goes_to_the_sheet(qtbot: QtBot, library: OnlineLibrary, settings: QSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    window: MainWindow = make_window(qtbot, settings, NgspiceLibrary(FakeNgspice()))
    try:
        found = library.fetch(SOURCE)
        window.model_index.build(found.folder)

        def choose(dialog: OnlineDialog) -> QDialog.DialogCode:
            dialog.entry = window.model_index.search("DTEST")[0]
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(OnlineDialog, "exec", choose)
        window.open_online_library()
        assert view_of(window).schematic.tool.name == "place"
    finally:
        close(window)
