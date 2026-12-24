"""How much of the computer simulations may use: processors, memory and disk."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path

from core.errors import NgspiceError

PROCESSORS_VARIABLE = "OPENSIMEDA_THREADS"
FOLDER_VARIABLE = "OPENSIMEDA_TEMP"
DISK_RESERVE = 512 * 1024 * 1024
"""Bytes that are always left free on the disk."""

MEMORY_LIMIT = 512 * 1024 * 1024
"""Bytes of results that are kept in RAM, for all runs together."""

_FOLDER_RE = re.compile(r"opensimeda-p(\d+)-\w+")
_STILL_ACTIVE = 259
_QUERY_LIMITED_INFORMATION = 0x1000


class StorageError(NgspiceError):
    """There is no room for the results."""


def processors() -> int:
    """Return how many processor cores may be used at a time.

    Unless the user has chosen, one core is left for everything else.
    """
    available = os.cpu_count() or 1
    try:
        return min(max(int(os.environ[PROCESSORS_VARIABLE]), 1), available)
    except (KeyError, ValueError):
        return max(1, available - 1)


def set_processors(count: int) -> None:
    """Limit the processor cores, also for processes that are started later. 0 restores the default."""
    if count > 0:
        os.environ[PROCESSORS_VARIABLE] = str(count)
    else:
        os.environ.pop(PROCESSORS_VARIABLE, None)


class Budget:
    """Shares a limited amount between many users."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        """What has been taken and not given back."""
        return self._used

    def take(self, amount: int) -> bool:
        """Take some of it; returns False, and takes nothing, if there is not enough left."""
        with self._lock:
            if self._used + amount > self.limit:
                return False
            self._used += amount
            return True

    def give_back(self, amount: int) -> None:
        """Return what was taken."""
        with self._lock:
            self._used -= amount


memory = Budget(MEMORY_LIMIT)


def new_folder(directory: Path | None = None) -> tempfile.TemporaryDirectory[str]:
    """Create a folder for data, which is removed with the object.

    The name tells which process it belongs to, so :func:`clean_up` can find
    out whether it was left behind. ``OPENSIMEDA_TEMP`` chooses another disk.
    """
    place = directory or os.environ.get(FOLDER_VARIABLE) or None
    return tempfile.TemporaryDirectory(prefix=f"opensimeda-p{os.getpid()}-", dir=place, ignore_cleanup_errors=True)


def clean_up() -> int:
    """Remove the data of programs that did not end normally; returns how many folders."""
    removed = 0
    place = Path(os.environ.get(FOLDER_VARIABLE) or tempfile.gettempdir())
    for folder in place.glob("opensimeda-p*"):
        match = _FOLDER_RE.fullmatch(folder.name)
        if match is not None and not is_running(int(match.group(1))) and folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)
            removed += not folder.exists()
    return removed


def is_running(process: int) -> bool:
    """Tell whether there is a process with this number."""
    if os.name != "nt":
        try:
            os.kill(process, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(_QUERY_LIMITED_INFORMATION, False, process)
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it belongs to someone else
    code = ctypes.c_ulong()
    kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
    kernel.CloseHandle(ctypes.c_void_p(handle))
    return code.value == _STILL_ACTIVE


def require_space(folder: str | os.PathLike[str], size: int) -> None:
    """Make sure that a file fits on the disk.

    Raises:
        StorageError: if it would fill the disk.
    """
    free = shutil.disk_usage(folder).free
    if free < size + DISK_RESERVE:
        raise StorageError(
            f"the disk with {folder} is nearly full ({free / 1e9:.1f} GB left), so the simulation was stopped. "
            "Free some space, or keep fewer signals with a .save directive"
        )
