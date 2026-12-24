"""Unit tests for core.engine.buffers."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from core.engine.buffers import RingBuffer, SampleBuffer, SampleStore


def fill(buffer: SampleBuffer, count: int, start: int = 0) -> None:
    """Append rows whose column ``c`` holds ``row + c / 8``."""
    offsets = np.arange(buffer.width) / 8
    for row in range(start, start + count):
        buffer.slot()[:] = row + offsets
        buffer.commit()


@pytest.mark.parametrize("ram_limit", [0, 1 << 30])
def test_store_reads_back_everything(ram_limit: int, tmp_path: Path) -> None:
    store = SampleStore(400, ram_limit, tmp_path)  # wide rows give small chunks
    fill(store, 5500)
    assert len(store) == 5500
    assert store.on_disk is (ram_limit == 0)
    for start, stop in ((0, None), (0, 0), (10, 20), (1000, 4097), (2047, 2049), (5000, 5500), (5499, 9999), (-5, None)):
        expected = np.arange(5500)[start:stop] + 3 / 8
        np.testing.assert_array_equal(store.read(3, start, stop), expected)
    with pytest.raises(IndexError):
        store.read(400)
    store.close()
    assert list(tmp_path.iterdir()) == []
    assert len(store) == 0


def test_store_moves_to_disk_at_the_limit(tmp_path: Path) -> None:
    store = SampleStore(1024, 9 * 1024 * 1024, tmp_path)  # one 8 MiB chunk fits
    fill(store, 1025)
    assert not store.on_disk
    fill(store, 1100, 1025)
    assert store.on_disk
    np.testing.assert_array_equal(store.read(0), np.arange(2125.0))
    store.close()


def test_store_ignores_data_after_close(tmp_path: Path) -> None:
    store = SampleStore(2, 0, tmp_path)
    store.close()
    fill(store, 3000)
    assert list(tmp_path.iterdir()) == []


def test_ring_keeps_the_latest_rows() -> None:
    ring = RingBuffer(2, 100)
    fill(ring, 30)
    first, rows = ring.snapshot()
    assert first == 0 and rows.shape == (30, 2)
    fill(ring, 220, 30)
    first, rows = ring.snapshot()
    assert (first, len(rows), len(ring), ring.first) == (150, 100, 250, 150)
    np.testing.assert_array_equal(rows[:, 1], np.arange(150, 250) + 1 / 8)
    first, rows = ring.snapshot(245)
    assert first == 245 and len(rows) == 5
    first, rows = ring.snapshot(999)
    assert first == 250 and len(rows) == 0
    np.testing.assert_array_equal(ring.read(0, 240, 243), [240, 241, 242])


def test_invalid_sizes() -> None:
    for width, capacity in ((0, 1), (1, 0)):
        with pytest.raises(ValueError):
            RingBuffer(width, capacity)
    with pytest.raises(ValueError):
        SampleStore(0)
    with pytest.raises(IndexError):
        RingBuffer(1, 1).read(1)


@pytest.mark.parametrize("kind", ["ring", "store"])
def test_reading_while_writing_is_consistent(kind: str, tmp_path: Path) -> None:
    buffer: RingBuffer | SampleStore = RingBuffer(3, 500) if kind == "ring" else SampleStore(3, 0, tmp_path)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)  # switch threads often, to provoke races
    writer = threading.Thread(target=fill, args=(buffer, 60_000))
    writer.start()
    reads = 0
    while writer.is_alive() or reads == 0:
        if isinstance(buffer, RingBuffer):
            first, rows = buffer.snapshot()
            expected = np.arange(first, first + len(rows))[:, np.newaxis] + np.arange(3) / 8
            np.testing.assert_array_equal(rows, expected)
        else:
            start = max(0, len(buffer) - 3000)
            column = buffer.read(2, start)
            np.testing.assert_array_equal(column, np.arange(start, start + len(column)) + 2 / 8)
        reads += 1
    writer.join()
    sys.setswitchinterval(interval)
    assert len(buffer) == 60_000 and reads > 5
    buffer.close()
