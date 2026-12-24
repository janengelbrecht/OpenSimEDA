"""Sample storage shared between the simulation thread and its readers.

Both buffers have a single writer, which fills :meth:`slot` and then calls
:meth:`commit`. Readers on other threads always get consistent copies.
"""

from __future__ import annotations

import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from core.engine import resources

FloatArray = NDArray[np.float64]

DEFAULT_RAM_LIMIT = 64 * 1024 * 1024
_CHUNK_BYTES = 8 * 1024 * 1024
_TAIL_ROWS = 1024


class SampleBuffer(Protocol):
    """What the engine and the viewers need from a buffer."""

    @property
    def width(self) -> int:
        """Number of columns."""

    @property
    def first(self) -> int:
        """Index of the oldest row that can still be read."""

    def __len__(self) -> int:
        """Return the number of rows ever committed."""

    def slot(self) -> FloatArray:
        """Return the row to fill next."""

    def commit(self) -> None:
        """Publish the row returned by :meth:`slot`."""

    def read(self, column: int, start: int = 0, stop: int | None = None) -> FloatArray:
        """Return a copy of part of a column, by absolute row index."""

    def close(self) -> None:
        """Release memory and files."""


class SampleStore:
    """Keeps every row, moving to memory-mapped files when it grows large.

    New rows gather in a small tail in RAM. A full tail is moved, transposed,
    into fixed-size chunks, so reading a column is a sequential copy. Chunks
    never move, and the operating system pages file-backed ones out as needed.

    Args:
        width: Number of columns.
        ram_limit: Bytes to keep in RAM before chunks go to disk.
        directory: Where to create temporary files; the system default if None.
    """

    def __init__(self, width: int, ram_limit: int = DEFAULT_RAM_LIMIT, directory: Path | None = None) -> None:
        if width < 1:
            raise ValueError("a buffer needs at least one column")
        self._width = width
        self._ram_limit = ram_limit
        self._directory = directory
        self._files: tempfile.TemporaryDirectory[str] | None = None
        self._chunk_rows = max(1, _CHUNK_BYTES // (8 * width * _TAIL_ROWS)) * _TAIL_ROWS
        self._chunks: list[FloatArray] = []
        self._tail: FloatArray = np.empty((_TAIL_ROWS, width))
        self._tail_rows = 0
        self._stored = 0
        self._closed = False
        self._taken = 0  # of the memory shared with other stores
        self._lock = threading.Lock()

    @property
    def width(self) -> int:
        return self._width

    @property
    def first(self) -> int:
        return 0

    @property
    def on_disk(self) -> bool:
        """Whether some of the data is in memory-mapped files."""
        return self._files is not None

    def __len__(self) -> int:
        with self._lock:
            return self._stored + self._tail_rows

    def slot(self) -> FloatArray:
        if self._tail_rows == _TAIL_ROWS:
            self._flush()
        row: FloatArray = self._tail[self._tail_rows]
        return row

    def commit(self) -> None:
        self._tail_rows += 1

    def read(self, column: int, start: int = 0, stop: int | None = None) -> FloatArray:
        if not 0 <= column < self._width:
            raise IndexError(f"column {column} is out of range")
        with self._lock:
            total = self._stored + self._tail_rows
            start, stop, _ = slice(start, stop).indices(total)
            result = np.empty(max(0, stop - start))
            position = start
            while position < min(stop, self._stored):
                index, offset = divmod(position, self._chunk_rows)
                count = min(self._chunk_rows - offset, min(stop, self._stored) - position)
                target = position - start
                result[target : target + count] = self._chunks[index][column, offset : offset + count]
                position += count
            if position < stop:
                first = position - self._stored
                result[position - start :] = self._tail[first : stop - self._stored, column]
        return result

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._chunks = []
            self._stored = self._tail_rows = 0
            files, self._files = self._files, None
            taken, self._taken = self._taken, 0
        resources.memory.give_back(taken)
        if files is not None:
            files.cleanup()

    def trim(self) -> None:
        """Give back the room for more rows. Nothing may be added afterwards."""
        with self._lock:
            self._tail = self._tail[: self._tail_rows].copy()
            used = self._stored - (len(self._chunks) - 1) * self._chunk_rows
            if self._chunks and not isinstance(self._chunks[-1], np.memmap) and used < self._chunk_rows:
                self._chunks[-1] = self._chunks[-1][:, :used].copy()
                spare = (self._chunk_rows - used) * self._width * 8
                self._taken -= spare
                resources.memory.give_back(spare)

    def _flush(self) -> None:
        with self._lock:
            if self._closed:
                self._tail_rows = 0
                return
            # The chunk size is a multiple of the tail size, so a tail always fits.
            index, offset = divmod(self._stored, self._chunk_rows)
            if index == len(self._chunks):
                self._chunks.append(self._new_chunk(index))
            self._chunks[index][:, offset : offset + _TAIL_ROWS] = self._tail.T
            self._stored += _TAIL_ROWS
            self._tail_rows = 0

    def _new_chunk(self, index: int) -> FloatArray:
        shape = (self._width, self._chunk_rows)
        size = self._width * self._chunk_rows * 8
        if (index + 1) * size <= self._ram_limit and resources.memory.take(size):
            self._taken += size
            return np.empty(shape)
        if self._files is None:
            self._files = resources.new_folder(self._directory)
        resources.require_space(self._files.name, size)
        path = Path(self._files.name) / f"chunk{index:06d}.bin"
        return np.memmap(path, dtype=np.float64, mode="w+", shape=shape)


Change = Callable[[NDArray[Any]], NDArray[Any]]


class FileStore:
    """Reads columns that lie in a file, wherever they are in it.

    Only what is asked for is read, so the size of the file does not matter.

    Args:
        columns: One-dimensional views of memory-mapped files, all of one length.
        changes: What to do with the numbers of some columns, by index.
        on_close: Called when the columns have been let go of.
    """

    def __init__(
        self,
        columns: Sequence[NDArray[Any]],
        changes: Mapping[int, Change] | None = None,
        on_close: Callable[[], None] = lambda: None,
    ) -> None:
        self._columns = list(columns)
        self._width = len(self._columns)
        self._rows = len(self._columns[0]) if self._columns else 0
        self._changes = dict(changes or {})
        self._on_close: Callable[[], None] | None = on_close

    @property
    def width(self) -> int:
        return self._width

    @property
    def first(self) -> int:
        return 0

    def __len__(self) -> int:
        return self._rows

    def slot(self) -> FloatArray:
        raise TypeError("results from a file cannot be extended")

    def commit(self) -> None:
        raise TypeError("results from a file cannot be extended")

    def read(self, column: int, start: int = 0, stop: int | None = None) -> FloatArray:
        if not 0 <= column < self._width:
            raise IndexError(f"column {column} is out of range")
        columns = self._columns
        if not columns:
            return np.empty(0)  # closed
        values = np.array(columns[column][start:stop], dtype=np.float64)
        change = self._changes.get(column)
        return values if change is None else change(values)

    def close(self) -> None:
        self._columns, self._rows = [], 0
        on_close, self._on_close = self._on_close, None
        if on_close is not None:
            on_close()


class RingBuffer:
    """Keeps the latest rows only, for continuous simulation.

    Reading takes no lock: rows overwritten during a copy are detected
    afterwards and dropped, so a slow reader never holds up the simulation.
    """

    def __init__(self, width: int, capacity: int) -> None:
        if width < 1 or capacity < 1:
            raise ValueError("a buffer needs at least one column and one row")
        self._capacity = capacity
        # The spare row is the one being written, so it is never readable.
        self._rows = capacity + 1
        self._data: FloatArray = np.empty((self._rows, width))
        self._written = 0

    @property
    def width(self) -> int:
        return int(self._data.shape[1])

    @property
    def capacity(self) -> int:
        """Number of rows kept."""
        return self._capacity

    @property
    def first(self) -> int:
        return max(0, self._written - self._capacity)

    def __len__(self) -> int:
        return self._written

    def slot(self) -> FloatArray:
        row: FloatArray = self._data[self._written % self._rows]
        return row

    def commit(self) -> None:
        self._written += 1

    def snapshot(self, start: int = 0) -> tuple[int, FloatArray]:
        """Return ``(index of first row, rows)`` for rows from ``start`` on.

        All columns are taken at the same moment, so they line up.
        """
        written = self._written
        begin = min(max(start, written - self._capacity, 0), written)
        low = begin % self._rows
        high = low + written - begin
        if high <= self._rows:
            rows = self._data[low:high].copy()
        else:
            rows = np.concatenate((self._data[low:], self._data[: high - self._rows]))
        lost = self._written - self._capacity - begin
        if lost > 0:
            begin, rows = min(begin + lost, written), rows[lost:]
        return begin, rows

    def read(self, column: int, start: int = 0, stop: int | None = None) -> FloatArray:
        if not 0 <= column < self.width:
            raise IndexError(f"column {column} is out of range")
        written = self._written
        begin = min(max(start, written - self._capacity, 0), written)
        end = written if stop is None else min(max(stop, begin), written)
        low = begin % self._rows
        high = low + end - begin
        if high <= self._rows:
            values = self._data[low:high, column].copy()
        else:
            values = np.concatenate((self._data[low:, column], self._data[: high - self._rows, column]))
        return values[max(0, self._written - self._capacity - begin) :]

    def close(self) -> None:
        self._written = 0
