"""What is written next to a part on the sheet, and where."""

from __future__ import annotations

from collections.abc import Sequence

from core.models import Component, Rect, SymbolKind

SHOWN = "_shown"
"""The attribute with the names of what is written, if not the usual."""
_USUAL = ("reference", "value")
_LONGEST = 32
_GAP = 6


def choices(component: Component) -> list[str]:
    """Return the names of what can be written next to a part."""
    return [*_USUAL, *(name for name in component.params if name not in _USUAL)]


def shown(component: Component) -> list[str]:
    """Return the names of what is written next to a part."""
    if component.symbol.kind in (SymbolKind.GROUND, SymbolKind.GRAPHIC):
        return []
    names = component.attributes.get(SHOWN)
    return list(_USUAL) if names is None else [name for name in names.split(",") if name in choices(component)]


def show(component: Component, name: str, is_shown: bool) -> None:
    """Choose whether something is written next to a part."""
    names = {*shown(component), name} if is_shown else {*shown(component)} - {name}
    if names == set(_USUAL):
        component.attributes.pop(SHOWN, None)
    else:
        component.attributes[SHOWN] = ",".join(item for item in choices(component) if item in names)


def texts(component: Component) -> list[tuple[str, str]]:
    """Return the names and texts of what is written next to a part."""
    found = []
    for name in shown(component):
        if name == "reference":
            text = component.reference
        elif name == "value":
            text = component.sheet if component.symbol.kind is SymbolKind.BLOCK else component.value
        else:
            text = f"{name}={component.params[name]}" if component.params[name] else name
        line = (text.splitlines() or [""])[0]
        if line:
            found.append((name, line if len(line) <= _LONGEST else line[: _LONGEST - 1] + "\u2026"))
    return found


def places(component: Component, sizes: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return the upper left corner for each text, relative to the part.

    The texts are upright whichever way the part is turned. They stand to the
    right of tall parts, and above and below wide ones, beside the pins there.

    Args:
        sizes: Width and height of each text.
    """
    if not sizes:
        return []
    corners = [component.orientation.apply(corner) for corner in component.symbol.bounds().corners()]
    left, right = min(p.x for p in corners), max(p.x for p in corners)
    top, bottom = min(p.y for p in corners), max(p.y for p in corners)
    pins = [component.orientation.apply(pin.position) for pin in component.symbol.pins]
    height = sizes[0][1]
    if bottom - top >= right - left:
        y = (top + bottom) / 2 - height
        beside = [pin.y for pin in pins if pin.x == right and y - 2 < pin.y < y + len(sizes) * height + 2]
        if not beside:
            return [(right + _GAP, y + index * height) for index in range(len(sizes))]
        if len(beside) == 1:
            y = beside[0] - 2 - len(sizes) * height
            return [(right + _GAP, y + index * height) for index in range(len(sizes))]
    found = []
    middle = (left + right) / 2
    for index, (width, _) in enumerate(sizes):
        edge = top if index == 0 else bottom
        x = middle - width / 2
        crossing = [pin.x for pin in pins if pin.y == edge and x - 2 < pin.x < x + width + 2]
        if crossing:
            x = max(crossing) + _GAP
        found.append((x, top - height - 2 if index == 0 else bottom + 2 + (index - 1) * height))
    return found


def boxes(component: Component) -> list[Rect]:
    """Return roughly where on the sheet the texts of a part are."""
    sizes = [(7 * len(text), 15) for _, text in texts(component)]
    at = component.position
    return [
        Rect(at.x + int(x), at.y + int(y), at.x + int(x) + width, at.y + int(y) + height)
        for (x, y), (width, height) in zip(places(component, sizes), sizes)
    ]