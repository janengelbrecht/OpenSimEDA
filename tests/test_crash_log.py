"""The crash log: freezes, crashes and unexpected errors leave a trace."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from pytestqt.qtbot import QtBot

from ui.crash_log import CrashLog

ROOT = Path(__file__).resolve().parent.parent


def frozen_here(seconds: float) -> None:
    time.sleep(seconds)


def test_a_freeze_is_written_down_with_the_place(qtbot: QtBot, tmp_path: Path) -> None:
    log = CrashLog(tmp_path / "crash.log", patience=2.0)
    qtbot.wait(2600)
    assert "Timeout" not in log.path.read_text("utf-8")  # not while it responds
    frozen_here(2.6)
    log.close()
    text = log.path.read_text("utf-8")
    assert "Timeout" in text and "in frozen_here" in text


def test_a_crash_is_noticed_at_the_next_start(qtbot: QtBot, tmp_path: Path) -> None:
    path = tmp_path / "crash.log"
    script = (
        "import os, sys; from pathlib import Path; from PySide6.QtCore import QCoreApplication; from ui.crash_log import CrashLog\n"
        "app = QCoreApplication([]); log = CrashLog(Path(sys.argv[1]))\n"
        "def broken_place(): os.abort()\n"
        "broken_place()"
    )
    done = subprocess.run([sys.executable, "-c", script, str(path)], cwd=ROOT, capture_output=True, timeout=60, check=False)
    assert done.returncode != 0
    assert "in broken_place" in path.read_text("utf-8")
    log = CrashLog(path)
    assert log.ended_badly
    log.close()
    again = CrashLog(path)
    assert not again.ended_badly
    again.close()


def test_unexpected_errors_are_kept(qtbot: QtBot, tmp_path: Path) -> None:
    log = CrashLog(tmp_path / "crash.log")
    try:
        raise ValueError("odd")
    except ValueError as exc:
        log.record(type(exc), exc, exc.__traceback__)
    log.close()
    assert "ValueError: odd" in log.path.read_text("utf-8")


def test_a_folder_that_cannot_be_written_does_no_harm(qtbot: QtBot, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    log = CrashLog(tmp_path / "file" / "crash.log")
    log.record(ValueError, ValueError("odd"), None)
    log.close()