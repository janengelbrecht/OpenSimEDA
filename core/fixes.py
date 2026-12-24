"""Carries out the corrections that a :class:`~core.models.Diagnostic` proposes."""

from __future__ import annotations

from core.editing import connect
from core.models import GRID, Component, Fix, FixKind, ModelError, Point, Rect, Schematic, TextKind
from core.symbols import BUILTIN_SYMBOLS

_REACH = 14
"""How many steps of two grid units from the pin to look for a free place."""


def apply_fix(sheet: Schematic, fix: Fix) -> None:
    """Change the sheet as the fix says.

    Raises:
        ModelError: if the part it was meant for is gone.
    """
    if fix.kind is FixKind.DIRECTIVE:
        bounds = sheet.bounds()
        at = Point(bounds.left, bounds.bottom + 4 * GRID).snapped() if bounds is not None else Point(0, 0)
        sheet.add_text(fix.text, at, TextKind.DIRECTIVE)
        return
    component = sheet.components.get(fix.component_id)
    if component is None:
        raise ModelError("the part to correct is no longer on the sheet")
    if fix.kind is FixKind.VALUE:
        component.value = fix.text
    elif fix.kind is FixKind.PARAMETER:
        name, _, value = fix.text.partition("=")
        component.params[name] = value
    elif fix.kind is FixKind.GROUND:
        sheet.place(BUILTIN_SYMBOLS["ground"], component.pin_position(fix.pin))
    elif fix.kind is FixKind.OPEN:
        sheet.add_label(fix.text, component.pin_position(fix.pin))
    else:
        _add_shunt(sheet, component.pin_position(fix.pin), fix.text)


def _add_shunt(sheet: Schematic, pin: Point, value: str) -> None:
    """Place a resistor to ground near a pin and wire it."""
    resistor = BUILTIN_SYMBOLS["resistor"]
    trial = Component(resistor, "R", Point(0, 0))
    occupied = [item.bounds() for item in sheet.components.values()]
    occupied += [Rect.around((wire.start, wire.end)) for wire in sheet.wires.values()]
    places = (
        Point(pin.x + dx * 2 * GRID, pin.y + 4 * GRID + dy * 2 * GRID)
        for ring in range(2, _REACH)
        for dy in range(-ring, ring + 1)
        for dx in (range(-ring, ring + 1) if abs(dy) == ring else (ring, -ring))
    )
    place = next((at for at in places if _is_free(trial, at, occupied)), Point(pin.x + 2 * _REACH * GRID, pin.y))
    component = sheet.place(resistor, place, value=value)
    sheet.place(BUILTIN_SYMBOLS["ground"], component.pin_position(2))
    connect(sheet, pin, component.pin_position(1))
    sheet.normalize_wires()


def _is_free(trial: Component, at: Point, occupied: list[Rect]) -> bool:
    trial.position = at
    # Room for the texts on the right, and the ground symbol below.
    bounds = trial.bounds().expanded(GRID)
    area = Rect(bounds.left, bounds.top, bounds.right + 4 * GRID, bounds.bottom + 2 * GRID)
    return not any(area.intersects(other) for other in occupied)
