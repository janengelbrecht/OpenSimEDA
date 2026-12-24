"""Reading SPICE text: encodings, tokens and function calls."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence


def decode_text(data: bytes) -> str:
    """Decode a text file of unknown origin, with line ends as ``\\n``.

    LTspice writes Windows-1252 or UTF-16 without a byte order mark, and other
    programs write UTF-8.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", "replace")
    elif data[1:2] == b"\0":
        text = data.decode("utf-16-le", "replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1" if re.search(rb"[\x81\x8d\x8f\x90\x9d]", data) else "cp1252")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_tokens(text: str) -> list[str]:
    """Split at spaces that are not inside brackets or quotes.

    ``a = b`` counts as one token, and is returned as ``a=b``.
    """
    text = re.sub(r"\s*=\s*(?!=)", "=", text) if "=" in text and "==" not in text else text
    tokens: list[str] = []
    current, depth, quote = "", 0, ""
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char in "({":
            depth += 1
        elif char in ")}":
            depth = max(0, depth - 1)
        elif char.isspace() and depth == 0:
            if current:
                tokens.append(current)
            current = ""
            continue
        current += char
    return [*tokens, current] if current else tokens


_PARAMETER_RE = re.compile(r"([A-Za-z_][\w.]*)=(.+)", re.DOTALL)


def split_parameters(tokens: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    """Take ``name=value`` tokens off the end; returns the rest and them."""
    end = len(tokens)
    found: list[tuple[str, str]] = []
    names: set[str] = set()
    while end and (match := _PARAMETER_RE.fullmatch(tokens[end - 1])) and match.group(1).casefold() not in names:
        found.append((match.group(1), match.group(2)))
        names.add(match.group(1).casefold())
        end -= 1
    return list(tokens[:end]), dict(reversed(found))


def closing(text: str, start: int) -> int:
    """Return the index of the bracket that closes the one at ``start``, or -1."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    opening, ending, depth = text[start], pairs[text[start]], 0
    for index in range(start, len(text)):
        if text[index] == opening:
            depth += 1
        elif text[index] == ending:
            depth -= 1
            if depth == 0:
                return index
    return -1


def split_arguments(text: str) -> list[str]:
    """Split the inside of a call at its own commas."""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        if char in "({[":
            depth += 1
        elif char in ")}]":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    return [*parts, text[start:].strip()]


_CALL_RE = re.compile(r"(?<![\w.#@$])([A-Za-z_]\w*)\s*\(")


def map_calls(text: str, change: Callable[[str, list[str]], str | None], opaque: frozenset[str]) -> str:
    """Rewrite function calls from the inside out.

    ``change`` gets the lower-case name and the arguments, and returns the new
    text, or None to leave the call as it is. What is inside a call to one of
    ``opaque``, such as the node in ``V(in)``, is not looked at.
    """
    result, position = "", 0
    while match := _CALL_RE.search(text, position):
        end = closing(text, match.end() - 1)
        if end < 0:
            break
        name, inside = match.group(1), text[match.end() : end]
        result += text[position : match.start()]
        if name.lower() in opaque:
            result += text[match.start() : end + 1]
        else:
            inside = map_calls(inside, change, opaque)
            new = change(name.lower(), split_arguments(inside))
            result += f"{name}({inside})" if new is None else new
        position = end + 1
    return result + text[position:]


def renamed_model(card: str, old: str, new: str) -> str:
    """Give a ``.model`` or ``.subckt`` another name."""
    if old == new:
        return card
    pattern = rf"(?im)^(\s*\.(?:model|subckt|ends)\s+){re.escape(old)}(?![^\s(])"
    return re.sub(pattern, lambda match: match.group(1) + new, card)


def self_contained(card: str, name: str) -> str:
    """Move everything around a subcircuit into it.

    Parts bring the models they need, and two parts may use the same name for
    different ones.
    """
    lines = card.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(rf"\s*\.subckt\s+{re.escape(name)}(\s|$)", line, re.I)), -1)
    if start < 0:
        return card
    depth, end = 0, len(lines)
    for index in range(start, len(lines)):
        word = lines[index].split(None, 1)[0].lower() if lines[index].strip() else ""
        depth += (word == ".subckt") - (word == ".ends")
        if depth == 0:
            end = index
            break
    around = [line for line in (*lines[:start], *lines[end + 1 :]) if line.strip() and not line.lstrip().startswith("*")]
    return "\n".join([*lines[start:end], *around, ".ends"]) if around else card
