"""Writes down what the program was doing when it crashes or stops responding."""

from __future__ import annotations

import faulthandler
import logging
import platform
import traceback
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import TextIO

from PySide6.QtCore import QObject, QTimer, qVersion

logger = logging.getLogger(__name__)

_STARTED, _ENDED = "=== started", "=== ended normally"
_LARGEST = 200_000  # bytes; older records are dropped beyond this
_PATIENCE_S = 8.0


class CrashLog(QObject):
    """Keeps a file with the causes of crashes, unexpected errors and freezes.

    While the event loop runs, a timer keeps postponing a dump of all threads.
    A frozen window cannot postpone it, so the file shows where it is stuck.

    Args:
        path: The file; records of earlier runs are kept.
        patience: Seconds without response that count as a freeze.
    """

    def __init__(self, path: Path, patience: float = _PATIENCE_S, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.path = path
        self.ended_badly = False
        """Whether the run before this one crashed or was killed."""
        self._patience = patience
        self._file: TextIO | None = None
        try:
            earlier = path.read_text("utf-8", errors="replace") if path.is_file() else ""
            self.ended_badly = _STARTED in earlier and _ENDED not in earlier.rpartition(_STARTED)[2]
            path.parent.mkdir(parents=True, exist_ok=True)
            if len(earlier) > _LARGEST:
                path.write_text(earlier[-_LARGEST // 2 :], "utf-8")
            self._file = path.open("a", encoding="utf-8")
        except OSError as exc:
            logger.warning("no crash log can be written: %s", exc)
            return
        self._write(f"{_STARTED} {datetime.now():%Y-%m-%d %H:%M:%S}, Python {platform.python_version()}, Qt {qVersion()}")
        faulthandler.enable(self._file)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._postpone)
        self._timer.start(max(50, round(200 * patience / 2)))
        self._postpone()

    def _write(self, text: str) -> None:
        if self._file is not None:
            self._file.write(text + "\n")
            self._file.flush()

    def _postpone(self) -> None:
        if self._file is not None:
            faulthandler.dump_traceback_later(self._patience, file=self._file)

    def record(self, kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
        """Write down an error that nothing has handled."""
        self._write(f"--- {datetime.now():%H:%M:%S} unexpected error\n{''.join(traceback.format_exception(kind, error, trace))}")

    def close(self) -> None:
        """Note that the program ended as it should."""
        if self._file is None:
            return
        self._timer.stop()
        faulthandler.cancel_dump_traceback_later()
        faulthandler.disable()
        self._write(_ENDED)
        self._file.close()
        self._file = None