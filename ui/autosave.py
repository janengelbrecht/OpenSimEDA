"""Backups of unsaved work, and what is left of them after a crash.

Each window has a file of its own, and a lock that the system lets go of when
the program ends, however it ends. A backup whose lock is free is therefore
from a program that never came to delete it.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QSysInfo, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QListWidget, QPushButton, QVBoxLayout, QWidget

from core.models import ModelError, Project
from ui.document import Document

logger = logging.getLogger(__name__)

INTERVAL_S = 60.0
_ELSEWHERE_S = 5 * INTERVAL_S  # without a sign of life from a program on another computer


@dataclass(frozen=True)
class Backup:
    """Unsaved work of a program that stopped.

    Attributes:
        file: The backup.
        title: The name of the project.
        path: Where it was last saved, if it was.
        when: When the backup was made.
    """

    file: Path
    title: str
    path: Path | None
    when: datetime

    def project(self) -> Project:
        """Read the project.

        Raises:
            ModelError: if the file is damaged.
            OSError: if it cannot be read.
        """
        try:
            return Project.from_dict(json.loads(self.file.read_text("utf-8"))["project"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ModelError(f"the backup is damaged: {exc}") from exc


def _lock_of(file: Path) -> QLockFile:
    lock = QLockFile(str(file.with_suffix(".lock")))
    lock.setStaleLockTime(0)  # however old it is, it holds as long as the program runs
    return lock


def _is_left(file: Path) -> bool:
    lock = _lock_of(file)
    if lock.tryLock(0):
        lock.unlock()
        return True
    if lock.error() is not QLockFile.LockError.LockFailedError:
        return False
    # On a stick or a network drive, the program may have run on another computer. It would touch the file now and then.
    _process, host, _program = lock.getLockInfo()
    return bool(host) and host != QSysInfo.machineHostName() and time.time() - file.stat().st_mtime > _ELSEWHERE_S


def left_backups(folder: Path) -> list[Backup]:
    """Return the backups of programs that no longer run, the newest first."""
    found = []
    for file in folder.glob("*.json"):
        try:
            if not _is_left(file):
                continue
            data = json.loads(file.read_text("utf-8"))
            path = Path(data["path"]) if data.get("path") else None
            found.append(Backup(file, str(data["title"]), path, datetime.fromtimestamp(file.stat().st_mtime)))
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            logger.warning("%s is no backup: %s", file, exc)
    return sorted(found, key=lambda backup: backup.when, reverse=True)


def forget(backup: Backup) -> None:
    """Delete a backup."""
    for file in (backup.file, backup.file.with_suffix(".lock")):
        try:
            file.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("%s cannot be deleted: %s", file, exc)


class Autosave(QObject):
    """Writes a backup each minute while there is something unsaved.

    Args:
        document: What to look after.
        folder: Where the backups are.
        prepare: Called first, to put text that is being written into the project.
    """

    def __init__(self, document: Document, folder: Path, prepare: Callable[[], None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._document, self._prepare = document, prepare
        self.file = folder / f"{uuid.uuid4().hex}.json"
        self._lock: QLockFile | None = None
        self._written = ""
        self._has_failed = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.run)
        self._timer.start(round(INTERVAL_S * 1000))
        for signal in (document.saved, document.replaced, document.undo_stack.cleanChanged):
            signal.connect(self._discard_if_safe)

    def _discard_if_safe(self) -> None:
        if not self._document.is_modified:
            self.discard()

    def run(self) -> None:
        """Bring the backup up to date."""
        self._prepare()
        document = self._document
        if not document.is_modified:
            self.discard()
            return
        text = json.dumps({
            "version": 1, "title": document.title, "path": str(document.path or ""), "project": document.project.to_dict(),
        })  # fmt: skip
        try:
            if text == self._written and self.file.is_file():
                os.utime(self.file)
                return
            self.file.parent.mkdir(parents=True, exist_ok=True)
            if self._lock is None:
                lock = _lock_of(self.file)
                if not lock.tryLock(0):
                    raise OSError(f"cannot lock {self.file}")
                self._lock = lock
            part = self.file.with_suffix(".part")
            part.write_text(text, "utf-8")
            os.replace(part, self.file)  # so that a crash in the middle leaves the one before
        except OSError as exc:
            if not self._has_failed:
                logger.warning("no backup can be made: %s", exc)
            self._has_failed = True
            return
        self._written, self._has_failed = text, False

    def discard(self) -> None:
        """Delete the backup; the work is saved, or not wanted."""
        self._written = ""
        try:
            self.file.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("%s cannot be deleted: %s", self.file, exc)
        if self._lock is not None:
            self._lock.unlock()
            self._lock = None

    def close(self) -> None:
        """Stop, and delete the backup."""
        self._timer.stop()
        self.discard()


class RecoveryDialog(QDialog):
    """Offers the backups that a crash has left. Those that are not chosen are kept."""

    def __init__(self, backups: list[Backup], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Recover Unsaved Work")
        self.resize(560, 260)
        self._backups = list(backups)
        self.list = QListWidget()
        for backup in backups:
            place = f" \u2013 {backup.path}" if backup.path is not None else ", never saved"
            self.list.addItem(f"{backup.title}, {backup.when:%Y-%m-%d %H:%M}{place}")
        self.list.setCurrentRow(0)
        text = QLabel("The program stopped before this work was saved. A backup you open replaces no file until you save it.")
        text.setWordWrap(True)
        buttons = QDialogButtonBox()
        self.open_button = QPushButton("&Open Backup")
        self.delete_button = QPushButton("&Delete Backup")
        buttons.addButton(self.open_button, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.delete_button, QDialogButtonBox.ButtonRole.DestructiveRole)
        buttons.addButton("Ask &Next Time", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.delete_button.clicked.connect(self._delete)
        layout = QVBoxLayout(self)
        for widget in (text, self.list, buttons):
            layout.addWidget(widget)

    @property
    def chosen(self) -> Backup | None:
        """The backup that is marked."""
        row = self.list.currentRow()
        return self._backups[row] if 0 <= row < len(self._backups) else None

    def _delete(self) -> None:
        if (backup := self.chosen) is None:
            return
        forget(backup)
        self._backups.remove(backup)
        self.list.takeItem(self.list.currentRow())
        if not self._backups:
            self.reject()
