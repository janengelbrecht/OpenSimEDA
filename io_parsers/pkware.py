"""Unpacks data compressed with "implode" of the PKWARE Data Compression Library.

A stream is a sequence of single bytes and of copies of what came before. Both,
and the lengths and distances of the copies, have codes of varying length.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache

# Lengths of the codes: how many symbols in a row (high four bits, plus one) have which length (low four bits).
_TEXT = bytes((
    11, 124, 8, 7, 28, 7, 188, 13, 76, 4, 10, 8, 12, 10, 12, 10, 8, 23, 8, 9, 7, 6, 7, 8, 7, 6, 55, 8, 23, 24, 12, 11, 7, 9, 11, 12, 6, 7,
    22, 5, 7, 24, 6, 11, 9, 6, 7, 22, 7, 11, 38, 7, 9, 8, 25, 11, 8, 11, 9, 12, 8, 12, 5, 38, 5, 38, 5, 11, 7, 5, 6, 21, 6, 10, 53, 8, 7,
    24, 10, 27, 44, 253, 253, 253, 252, 252, 252, 13, 12, 45, 12, 45, 12, 61, 12, 45, 44, 173,
))  # fmt: skip
_LENGTH = bytes((2, 35, 36, 53, 38, 23))
_DISTANCE = bytes((2, 20, 53, 230, 247, 151, 248))
_BASE = (3, 2, 4, 5, 6, 7, 8, 9, 10, 12, 16, 24, 40, 72, 136, 264)
_EXTRA = (0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8)
_END = 519
_WIDTH = 13  # of the longest code


class PackError(ValueError):
    """The data is damaged."""


def lengths(packed: bytes) -> list[int]:
    """Return the length of the code for each symbol."""
    return [item & 15 for item in packed for _ in range((item >> 4) + 1)]


def codes(sizes: Sequence[int]) -> list[int]:
    """Return the code for each symbol, with its first bit as the lowest."""
    result = [0] * len(sizes)
    code = 0
    for size in range(1, _WIDTH + 1):
        code <<= 1
        for symbol, own in enumerate(sizes):
            if own == size:
                inverted = ~code & ((1 << size) - 1)
                result[symbol] = int(f"{inverted:0{size}b}"[::-1], 2)
                code += 1
    return result


@lru_cache(maxsize=3)
def _table(packed: bytes) -> list[tuple[int, int]]:
    """Return symbol and size for each possible value of the next bits."""
    sizes = lengths(packed)
    table = [(0, 0)] * (1 << _WIDTH)
    for symbol, (code, size) in enumerate(zip(codes(sizes), sizes)):
        for index in range(code, 1 << _WIDTH, 1 << size):
            table[index] = (symbol, size)
    return table


def explode(data: bytes, limit: int) -> bytes:
    """Unpack a stream.

    Args:
        data: The stream, with its header of two bytes.
        limit: The most that may come out.

    Raises:
        PackError: if it is damaged, or longer than ``limit``.
    """
    if len(data) < 3 or data[0] > 1 or not 4 <= data[1] <= 6:
        raise PackError("this is not a stream of PKWARE")
    has_codes, window = data[0] == 1, data[1]
    text, length, distance = _table(_TEXT), _table(_LENGTH), _table(_DISTANCE)
    out = bytearray()
    mask, position, end = (1 << _WIDTH) - 1, 2, len(data)
    bits = count = 0
    while True:
        if count < 40:  # more than one step can use
            chunk = data[position : position + 8]
            bits |= int.from_bytes(chunk, "little") << count
            position += len(chunk)
            count += 8 * len(chunk)
            if count <= 0:
                raise PackError("the data ends too early")
        if not bits & 1:
            if has_codes:
                symbol, size = text[bits >> 1 & mask]
                out.append(symbol)
                bits >>= size + 1
                count -= size + 1
            else:
                out.append(bits >> 1 & 255)
                bits >>= 9
                count -= 9
        else:
            symbol, size = length[bits >> 1 & mask]
            bits >>= size + 1
            extra = _EXTRA[symbol]
            span = _BASE[symbol] + (bits & ((1 << extra) - 1))
            bits >>= extra
            count -= size + 1 + extra
            if span == _END:
                if count < 0:
                    raise PackError("the data ends too early")
                return bytes(out)
            symbol, size = distance[bits & mask]
            bits >>= size
            low = 2 if span == 2 else window
            back = (symbol << low) + (bits & ((1 << low) - 1)) + 1
            bits >>= low
            count -= size + low
            if back > len(out):
                raise PackError("a copy begins before the data")
            if back >= span:
                start = len(out) - back
                out += out[start : start + span]
            else:
                piece = bytes(out[-back:])
                out += (piece * (span // back + 1))[:span]
        if count < 0 and position >= end:
            raise PackError("the data ends too early")
        if len(out) > limit:
            raise PackError("there is more data than there should be")
