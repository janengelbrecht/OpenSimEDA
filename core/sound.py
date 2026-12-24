"""Sound files in the format WAV: reading, writing, and preparing them for ngspice.

A sample of full scale is 1. Files with whole numbers of 1 to 32 bits and with
floating-point numbers can be read; whole numbers are written.
"""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

Array = NDArray[Any]

_PCM, _FLOAT, _EXTENSIBLE = 1, 3, 0xFFFE
_MOST_BYTES = 1 << 30
MOST_USED = 2_000_000
"""Samples of a sound that a source plays; ngspice reads them as text, which takes long."""

_PROGRAM = b"OpenSimEDA\0\0"
_MARK = b"LIST" + struct.pack("<I", 12 + len(_PROGRAM)) + b"INFOISFT" + struct.pack("<I", len(_PROGRAM)) + _PROGRAM
"""Ends the files of this program, by which it knows what it may write over."""


class SoundError(ValueError):
    """A sound file that cannot be used."""


@dataclass(frozen=True)
class Sound:
    """The contents of a sound file; ``samples`` has a column for each channel, from -1 to 1."""

    rate: float
    samples: Array

    @property
    def channels(self) -> int:
        """How many there are."""
        return int(self.samples.shape[1])


def read_wav(path: Path) -> Sound:
    """Read a sound file.

    Raises:
        SoundError: if it is not one, or of a kind that is not known.
        OSError: if it cannot be read.
    """
    if path.stat().st_size > _MOST_BYTES:
        raise SoundError(f"{path.name} is too large")
    data = path.read_bytes()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise SoundError(f"{path.name} is not a sound file of the type WAV")
    layout: tuple[int, ...] | None = None
    place = 12
    while place + 8 <= len(data):
        name, size = data[place : place + 4], int.from_bytes(data[place + 4 : place + 8], "little")
        body = data[place + 8 : place + 8 + size]
        if name == b"fmt " and len(body) >= 16:
            layout = struct.unpack("<HHIIHH", body[:16])
            if layout[0] == _EXTENSIBLE and len(body) >= 26:
                layout = (int.from_bytes(body[24:26], "little"), *layout[1:])
        elif name == b"data":
            if layout is None:
                break
            kind, channels, rate, _, _, bits = layout
            if not (channels and rate):
                break
            return Sound(rate, _decoded(path.name, body, kind, bits).reshape(-1, channels) if body else np.empty((0, channels)))
        place += 8 + size + size % 2
    raise SoundError(f"{path.name} is damaged: it has no sound in it")


def _decoded(name: str, body: bytes, kind: int, bits: int) -> Array:
    width = (bits + 7) // 8
    if kind == _FLOAT and bits in (32, 64):
        values: Array = np.frombuffer(body[: len(body) // width * width], f"<f{width}").astype(float)
        return np.nan_to_num(values)
    if kind != _PCM or not 1 <= width <= 4:
        raise SoundError(f"{name} is compressed; only WAV files with plain samples can be used")
    raw = np.frombuffer(body[: len(body) // width * width], np.uint8).reshape(-1, width)
    if width == 1:  # these have no sign
        return np.asarray((raw[:, 0].astype(float) - 128) / 128)
    padded = np.zeros((len(raw), 4), np.uint8)
    padded[:, 4 - width :] = raw
    return np.asarray(padded.view("<i4")[:, 0].astype(float) / 2**31)


def write_wav(path: Path, rate: int, bits: int, columns: Sequence[Array]) -> None:
    """Write channels of the same length. What is beyond full scale is cut off."""
    width = (bits + 7) // 8
    samples = np.clip(np.column_stack(columns), -1, 1)
    steps = np.round(samples * (2 ** (bits - 1) - 1 if bits > 1 else 1)).astype(np.int64) << (8 * width - bits)
    if width == 1:
        body = np.clip(steps + 128, 0, 255).astype(np.uint8).tobytes()
    else:
        body = steps.astype("<i8").view(np.uint8).reshape(-1, 8)[:, :width].tobytes()
    frame = width * len(columns)
    header = struct.pack("<HHIIHH", _PCM, len(columns), rate, rate * frame, frame, 8 * width)
    pad = b"\0" * (len(body) % 2)
    chunks = b"WAVEfmt " + struct.pack("<I", 16) + header + b"data" + struct.pack("<I", len(body)) + body + pad + _MARK
    path.write_bytes(b"RIFF" + struct.pack("<I", len(chunks)) + chunks)


def is_ours(path: Path) -> bool:
    """Tell whether a file was written by :func:`write_wav`."""
    with path.open("rb") as file:
        file.seek(0, 2)
        file.seek(max(0, file.tell() - len(_MARK)))
        return file.read() == _MARK


@dataclass(frozen=True)
class Samples:
    """One channel of a sound, as a table that ngspice can read.

    Attributes:
        path: The table.
        rate: Samples per second.
        seconds: How long it is.
        is_cut: Whether the sound itself is longer.
    """

    path: Path
    rate: float
    seconds: float
    is_cut: bool


_known: dict[tuple[str, int, int, int], Samples] = {}


def sound_samples(path: Path, channel: int = 0) -> Samples:
    """Return a channel of a sound file as a table, made the first time only.

    Raises:
        SoundError: if there is no such channel, or the file is of an unknown kind.
        OSError: if it cannot be read.
    """
    path = path.resolve()
    status = path.stat()
    key = str(path), status.st_mtime_ns, status.st_size, channel
    if (found := _known.get(key)) is not None and found.path.is_file():
        return found
    sound = read_wav(path)
    if not 0 <= channel < sound.channels:
        raise SoundError(f"{path.name} has {sound.channels} channel{'s' * (sound.channels > 1)}, numbered from 0")
    values = sound.samples[:MOST_USED, channel]
    if len(values) < 2:
        raise SoundError(f"{path.name} is empty")
    folder = Path(tempfile.gettempdir()) / "OpenSimEDA-sound"
    folder.mkdir(exist_ok=True)
    table = folder / f"{hashlib.sha256(repr(key).encode()).hexdigest()[:24]}.txt"
    if not table.is_file():
        part = folder / f"{table.stem}-{os.getpid()}.part"
        times = np.arange(len(values)) / sound.rate
        np.savetxt(part, np.column_stack((times, values)), fmt="%.10g")
        part.replace(table)
    _known[key] = Samples(table, sound.rate, len(values) / sound.rate, len(sound.samples) > len(values))
    return _known[key]
