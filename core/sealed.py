"""What the netlist generator has to know of locked blocks; see :mod:`core.locked`.

It does not use the data model, so that the data model can use it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from functools import lru_cache

BEHAVIOR = "locked"
LOCK_MARK = "*%locked "
"""Begins the text that takes the place of a model."""

NAME_PREFIX = "LOCKED_"
"""Begins the names of the subcircuits, by which the program knows what not to show."""

_KEY = b"OpenSimEDA locked block, version 1"  # not a secret: see the top of core.locked
_ELEMENT = f"x_{NAME_PREFIX}".casefold()
_HIDDEN = re.compile(rf"^(\s*\.subckt\s+{NAME_PREFIX}\S*).*?^(\s*\.ends\s+{NAME_PREFIX}\S*)", re.IGNORECASE | re.MULTILINE | re.DOTALL)


def _mixed(data: bytes, salt: bytes) -> bytes:
    stream = hashlib.shake_256(_KEY + salt).digest(len(data))
    return (int.from_bytes(data) ^ int.from_bytes(stream)).to_bytes(len(data))


def encrypt_for_program(text: str) -> str:
    """Hide a netlist from the eye. This is not a protection against experts."""
    data = zlib.compress(text.encode("utf-8"))
    salt = hashlib.sha256(data).digest()[:16]
    return base64.b64encode(salt + _mixed(data, salt)).decode("ascii")


@lru_cache(maxsize=64)
def circuit_of(card: str) -> str:
    """Return the netlist of a locked block.

    Raises:
        ValueError: if the text is damaged.
    """
    try:
        data = base64.b64decode(json.loads(card[len(LOCK_MARK) :])["circuit"], validate=True)
        machine = zlib.decompressobj()
        text = machine.decompress(_mixed(data[16:], data[:16]), 1 << 24)
        if not machine.eof:
            raise ValueError("it is too large or not complete")
        return text.decode("utf-8")
    except (KeyError, TypeError, ValueError, zlib.error) as exc:
        raise ValueError(f"the locked block is damaged: {exc}") from exc


def element_name(reference: str) -> str:
    """Return the name of a locked block in the netlist, which marks all vectors inside it."""
    return f"X_{NAME_PREFIX}{reference}"


def is_concealed(vector: str) -> bool:
    """Tell whether a vector of ngspice is inside a locked block."""
    name = vector.casefold()
    return _ELEMENT in name and re.search(rf"{_ELEMENT}[^.]*\.", name) is not None


def concealed(netlist: str) -> str:
    """Return a netlist for display, without what is inside locked blocks."""
    return _HIDDEN.sub(lambda match: f"{match[1]}\n* locked\n{match[2]}", netlist)
