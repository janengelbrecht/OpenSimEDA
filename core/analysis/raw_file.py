"""Reads and writes result files: ``.raw`` of ngspice and LTspice, ``.qraw`` of QSPICE.

A file is mapped into memory, and not read. So a file of many gigabytes is open
at once, and takes no more memory than the part that is being looked at. The
file must not be changed while it is open.

The programs agree on a header in text, with the numbers after it, and differ
in the rest. ngspice writes everything in double precision. LTspice writes
signals in single precision unless told otherwise, encodes the header in
UTF-16, and marks some times by a minus sign. QSPICE has a real frequency next
to complex signals, and notes the step values as signals.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset, SignalNames, TableDataset
from core.engine.buffers import FileStore
from core.engine.session import PlotData
from core.models import ModelError, parse_spice_value

Column = NDArray[Any]

RESULT_SUFFIXES = (".raw", ".qraw")
_HEADER_LIMIT = 16 << 20
_ROWS = 1 << 16
_STEP_LINE_RE = re.compile(r"^\.step\s+(.+)$", re.IGNORECASE | re.MULTILINE)
_SETTING_RE = re.compile(r"([^\s=]+)\s*=\s*([^\s,]+)")
_BRACKET_RE = re.compile(r"\[([^\[\]]*)\]")
_SIGNAL_RE = re.compile(r"(v|i[a-z]?)\((.*)\)", re.IGNORECASE)
_KINDS = (
    ("transient", ".tran"), ("ac analysis", ".ac"), ("dc transfer", ".dc"), ("operating point", ".op"),
    ("noise", ".noise"), ("transfer function", ".tf"), ("frequency", ".ac"), ("small signal", ".ac"), ("dc", ".dc"),
)  # fmt: skip
_TITLES = {".tran": "Transient Analysis", ".ac": "AC Analysis", ".dc": "DC transfer characteristic", ".op": "Operating Point",
           ".noise": "Noise Spectral Density"}  # fmt: skip


class RawFileError(ModelError):
    """The file cannot be read as simulation results."""


@dataclass
class _Header:
    """The text before the numbers of one plot."""

    fields: dict[str, str] = field(default_factory=dict)
    variables: list[tuple[str, str]] = field(default_factory=list)  # name and type
    is_binary: bool = True
    is_utf16: bool = False

    @property
    def flags(self) -> frozenset[str]:
        return frozenset(self.fields.get("flags", "").casefold().split())

    @property
    def kind(self) -> str:
        """The analysis, such as ``.tran``."""
        title = self.fields.get("plotname", "").casefold()
        return next((kind for words, kind in _KINDS if words in title), "")

    @property
    def points(self) -> int:
        try:
            return int(self.fields.get("no. points", "0").split()[0])
        except (ValueError, IndexError):
            raise RawFileError("the number of points is not a number") from None


def read_raw(path: Path) -> list[Dataset]:
    """Open a result file.

    Returns:
        A result for each analysis and step. They must be closed.

    Raises:
        RawFileError: if it is not a result file, or damaged.
        OSError: if it cannot be read.
    """
    size = path.stat().st_size
    found: list[Dataset] = []
    with path.open("rb") as file:
        while file.tell() < size and (header := _read_header(file)) is not None:
            columns = _map_columns(path, file, header, size) if header.is_binary else _read_values(file, header)
            found += _make_datasets(path, header, columns)
            if len(columns[0][0]) < header.points:
                break  # it was cut short
    if not found:
        raise RawFileError(f"{path.name} holds no results")
    return found


def _read_header(file: BinaryIO) -> _Header | None:
    """Read up to the numbers; returns None at the end of the file."""
    start = file.tell()
    beginning = file.read(4)
    while beginning[:1] in (b"\n", b"\r"):  # some programs put an empty line between plots
        start += 1
        beginning = beginning[1:] + file.read(1)
    if not beginning:
        return None
    file.seek(start)
    header = _Header(is_utf16=beginning[1:2] == b"\0")
    in_variables = False
    while file.tell() - start < _HEADER_LIMIT:
        line = _read_line(file, header.is_utf16)
        if line is None:
            break
        key, colon, value = line.partition(":")
        name = key.strip().casefold()
        if colon and name in ("binary", "values"):
            header.is_binary = name == "binary"
            if not header.variables:
                raise RawFileError("the file does not say which signals it holds")
            return header
        if colon and name == "variables":
            in_variables = True
            line = value  # old files have the first one on the same line
        if in_variables and (match := re.match(r"\s*\d+\s+(\S+)\s+(\S+)", line)):
            header.variables.append((match[1], match[2].casefold()))
        elif not in_variables and colon:
            header.fields.setdefault(name, value.strip())
    raise RawFileError("this is not a file with simulation results")


def _read_line(file: BinaryIO, is_utf16: bool) -> str | None:
    raw = file.readline(1 << 20)
    if not raw:
        return None
    if is_utf16:
        raw += file.read(1)  # the second half of the line feed
        return raw.decode("utf-16-le", errors="replace").rstrip("\r\n")
    return raw.decode("latin-1").rstrip("\r\n")


# --------------------------------------------------------------------------- #
# Numbers
# --------------------------------------------------------------------------- #


def _map_columns(path: Path, file: BinaryIO, header: _Header, size: int) -> list[tuple[Column, Column | None]]:
    """Map the real and imaginary part of each signal, and move on to what follows."""
    offset, count = file.tell(), len(header.variables)
    is_complex = "complex" in header.flags
    if is_complex:
        # Only QSPICE has an abscissa in its header, and a real one in the data.
        formats = ["<f8" if index == 0 and "abscissa" in header.fields else "<c16" for index in range(count)]
    elif header.is_utf16 and "double" not in header.flags:
        formats = ["<f8", *["<f4"] * (count - 1)]
    else:
        formats = ["<f8"] * count
    widths = [int(text[2:]) for text in formats]
    # A simulation that was cut short has fewer rows than it promised.
    rows = min(header.points, (size - offset) // sum(widths))
    file.seek(offset + rows * sum(widths))
    if rows == 0:
        return [(np.empty(0), np.empty(0) if is_complex else None) for _ in formats]

    columns: list[tuple[Column, Column | None]] = []
    by_column = "fastaccess" in header.flags
    # Bytes, as numbers in such a file need not be aligned.
    memory = np.memmap(path, dtype=np.uint8, mode="r", offset=offset, shape=(rows * sum(widths),))
    base = 0
    for text, width in zip(formats, widths):
        parts = 2 if text == "<c16" else 1
        kind = np.dtype("<f8" if parts == 2 else text)
        start, stride = (base * rows, width) if by_column else (base, sum(widths))
        views = [
            np.ndarray((rows,), dtype=kind, buffer=memory, offset=start + part * 8, strides=(stride,))
            for part in range(parts)
        ]
        imaginary = views[1] if parts == 2 else np.broadcast_to(np.float64(0), (rows,)) if is_complex else None
        columns.append((views[0], imaginary))
        base += width
    return columns


def _read_values(file: BinaryIO, header: _Header) -> list[tuple[Column, Column | None]]:
    """Read numbers that are written as text."""
    count, rows = len(header.variables), header.points
    is_complex = "complex" in header.flags
    table = np.zeros((count, rows), dtype=complex)
    try:
        for row in range(rows):
            words: list[str] = []
            while len(words) < count + 1:
                line = _read_line(file, header.is_utf16)
                if line is None:
                    raise RawFileError("the file ends in the middle of the numbers")
                words += line.replace(", ", ",").split()
            for index, word in enumerate(words[1:]):
                real, _, imaginary = word.partition(",")
                table[index, row] = complex(float(real), float(imaginary or 0))
    except (ValueError, IndexError) as exc:
        raise RawFileError(f"the numbers cannot be read: {exc}") from exc
    return [(column.real.copy(), column.imag.copy() if is_complex else None) for column in table]


# --------------------------------------------------------------------------- #
# Signals and steps
# --------------------------------------------------------------------------- #


def _make_datasets(path: Path, header: _Header, columns: list[tuple[Column, Column | None]]) -> list[Dataset]:
    kind, title = header.kind, header.fields.get("plotname", "")
    notes = _BRACKET_RE.findall(title)
    directive = next((note for note in notes if note.startswith(".")), "") or kind or title or "results"
    noted = _settings(next((note for note in notes if "=" in note and not note.startswith(".")), ""))
    rows = len(columns[0][0])

    parameters = [index for index, (_, unit) in enumerate(header.variables) if unit == "parameter" and index > 0]
    signals = [index for index in range(len(columns)) if index not in parameters]
    vectors, names = _name_signals([header.variables[index] for index in signals], kind)
    changes: dict[int, Callable[[NDArray[np.float64]], NDArray[np.float64]]] = {}
    is_complex = "complex" in header.flags
    if vectors[0] == "time" and header.is_utf16:
        begin = _number(header.fields.get("offset", "0"))
        changes[0] = lambda values: np.abs(values) + begin

    if parameters:
        bounds = _where_changed([columns[index][0] for index in parameters])
        steps = [{header.variables[index][0]: float(columns[index][0][start]) for index in parameters} for start, _ in bounds]
    elif "stepped" in header.flags and kind != ".op" and rows:
        bounds = _where_restarted(columns[0][0], changes.get(0))
        listed = _steps_in_log(path)
        steps = listed if len(listed) == len(bounds) else [{"run": float(number)} for number in range(1, len(bounds) + 1)]
    else:
        bounds, steps = [(0, rows)], [noted]

    found = []
    for (start, stop), step in zip(bounds, steps):
        parts = [part[start:stop] for index in signals for part in columns[index] if part is not None]
        store = FileStore(parts, changes)
        data = Dataset(PlotData(title, header.fields.get("title", ""), vectors, is_complex, store), directive, step, names)
        data.source = path.name
        found.append(data)
    return found


def _name_signals(variables: Sequence[tuple[str, str]], kind: str) -> tuple[list[str], SignalNames]:
    """Return names as the engine would have them, and what the user calls them."""
    vectors: list[str] = []
    nets: dict[str, str] = {}
    currents: dict[str, tuple[tuple[str, int], ...]] = {}
    labels: dict[str, str] = {}
    plain: set[str] = set()
    for index, (name, unit) in enumerate(variables):
        if index == 0 and kind != ".op":
            vectors.append(_axis_name(name, unit))
            continue
        vector = name
        if match := _SIGNAL_RE.fullmatch(name):
            function, inner = match[1].casefold(), match[2]
            if function == "v":
                vector = inner
                nets[inner.casefold()] = inner
            elif "," not in inner and function != "ix" or ":" in inner:
                # Ib(Q1) of LTspice is I(Q1:B) here; Ix(U1:A) names its pin already.
                label = inner if len(function) == 1 or ":" in inner else f"{inner}:{function[1].upper()}"
                vector = f"@{label.casefold()}[i]"  # as ngspice would have it
                currents[label.casefold()], labels[label.casefold()] = ((vector, 1),), label
        elif match := re.fullmatch(r"(\S+)#branch|@(\S+)\[i\]", name):
            label = match[1] or match[2]
            currents[label.casefold()], labels[label.casefold()] = ((name, 1),), label.upper()
        elif unit in ("voltage", "device_voltage") and not name.startswith("@"):
            nets[name.casefold()] = name
        elif not name.startswith("@"):
            vector = re.sub(r"\W+", "_", name).strip("_") or f"signal_{index}"  # P(R1) is P_R1, as P is no function here
            plain.add(vector.casefold())
        vectors.append(vector)
    return vectors, SignalNames(nets, currents, labels, frozenset(plain))


def _axis_name(name: str, unit: str) -> str:
    text = name.casefold()
    if text in ("time", "frequency") or unit in ("time", "frequency"):
        return text if text in ("time", "frequency") else unit
    if text.endswith("-sweep"):
        return text
    return {"voltage": "v-sweep", "current": "i-sweep", "device_current": "i-sweep", "temperature": "temp-sweep",
            "resistance": "r-sweep"}.get(unit, "temp-sweep" if text == "temp" else "v-sweep")  # fmt: skip


def _where_changed(columns: Sequence[Column]) -> list[tuple[int, int]]:
    """Return the ranges of rows in which the columns are constant."""
    rows, starts = len(columns[0]), [0]
    for begin in range(0, max(rows - 1, 0), _ROWS):
        end = min(begin + _ROWS + 1, rows)
        differs = np.zeros(end - begin - 1, dtype=bool)
        for column in columns:
            differs |= np.diff(np.array(column[begin:end])) != 0
        starts += (np.flatnonzero(differs) + begin + 1).tolist()
    return list(zip(starts, [*starts[1:], rows]))


def _where_restarted(x: Column, change: Callable[[NDArray[np.float64]], NDArray[np.float64]] | None) -> list[tuple[int, int]]:
    """Return the ranges of rows in which the axis runs in one direction."""

    def values(begin: int, end: int) -> NDArray[np.float64]:
        part = np.array(x[begin:end], dtype=np.float64)
        return part if change is None else change(part)

    rows, starts = len(x), [0]
    beginning = values(0, 2)
    direction = -1 if len(beginning) > 1 and beginning[1] < beginning[0] else 1
    for begin in range(0, max(rows - 1, 0), _ROWS):
        moved = np.diff(values(begin, min(begin + _ROWS + 1, rows)))
        starts += (np.flatnonzero(moved * direction < 0) + begin + 1).tolist()
    return list(zip(starts, [*starts[1:], rows]))


def _steps_in_log(path: Path) -> list[dict[str, float]]:
    """Return the step values that LTspice writes in its log next to the results."""
    try:
        raw = path.with_suffix(".log").read_bytes()
    except OSError:
        return []
    text = raw.decode("utf-16-le" if raw[1:2] == b"\0" or raw[:2] == b"\xff\xfe" else "utf-8", errors="replace")
    return [_settings(line) for line in _STEP_LINE_RE.findall(text)]


def _settings(text: str) -> dict[str, float]:
    return {name: _number(value) for name, value in _SETTING_RE.findall(text)}


def _number(text: str) -> float:
    try:
        return parse_spice_value(text)
    except ValueError:
        return float("nan")


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #


def write_raw(path: Path, results: Sequence[Dataset], title: str = "", signals: Sequence[str] | None = None) -> int:
    """Write results in the format of ngspice, which other programs can read as well.

    Args:
        results: The results. Tables of a series are left out, as they can be computed from the others.
        title: What to call the circuit.
        signals: Names such as ``V(out)``; all signals if omitted.

    Returns:
        How many results were written.

    Raises:
        RawFileError: if there is nothing to write.
        OSError: if the file cannot be written.
    """
    plots = [(data, _to_write(data, signals)) for data in results if not isinstance(data, TableDataset)]
    plots = [(data, names) for data, names in plots if names and len(data) > data.first]
    if not plots:
        raise RawFileError("there are no such results to save")
    unfinished = path.with_name(f"{path.name}.part")
    try:
        with unfinished.open("wb") as file:
            for data, names in plots:
                file.write(_header_of(data, names, title).encode("utf-8"))
                for block in _blocks(data, names):
                    file.write(block.tobytes())
        unfinished.replace(path)
    finally:
        unfinished.unlink(missing_ok=True)
    return len(plots)


def _to_write(data: Dataset, signals: Sequence[str] | None) -> list[str]:
    if signals is None:
        return [name for name in data.names() if not name.startswith("dig(")]
    names = []
    for name in signals:
        try:
            data.read(name, data.first, data.first + 1)
        except KeyError:
            continue
        names.append(name)
    return names


def _header_of(data: Dataset, names: Sequence[str], title: str) -> str:
    step = f" [{', '.join(f'{name}={value:.12g}' for name, value in data.step.items())}]" if data.step else ""
    has_axis = data.x_name != "point"
    units = {"time": "time", "frequency": "frequency", "i-sweep": "current", "temp-sweep": "temperature", "r-sweep": "resistance"}
    variables = [(data.x_name, units.get(data.x_name, "voltage"))] if has_axis else []
    variables += [(name.replace(" ", ""), "current" if name[:1] in "iI" else "voltage" if name[:1] in "vV" else "notype") for name in names]
    lines = [
        f"Title: {' '.join(title.split()) or 'OpenSimEDA'}",
        f"Date: {time.strftime('%a %b %d %H:%M:%S %Y')}",
        f"Plotname: {_TITLES.get(data.kind, 'Results')} [{' '.join(data.analysis.split())}]{step}",
        f"Flags: {'complex' if data.is_complex else 'real'}",
        f"No. Variables: {len(variables)}",
        f"No. Points: {len(data) - data.first}",
        "Variables:",
        *(f"\t{index}\t{name}\t{unit}" for index, (name, unit) in enumerate(variables)),
        "Binary:",
    ]
    return "\n".join(lines) + "\n"


def _blocks(data: Dataset, names: Sequence[str]) -> Iterator[Column]:
    kind: type[Any] = np.complex128 if data.is_complex else np.float64
    for start in range(data.first, len(data), _ROWS):
        stop = min(start + _ROWS, len(data))
        columns = [data.x(start, stop)] if data.x_name != "point" else []
        yield np.column_stack([*columns, *(data.read(name, start, stop) for name in names)]).astype(kind)
