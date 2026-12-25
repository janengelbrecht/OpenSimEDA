"""ctypes declarations for the ngspice shared library (``sharedspice.h``).

Observed behaviour of ngspice 47 that the header does not mention, or gets wrong:

* ``BGThreadRunning`` receives *True when the thread has stopped*.
* ``ngSpice_running`` stays false for a moment after ``bg_run``.
* ``ngSpice_nospinit`` crashes when called before ``ngSpice_Init``, so it is
  not used; ``SPICE_SCRIPTS`` points ngspice to our own ``spinit`` instead.
* ``save none`` stays in effect until the process ends.
* The memory needed for a whole transient run is checked in advance, even if
  nothing is stored, unless ``no_mem_check`` is set.
* ``bg_resume`` on a finished run starts it again. With several analyses in the
  deck it first repeats the finished ones, which destroys the paused state, and
  then sends stale data.
* After ``ControlledExit`` every later circuit is rejected as well: the count of
  parameter errors is never cleared, not by ``ngSpice_Init`` or
  ``ngSpice_Reset`` either. Only unloading the library helps.
"""

from __future__ import annotations

import _ctypes
import ctypes
import ctypes.util
import os
import sys
import time
from collections.abc import Callable, Iterator
from ctypes import CFUNCTYPE, POINTER, Structure, c_bool, c_char_p, c_double, c_int, c_short, c_void_p
from pathlib import Path
from typing import Any

from core.errors import NgspiceError as NgspiceError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SPINIT_DIRECTORY = Path(__file__).resolve().parent / "scripts"
LIBRARY_VARIABLE = "NGSPICE_LIBRARY"


# --------------------------------------------------------------------------- #
# Structures
# --------------------------------------------------------------------------- #


class NgComplex(Structure):
    """``ngcomplex_t``"""

    _fields_ = [("real", c_double), ("imag", c_double)]


class VectorInfo(Structure):
    """``vector_info``, returned by ``ngGet_Vec_Info``."""

    _fields_ = [
        ("name", c_char_p),
        ("type", c_int),
        ("flags", c_short),
        ("real_data", POINTER(c_double)),
        ("complex_data", POINTER(NgComplex)),
        ("length", c_int),
    ]


class VecValues(Structure):
    """``vecvalues``: one vector's value at one accepted time point."""

    _fields_ = [
        ("name", c_char_p),
        ("creal", c_double),
        ("cimag", c_double),
        ("is_scale", c_bool),
        ("is_complex", c_bool),
    ]


class VecValuesAll(Structure):
    """``vecvaluesall``"""

    _fields_ = [("count", c_int), ("index", c_int), ("vectors", POINTER(POINTER(VecValues)))]


class VecInfo(Structure):
    """``vecinfo``"""

    _fields_ = [
        ("number", c_int),
        ("name", c_char_p),
        ("is_real", c_bool),
        ("vector", c_void_p),
        ("scale", c_void_p),
    ]


class VecInfoAll(Structure):
    """``vecinfoall``: describes a plot just before its simulation starts.

    ``name`` is the analysis title (``Transient Analysis``) and ``type`` is the
    plot name (``tran1``).
    """

    _fields_ = [
        ("name", c_char_p),
        ("title", c_char_p),
        ("date", c_char_p),
        ("type", c_char_p),
        ("count", c_int),
        ("vectors", POINTER(POINTER(VecInfo))),
    ]


class EventData(Structure):
    """``evt_data``: one value change on a digital node."""

    _fields_ = [("is_operating_point", c_int), ("time", c_double), ("value", c_char_p)]


class EventNodeData(Structure):
    """``evt_shared_data``"""

    _fields_ = [("points", POINTER(POINTER(EventData))), ("count", c_int)]


# --------------------------------------------------------------------------- #
# Callback types; the last argument is always the caller's user data
# --------------------------------------------------------------------------- #

SendChar = CFUNCTYPE(c_int, c_char_p, c_int, c_void_p)
SendStat = CFUNCTYPE(c_int, c_char_p, c_int, c_void_p)
ControlledExit = CFUNCTYPE(c_int, c_int, c_bool, c_bool, c_int, c_void_p)
SendData = CFUNCTYPE(c_int, POINTER(VecValuesAll), c_int, c_int, c_void_p)
SendInitData = CFUNCTYPE(c_int, POINTER(VecInfoAll), c_int, c_void_p)
BGThreadRunning = CFUNCTYPE(c_int, c_bool, c_int, c_void_p)

GetVoltage = CFUNCTYPE(c_int, POINTER(c_double), c_double, c_char_p, c_int, c_void_p)
"""Asks for the voltage of an ``external`` source: result, time and name."""
GetSync = CFUNCTYPE(c_int, c_double, POINTER(c_double), c_double, c_int, c_int, c_int, c_void_p)
"""Offers to change the time step: time, step, last step, whether it is repeated, and place."""

PROTOTYPES: dict[str, tuple[Any, tuple[Any, ...]]] = {
    "ngSpice_Init": (
        c_int,
        (SendChar, SendStat, ControlledExit, SendData, SendInitData, BGThreadRunning, c_void_p),
    ),
    "ngSpice_Command": (c_int, (c_char_p,)),
    "ngSpice_Circ": (c_int, (POINTER(c_char_p),)),
    "ngGet_Vec_Info": (POINTER(VectorInfo), (c_char_p,)),
    "ngSpice_CurPlot": (c_char_p, ()),
    "ngSpice_AllPlots": (POINTER(c_char_p), ()),
    "ngSpice_AllVecs": (POINTER(c_char_p), (c_char_p,)),
    "ngSpice_Init_Sync": (c_int, (GetVoltage, GetVoltage, GetSync, POINTER(c_int), c_void_p)),
    "ngGet_Evt_NodeInfo": (POINTER(EventNodeData), (c_char_p,)),
    "ngSpice_AllEvtNodes": (POINTER(c_char_p), ()),
}
"""Result and argument types of every function the engine calls."""

XSPICE_FUNCTIONS = frozenset({"ngGet_Evt_NodeInfo", "ngSpice_AllEvtNodes"})
_OPTIONAL = XSPICE_FUNCTIONS | {"ngSpice_Init_Sync"}


# --------------------------------------------------------------------------- #
# GIL state
# --------------------------------------------------------------------------- #

_ensure_gil = ctypes.pythonapi.PyGILState_Ensure
_ensure_gil.restype = c_int
_ensure_gil.argtypes = []
_release_gil = ctypes.pythonapi.PyGILState_Release
_release_gil.restype = None
_release_gil.argtypes = [c_int]


def pin_thread_state() -> int:
    """Keep this foreign thread's Python state alive between callbacks.

    Otherwise ctypes creates and destroys a thread state on every callback,
    which costs far more than the callback itself. Must be undone on the same
    thread with :func:`unpin_thread_state`.
    """
    return int(_ensure_gil())


def unpin_thread_state(token: int) -> None:
    """Undo one :func:`pin_thread_state`."""
    _release_gil(token)


# --------------------------------------------------------------------------- #
# Library
# --------------------------------------------------------------------------- #


def decode(data: bytes | None) -> str:
    """Decode a C string from ngspice."""
    return (data or b"").decode("utf-8", errors="replace")


def decode_list(pointer: Any) -> list[str]:
    """Decode a NULL-terminated array of C strings."""
    names: list[str] = []
    if pointer:
        while (item := pointer[len(names)]) is not None:
            names.append(decode(item))
    return names


def _wait_until_unloaded(name: str, timeout: float = 5.0) -> None:
    """Wait for Windows to remove a library from memory.

    The thread of a simulation keeps ngspice loaded until it has ended, which is
    a little after ngspice reports it. Loading again before that would give the
    same library back, with its old state.
    """
    find = ctypes.WinDLL("kernel32").GetModuleHandleW
    find.argtypes, find.restype = [ctypes.c_wchar_p], ctypes.c_void_p
    deadline = time.monotonic() + timeout
    while find(name):
        if time.monotonic() > deadline:
            raise OSError("it is still in use")
        time.sleep(0.001)


class NgspiceLibrary:
    """A loaded ngspice library with typed functions.

    ngspice keeps global state, so there can be only one per process, and only
    one session may use it at a time.

    Args:
        dll: A ``CDLL``, or anything whose attributes are ctypes functions.
        codemodels: XSPICE ``.cm`` files to load on initialization.
        load: Loads the library again after it was unloaded. Without it,
            :meth:`reload` does nothing.
    """

    def __init__(
        self, dll: Any, codemodels: tuple[Path, ...] = (), load: Callable[[], ctypes.CDLL] | None = None
    ) -> None:
        self.codemodels = codemodels
        self.callbacks: tuple[Any, ...] = ()
        self.owner: object = None  # whose callbacks ngspice calls, as set by the session
        """Keeps the registered callbacks alive for as long as ngspice may call them."""
        self._load = load
        self._bind(dll)

    def _bind(self, dll: Any) -> None:
        self._dll = dll
        self._functions: dict[str, Any] = {}
        for name, (result, arguments) in PROTOTYPES.items():
            try:
                function = getattr(dll, name)
            except AttributeError as exc:
                if name in _OPTIONAL:
                    continue
                raise NgspiceError(f"the ngspice library has no function {name}") from exc
            function.restype = result
            function.argtypes = arguments
            self._functions[name] = function

    def reload(self) -> None:
        """Unload the library and load it afresh, which clears all its state.

        No simulation may be running. It must be initialized again afterwards.

        Raises:
            NgspiceError: if it cannot be loaded again.
        """
        if self._load is None:
            return
        self._functions = {}
        try:
            if sys.platform == "win32":
                _ctypes.FreeLibrary(self._dll._handle)
                _wait_until_unloaded(self._dll._name)
            else:
                _ctypes.dlclose(self._dll._handle)
            self._bind(self._load())
        except OSError as exc:
            raise NgspiceError(f"cannot load the ngspice library again: {exc}") from exc
        self.callbacks = ()

    @property
    def has_xspice(self) -> bool:
        """Whether the library was built with XSPICE."""
        return XSPICE_FUNCTIONS <= self._functions.keys()

    def call(self, name: str, *arguments: Any) -> Any:
        """Call a library function by its C name."""
        try:
            function = self._functions[name]
        except KeyError:
            raise NgspiceError(f"the ngspice library has no function {name}") from None
        return function(*arguments)


_loaded: dict[Path, NgspiceLibrary] = {}


def library_candidates() -> Iterator[Path]:
    """Yield the places to look for ngspice, best first."""
    if override := os.environ.get(LIBRARY_VARIABLE):
        yield Path(override)
        return
    if sys.platform == "win32":
        yield PROJECT_ROOT / "Spice64_dll" / "dll-vs" / "ngspice.dll"
    if found := ctypes.util.find_library("ngspice"):
        yield Path(found)


def load_library(path: str | os.PathLike[str] | None = None) -> NgspiceLibrary:
    """Load ngspice, or return it if already loaded.

    Raises:
        NgspiceError: if no usable library is found.
    """
    candidates = [Path(path)] if path is not None else list(library_candidates())
    problems: list[str] = []
    for candidate in candidates:
        if candidate in _loaded:
            return _loaded[candidate]
        # A bare name, as on Linux, is left for the system loader to find.
        if candidate.parent != Path(".") and not candidate.is_file():
            problems.append(f"{candidate}: file not found")
            continue
        try:
            library = _load(candidate)
        except OSError as exc:
            problems.append(f"{candidate}: {exc}")
            continue
        _loaded[candidate] = library
        return library
    details = "; ".join(problems) or f"set {LIBRARY_VARIABLE} to its path"
    raise NgspiceError(f"cannot load the ngspice library: {details}")


def _load(path: Path) -> NgspiceLibrary:
    codemodels = tuple(sorted((path.parent.parent / "lib" / "ngspice").glob("*.cm")))
    if codemodels:
        # ngspice copies the environment when loaded, so this must come first.
        os.environ["SPICE_SCRIPTS"] = ngspice_path(SPINIT_DIRECTORY) or str(SPINIT_DIRECTORY)
    if sys.platform == "win32":
        # The bundled DLL also needs sndfile.dll and samplerate.dll, which only
        # come with the command-line version.
        for folder in (path.parent, path.parent.parent.parent / "Spice64" / "bin"):
            if folder.is_dir():
                os.add_dll_directory(str(folder.resolve()))
        # Its worker threads live on when ngspice is unloaded, so it has to stay.
        for runtime in path.parent.glob("libomp*.dll"):
            ctypes.CDLL(str(runtime))

    def load() -> ctypes.CDLL:
        return ctypes.CDLL(str(path))

    return NgspiceLibrary(load(), codemodels, load)


def ngspice_path(path: Path) -> str | None:
    """Return a spelling of ``path`` that ngspice commands accept.

    Commands do not support spaces or non-ASCII characters in paths, so on
    Windows the short 8.3 form is used where needed. Returns None if the path
    cannot be expressed.
    """
    text = str(path)
    if sys.platform == "win32" and not _is_plain(text):
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(text, buffer, len(buffer)):
            text = buffer.value
    return text.replace("\\", "/") if _is_plain(text) else None


def _is_plain(text: str) -> bool:
    return text.isascii() and not any(char.isspace() for char in text)
