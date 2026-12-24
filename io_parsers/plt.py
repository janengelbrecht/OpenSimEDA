"""Plot settings of LTspice (``.plt``): which curves to show, and what part of the axis.

A file has a page for each kind of analysis, with one or more panes. LTspice
finds it by its name, which is that of the schematic.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from core.spice_text import decode_text
from io_parsers.common import ParseError

SUFFIX = ".plt"

_TITLES = {
    ".tran": "Transient Analysis",
    ".ac": "AC Analysis",
    ".dc": "DC transfer characteristic",
    ".noise": "Noise Spectral Density - (V/Hz\u00bd or A/Hz\u00bd)",
    ".op": "Operating Point",
    ".tf": "Transfer Function",
    "fft": "FFT of time domain data",
}
_FIRST_ID = 524290
_NONE = 1e308
_PREFIXES = {-15: "f", -12: "p", -9: "n", -6: "\u00b5", -3: "m", 0: " ", 3: "K", 6: "M", 9: "G"}
_PAGE_RE = re.compile(r"^\s*\[([^\]\n]+)\]\s*$", re.MULTILINE)
_PANE_RE = re.compile(r"^\s*traces:", re.MULTILINE)
_TRACE_RE = re.compile(r"\{\s*\d+\s*,\s*\d+\s*,\s*\"([^\"]*)\"\s*\}")
_AXIS_RE = re.compile(r"^\s*(X|Y\[0\]):\s*\('(.?)'\s*,\s*\d+\s*,([^)]*)\)", re.MULTILINE)
_LOG_RE = re.compile(r"^\s*Log:\s*(\d)\s+(\d)", re.MULTILINE)


@dataclass(frozen=True)
class PlotPane:
    """One graph.

    Attributes:
        traces: Expressions, such as ``V(out)*I(R1)``.
        x: The part of the horizontal axis that is shown; None for all of it.
        y: The same for the vertical axis. For an AC analysis it is a magnitude, not decibels.
        has_log_x: Whether the horizontal axis is logarithmic.
        has_log_y: Whether the vertical axis is.
    """

    traces: tuple[str, ...]
    x: tuple[float, float] | None = None
    y: tuple[float, float] | None = None
    has_log_x: bool = False
    has_log_y: bool = False


@dataclass(frozen=True)
class PlotPage:
    """The graphs of one kind of analysis, such as ``.tran``; ``fft`` is a spectrum."""

    kind: str
    panes: tuple[PlotPane, ...]

    @property
    def traces(self) -> tuple[str, ...]:
        """The expressions of all panes, without repetitions."""
        return tuple(dict.fromkeys(trace for pane in self.panes for trace in pane.traces))


def parse_plt(text: str) -> list[PlotPage]:
    """Parse the contents of a file. Pages of unknown kinds are left out.

    Raises:
        ParseError: if there are no pages at all.
    """
    marks = list(_PAGE_RE.finditer(text))
    if not marks:
        raise ParseError("this is not a file with plot settings from LTspice")
    kinds = {title.casefold(): kind for kind, title in _TITLES.items()}
    pages = []
    for mark, following in zip(marks, [*marks[1:], None]):
        title = mark[1].strip().casefold()
        kind = kinds.get(title) or (".noise" if title.startswith("noise") else "")
        body = text[mark.end() : following.start() if following else len(text)]
        starts = [match.start() for match in _PANE_RE.finditer(body)]
        panes = tuple(_pane(body[start:end]) for start, end in zip(starts, [*starts[1:], len(body)]))
        if kind and panes:
            pages.append(PlotPage(kind, panes))
    return pages


def _pane(text: str) -> PlotPane:
    first = text.partition("\n")[0]
    ranges = {match[1]: _range(match[3]) for match in _AXIS_RE.finditer(text)}
    logs = _LOG_RE.search(text)
    has_log_x, has_log_y = (int(logs[1]) == 1, int(logs[2]) in (1, 2)) if logs else (False, False)
    traces = tuple(_adapted(trace.strip()) for trace in _TRACE_RE.findall(first) if trace.strip())
    return PlotPane(traces, ranges.get("X"), ranges.get("Y[0]"), has_log_x, has_log_y)


def _adapted(trace: str) -> str:
    """Return an expression without what only LTspice writes: ``Ix(U1:A)``, ``1A`` and ``V(onoise)``."""
    trace = re.sub(r"\bIx\(", "I(", trace)
    trace = re.sub(r"\bV\(([oi]noise)\)", r"\1_spectrum", trace, flags=re.IGNORECASE)
    return re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)(?:A|V|W|s|Hz)(?![\w(])", r"\1", trace)


def _range(text: str) -> tuple[float, float] | None:
    try:
        low, _, high = (float(word) for word in text.split(",")[:3])
    except ValueError:
        return None
    return (low, high) if math.isfinite(low) and math.isfinite(high) and max(abs(low), abs(high)) < _NONE and low < high else None


def read_plt(path: Path) -> list[PlotPage]:
    """Read a file.

    Raises:
        ParseError: if it is of another kind.
        OSError: if it cannot be read.
    """
    return parse_plt(decode_text(path.read_bytes()))


def format_plt(pages: Sequence[PlotPage]) -> str:
    """Return the contents of a file with these pages."""
    return "".join(_format_page(page) for page in pages if page.panes)


def _format_page(page: PlotPage) -> str:
    lines = [f"[{_TITLES[page.kind]}]", "{", f"   Npanes: {len(page.panes)}"]
    if len(page.panes) > 1:
        lines.append("   Active Pane: 0")
    number = _FIRST_ID
    is_small_signal = page.kind == ".ac"
    for index, pane in enumerate(page.panes, start=1):
        traces = []
        for trace in pane.traces:
            traces.append(f"{{{number},0,\"{trace}\"}}")
            number += 1
        lines += ["   {", f"      traces: {len(traces)} {' '.join(traces)}", f"      X: {_axis(pane.x, pane.has_log_x)}",
                  f"      Y[0]: {_axis(pane.y, pane.has_log_y)}"]  # fmt: skip
        lines.append("      Y[1]: (' ',0,-200,40,200)" if is_small_signal else "      Y[1]: ('_',0,1e+308,0,-1e+308)")
        logs = f"{int(pane.has_log_x)} {2 if pane.has_log_y and is_small_signal else int(pane.has_log_y)} 0"
        lines += [f"      Log: {logs}", "      GridStyle: 1"]
        if is_small_signal:
            lines += ["      PltMag: 1", "      PltPhi: 1 0"]
        lines.append("   }," if index < len(page.panes) else "   }")
    return "\n".join([*lines, "}", ""])


def _axis(limits: tuple[float, float] | None, is_log: bool) -> str:
    low, high = limits or (0.0, 1.0)
    largest = max(abs(low), abs(high)) or 1.0
    exponent = min(max(3 * math.floor(math.log10(largest) / 3), -15), 9)
    step = 0.0 if is_log else (high - low) / 10
    return f"('{_PREFIXES[exponent]}',{1 if exponent else 0},{low:.12g},{step:.12g},{high:.12g})"


def write_plt(path: Path, pages: Sequence[PlotPage]) -> None:
    """Write a file, in the encoding that every version of LTspice reads.

    Raises:
        OSError: if it cannot be written.
    """
    path.write_bytes(format_plt(pages).replace("\n", "\r\n").encode("cp1252", "replace"))
