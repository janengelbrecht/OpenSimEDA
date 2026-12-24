"""Blocks whose contents are locked with a password.

A locked block can be placed, connected and simulated by anyone. Its drawing is
encrypted with the password, and cannot be had back without it.

The simulator has to know the circuit without asking for the password, so a
second copy, only the netlist, is encrypted with a key that is part of the
program. The program never shows that copy, but someone who studies the program
can find it. The lock is meant for exercises, not for trade secrets.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import replace
from functools import lru_cache
from typing import Any

from core.models import (
    Component, ModelError, NetlistError, NetlistGenerator, Pin, Project, Schematic, SymbolKind, bus_members, symbol_from_dict,
    symbol_to_dict,
)  # fmt: skip
from core.sealed import BEHAVIOR, LOCK_MARK, NAME_PREFIX, encrypt_for_program
from core.spice_text import renamed_model

_WORK = {"n": 1 << 15, "r": 8, "p": 1, "maxmem": 1 << 26}  # makes each guess at a password take a tenth of a second
_REFUSED = {".include": "names another file", ".inc": "names another file", ".lib": "names another file"}


class LockError(ModelError):
    """A block that cannot be locked or unlocked."""


def is_locked(part: Component) -> bool:
    """Tell whether a part is a locked block."""
    return part.symbol.behavior == BEHAVIOR


def _keys(password: str, salt: bytes) -> tuple[bytes, bytes]:
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=64, **_WORK)
    return key[:32], key[32:]


def _mixed(data: bytes, key: bytes) -> bytes:
    stream = hashlib.shake_256(key).digest(len(data))
    return (int.from_bytes(data) ^ int.from_bytes(stream)).to_bytes(len(data))


def _encrypt(data: bytes, password: str) -> dict[str, str]:
    salt = secrets.token_bytes(16)  # new each time, so that no two texts are mixed with the same stream
    key, mark = _keys(password, salt)
    hidden = _mixed(data, key)
    parts = {"salt": salt, "data": hidden, "tag": hmac.digest(mark, salt + hidden, "sha256")}
    return {name: base64.b64encode(value).decode("ascii") for name, value in parts.items()}


def _decrypt(parts: Mapping[str, str], password: str) -> bytes:
    salt, hidden, tag = (base64.b64decode(parts[name], validate=True) for name in ("salt", "data", "tag"))
    key, mark = _keys(password, salt)
    if not hmac.compare_digest(tag, hmac.digest(mark, salt + hidden, "sha256")):
        raise LockError("the password is wrong")
    return _mixed(hidden, key)


def _below(project: Project, name: str) -> list[str]:
    """Return a sheet and all sheets that it contains."""
    found = [name]
    for each in found:
        for part in project.sheets[each].components.values():
            if part.symbol.kind is SymbolKind.BLOCK and part.sheet in project.sheets and part.sheet not in found:
                found.append(part.sheet)
    return found


def _blocks_of(project: Project, name: str) -> Iterator[tuple[Schematic, Component]]:
    for sheet in project.sheets.values():
        for part in sheet.components.values():
            if part.symbol.kind is SymbolKind.BLOCK and part.sheet == name:
                yield sheet, part


def lock(project: Project, name: str, password: str) -> Project:
    """Return a copy in which a sheet, and what only it uses, has become locked blocks.

    Raises:
        LockError: if that is not possible.
    """
    if not password:
        raise LockError("a password is needed")
    if name == project.root:
        raise LockError("the top-level sheet cannot be locked; put the circuit on a sheet of its own and place it as a block")
    if not any(_blocks_of(project, name)):
        raise LockError(f"no block stands for the sheet {name}")
    inside = _below(project, name)
    for each in inside:
        for card in (line.split()[0].lower() for line in project.sheets[each].directives() if line.split()):
            if card in _REFUSED:
                raise LockError(f"sheet {each}: {card} {_REFUSED[card]}, which would not be there for others; paste the model instead")
        if any(part.symbol.behavior == "code" for part in project.sheets[each].components.values()):
            raise LockError(f"sheet {each} contains program code. That cannot be hidden from those who are to run it.")
    ports = project.sheets[name].ports()
    if any(bus_members(port.name) for port in ports):
        raise LockError("a sheet with a bus as a port cannot be locked")
    try:
        old, text = NetlistGenerator(project).subcircuit(name)
    except NetlistError as exc:
        raise LockError(str(exc)) from exc
    model = NAME_PREFIX + old.removeprefix(NAME_PREFIX)
    result = copy.deepcopy(project)
    blocks = list(_blocks_of(result, name))
    drawing = {
        "sheets": [project.sheets[each].to_dict() for each in inside],
        "symbols": {part.id: symbol_to_dict(part.symbol) for _, part in blocks},
        "name": name,
    }
    card = LOCK_MARK + json.dumps({
        "version": 1,
        "circuit": encrypt_for_program(renamed_model(text, old, model)),
        "drawing": _encrypt(json.dumps(drawing).encode("utf-8"), password),
    })  # fmt: skip
    numbers = {port.name.casefold(): number for number, port in enumerate(ports, start=1)}
    for _, part in blocks:
        if {pin.name.casefold() for pin in part.symbol.pins} != set(numbers):
            raise LockError(f"the pins of {part.reference} are not the ports of its sheet; place the block again")
        pins = tuple(Pin(numbers[pin.name.casefold()], pin.name, pin.position, pin.type) for pin in part.symbol.pins)
        part.symbol = replace(
            part.symbol, name=f"locked {name}", kind=SymbolKind.DEVICE, prefix="X", pins=pins, models={model: card}, default_value=model,
            behavior=BEHAVIOR, spice_template="", description=f"Locked block {name}",
        )  # fmt: skip
        part.value, part.sheet = model, ""
    keep = _below(result, result.root)
    result.sheets = {key: sheet for key, sheet in result.sheets.items() if key in keep or key not in inside}
    return result


def unlock(project: Project, part: Component, password: str) -> Project:
    """Return a copy in which a locked block, and all others like it, is a sheet again.

    Raises:
        LockError: if the password is wrong, or a sheet is in the way.
    """
    card = next(iter(part.symbol.models.values()), "")
    if not is_locked(part) or not card.startswith(LOCK_MARK):
        raise LockError(f"{part.reference} is not a locked block")
    try:
        drawing: dict[str, Any] = json.loads(_decrypt(json.loads(card[len(LOCK_MARK) :])["drawing"], password))
        sheets = [Schematic.from_dict(item) for item in drawing["sheets"]]
        symbols = {key: symbol_from_dict(item) for key, item in drawing["symbols"].items()}
        name = str(drawing["name"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LockError(f"{part.reference} is damaged: {exc}") from exc
    result = copy.deepcopy(project)
    for sheet in sheets:
        if (present := result.sheets.get(sheet.name)) is not None and present.to_dict() != sheet.to_dict():
            raise LockError(f"there is another sheet called {sheet.name}; rename it first")
        result.sheets.setdefault(sheet.name, sheet)
    usual = next(iter(symbols.values()))
    for sheet in result.sheets.values():
        for other in sheet.components.values():
            if is_locked(other) and card in other.symbol.models.values():
                other.symbol = symbols.get(other.id, usual)
                other.value, other.sheet = "", name
    return result
