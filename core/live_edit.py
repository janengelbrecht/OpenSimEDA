"""Translates edits of component values into live changes of a simulation."""

from __future__ import annotations

import re

from core.engine.session import Alteration
from core.models import Netlist, parse_spice_value

_WAVEFORM_RE = re.compile(r"(?:dc\s+(\S+)\s+)?(?:ac\s+(\S+)\s+)?(sin|sine|pulse|exp|sffm|am)\s*\(([^()]*)\)", re.IGNORECASE)


def live_changes(old: Netlist, new: Netlist) -> list[Alteration] | None:
    """Return the alterations that turn one circuit into the other.

    Returns None if the change is too large to make while running, for example
    if a component was added or a net was split. The list is empty if the
    circuits are equal.
    """
    if len(old.body) != len(new.body):
        return None
    changes: list[Alteration] = []
    for before, after in zip(old.body, new.body):
        if before == after:
            continue
        change = _element_change(before, after)
        if change is None:
            return None
        changes.append(change)
    return changes


def _element_change(before: str, after: str) -> Alteration | None:
    old, new = before.split(maxsplit=3), after.split(maxsplit=3)
    if len(old) != 4 or len(new) != 4 or old[:3] != new[:3]:
        return None
    name, kind, value = new[0], new[0][0].casefold(), new[3]
    if kind in "rcl":
        return _number(name, value)
    if kind not in "vi":
        return None
    if (match := _WAVEFORM_RE.fullmatch(value.strip())) is not None:
        previous = _WAVEFORM_RE.fullmatch(old[3].strip())
        # ngspice can change the numbers of a waveform, but not every number
        # of them, and a new kind may not take effect until a restart.
        # The DC and AC values play no part once a transient has started.
        if previous is None or previous.group(3) != match.group(3):
            return None
        try:
            numbers, origin = (
                tuple(parse_spice_value(item) for item in re.split(r"[\s,]+", found.group(4).strip()))
                for found in (match, previous)
            )
        except ValueError:
            return None
        if len(numbers) != len(origin):
            return None
        shape = match.group(3).lower().replace("sine", "sin")
        return Alteration(name, numbers, shape, origin=origin)
    if _WAVEFORM_RE.search(old[3]):
        return None
    return _number(name, re.sub(r"^dc\s+", "", value, flags=re.IGNORECASE))


def _number(name: str, text: str) -> Alteration | None:
    try:
        return Alteration(name, parse_spice_value(text))
    except ValueError:
        return None
