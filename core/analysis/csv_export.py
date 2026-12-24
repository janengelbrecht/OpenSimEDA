"""Computed curves and measurements as CSV files.

Every point is written, not only those that fit on the screen. Files are
written in pieces, so that results larger than the memory can be exported too.
"""

from __future__ import annotations

import csv
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import numpy as np
from numpy.typing import NDArray

from core.analysis.dataset import Dataset
from core.analysis.deck import AnalysisError
from core.analysis.expression import Expression
from core.analysis.spectrum import spectrum

Array = NDArray[Any]

_ROWS = 1 << 15  # written at a time
_FLOOR = 1e-15


@dataclass(frozen=True)
class CsvStyle:
    """How numbers and columns are told apart.

    Attributes:
        separator: Between columns.
        decimal: The decimal sign.
        has_mark: Whether the file begins with the mark by which Excel knows UTF-8.
    """

    separator: str = ","
    decimal: str = "."
    has_mark: bool = False


PLAIN = CsvStyle()
DECIMAL_COMMA = CsvStyle(";", ",", True)
"""What spreadsheets expect where a comma is the decimal sign, as in Denmark."""


@dataclass(frozen=True)
class Block:
    """Columns that belong together: one run, with its horizontal axis first.

    Attributes:
        titles: Of the columns.
        rows: How many there are.
        read: Returns rows from, and up to, a number; a column for each title.
    """

    titles: tuple[str, ...]
    rows: int
    read: Callable[[int, int], Array]


def _title(name: str, unit: str, label: str = "") -> str:
    return name + (f" [{unit}]" if unit else "") + (f" {label}" if label else "")


def _polar(values: Array) -> tuple[Array, Array]:
    """Return decibels and degrees, as they are drawn."""
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.abs(values)), np.degrees(np.unwrap(np.angle(values)))


def curves(
    results: Sequence[Dataset], expressions: Sequence[Expression], window: str | None = None, is_cartesian: bool = False
) -> list[Block]:
    """Return the curves of expressions, for each run.

    Args:
        window: Gives spectra of a transient analysis, with this window function.
        is_cartesian: Complex values as real and imaginary part, not decibels and degrees.

    Raises:
        ExpressionError: if a signal does not exist.
        AnalysisError: if there are no spectra of such results.
    """
    make = _curves if window is None else lambda data, items, _cartesian: _spectra(data, items, window)
    return [make(data, expressions, is_cartesian) for data in results if len(data) > data.first]


def _curves(data: Dataset, expressions: Sequence[Expression], is_cartesian: bool) -> Block:
    first, stop = data.first, len(data)
    titles = [_title(data.x_name, data.x_unit)]
    whole: dict[int, tuple[Array, ...]] = {}  # what cannot be computed in pieces
    for index, item in enumerate(expressions):
        if data.is_complex or not item.is_local:
            values = np.asarray(item.evaluate(data, first, stop))
            if np.iscomplexobj(values):
                whole[index] = (values.real, values.imag) if is_cartesian else _polar(values)
                titles += [_title(item.text, unit, data.label) for unit in (("real", "imaginary") if is_cartesian else ("dB", "\u00b0"))]
                continue
            whole[index] = (values,)
        else:
            item.evaluate(data, first, first + 1)  # finds unknown names before anything is written
        titles.append(_title(item.text, item.unit(data), data.label))

    def read(start: int, end: int) -> Array:
        columns: list[Array] = [data.x(first + start, first + end)]
        for index, item in enumerate(expressions):
            if index in whole:
                columns += [values[start:end] for values in whole[index]]
            else:
                columns.append(np.real(item.evaluate(data, first + start, first + end)))
        return np.column_stack(columns)

    return Block(tuple(titles), stop - first, read)


def _spectra(data: Dataset, expressions: Sequence[Expression], window: str) -> Block:
    if data.x_name != "time":
        raise AnalysisError("a spectrum needs a transient analysis")
    rows = data.first, len(data)
    columns: list[Array] = []
    titles = [_title("frequency", "Hz")]
    for item in expressions:
        f, amplitude = spectrum(data.x(*rows), np.real(item.evaluate(data, *rows)), window)
        columns = columns or [f[1:]]
        columns.append(20 * np.log10(np.maximum(amplitude[1:], _FLOOR)))
        titles.append(_title(item.text, f"dB{item.unit(data)}", data.label))
    table = np.column_stack(columns) if columns else np.empty((0, 1))
    return Block(tuple(titles), len(table), lambda start, end: table[start:end])


def _have_same_axis(blocks: Sequence[Block]) -> bool:
    if len({block.rows for block in blocks}) > 1:
        return False
    for start in range(0, blocks[0].rows, _ROWS):
        end = min(start + _ROWS, blocks[0].rows)
        axis = blocks[0].read(start, end)[:, 0]
        if any(not np.array_equal(axis, block.read(start, end)[:, 0]) for block in blocks[1:]):
            return False
    return True


def _without_axis(block: Block) -> Block:
    return Block(block.titles[1:], block.rows, lambda start, end: block.read(start, end)[:, 1:])


def write_curves(path: Path, blocks: Sequence[Block], style: CsvStyle = PLAIN) -> int:
    """Write curves side by side, and return the number of rows.

    Runs with the same horizontal axis share its column. Otherwise each run
    has its own, as the simulator chooses its own time steps in each.

    Raises:
        OSError: if the file cannot be written.
    """
    if len(blocks) > 1 and _have_same_axis(blocks):
        blocks = [blocks[0], *map(_without_axis, blocks[1:])]
    rows = max((block.rows for block in blocks), default=0)
    with _open(path, style) as file:
        csv.writer(file, delimiter=style.separator, lineterminator="\n").writerow([title for block in blocks for title in block.titles])
        for start in range(0, rows, _ROWS):
            count = min(_ROWS, rows - start)
            parts = [_lines(block, start, count, style) for block in blocks]
            file.write("\n".join(map(style.separator.join, zip(*parts))) + "\n")
    return rows


def _lines(block: Block, start: int, count: int, style: CsvStyle) -> list[str]:
    """Return rows as text; empty cells after the end, and where there is no number."""
    width = len(block.titles)
    have = min(max(block.rows - start, 0), count)
    empty = [style.separator * (width - 1)] * (count - have)
    if not have:
        return empty
    table = np.asarray(block.read(start, start + have), dtype=float)
    # One long format is several times faster than one for each number.
    text = "\n".join(["\t".join(["%.12g"] * width)] * have) % tuple(table.ravel().tolist())
    if not np.isfinite(table).all():
        for word in ("-inf", "inf", "nan"):
            text = text.replace(word, "")
    return text.replace(".", style.decimal).replace("\t", style.separator).split("\n") + empty


def write_measurements(path: Path, measured: Sequence[Mapping[str, float]], style: CsvStyle = PLAIN) -> int:
    """Write the figures of ``.meas``, a row for each run, and return the number of rows.

    Raises:
        OSError: if the file cannot be written.
    """
    names = list(dict.fromkeys(name for values in measured for name in values))
    with _open(path, style) as file:
        writer = csv.writer(file, delimiter=style.separator, lineterminator="\n")
        writer.writerow(["run", *names])
        for number, values in enumerate(measured, start=1):
            found = [values.get(name, np.nan) for name in names]
            writer.writerow([number, *(f"{value:.12g}".replace(".", style.decimal) if np.isfinite(value) else "" for value in found)])
    return len(measured)


def _open(path: Path, style: CsvStyle) -> IO[str]:
    return path.open("w", encoding="utf-8-sig" if style.has_mark else "utf-8", newline="")
