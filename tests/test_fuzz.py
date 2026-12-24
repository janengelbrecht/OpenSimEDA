"""Damaged and malicious files: every one is read, or refused with an explanation, and soon."""

from __future__ import annotations

import random
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core import erc
from core.engine.bindings import NgspiceError, load_library
from core.models import ModelError, NetlistGenerator, Project
from io_parsers.formats import import_file
from tests.conftest import ROOT

_SEED = 13
_LONGEST = 10.0
_NUMBERS = (b"-1", b"0", b"1e400", b"nan", b"99999999999999999999", b"", b"1.5", b"abc")


def _truncate(data: bytes, chance: random.Random) -> bytes:
    return data[: chance.randrange(len(data))]


def _change_bytes(data: bytes, chance: random.Random) -> bytes:
    changed = bytearray(data)
    for _ in range(chance.randint(1, 20)):
        changed[chance.randrange(len(changed))] = chance.randrange(256)
    return bytes(changed)


def _drop_lines(data: bytes, chance: random.Random) -> bytes:
    lines = data.split(b"\n")
    for _ in range(min(len(lines) - 1, chance.randint(1, 5))):
        lines.pop(chance.randrange(len(lines)))
    return b"\n".join(lines)


def _shuffle(data: bytes, chance: random.Random) -> bytes:
    lines = data.split(b"\n")
    chance.shuffle(lines)
    return b"\n".join(lines)


def _repeat(data: bytes, chance: random.Random) -> bytes:
    start = chance.randrange(len(data))
    return data[:start] + data[start : start + chance.randint(1, 200)] * chance.randint(2, 30) + data[start:]


def _other_encoding(data: bytes, chance: random.Random) -> bytes:
    return data.decode("latin1").encode("utf-16")[chance.randrange(3) :]


def _change_numbers(data: bytes, chance: random.Random) -> bytes:
    found = list(re.finditer(rb"-?\d+", data))
    for match in sorted(chance.sample(found, min(len(found), 4)), key=lambda match: -match.start()):
        data = data[: match.start()] + chance.choice(_NUMBERS) + data[match.end() :]
    return data


def _noise(_data: bytes, chance: random.Random) -> bytes:
    return chance.randbytes(chance.randint(1, 20_000))


DAMAGE: tuple[Callable[[bytes, random.Random], bytes], ...] = (
    _truncate, _change_bytes, _drop_lines, _shuffle, _repeat, _other_encoding, _change_numbers, _noise,
)  # fmt: skip
FOLDERS = sorted(path.name for path in (ROOT / "examples").iterdir() if path.is_dir())


def _read(path: Path) -> None:
    try:
        project = Project.load(path) if path.suffix == ".osim" else import_file(path).project
        erc.check(project, NetlistGenerator(project).generate())
    except (ModelError, OSError) as exc:
        assert str(exc).strip(), "a refusal has to be explained"


@pytest.mark.parametrize("folder", FOLDERS)
@pytest.mark.parametrize("damage", DAMAGE, ids=lambda damage: damage.__name__.strip("_"))
def test_damaged_files(folder: str, damage: Callable[[bytes, random.Random], bytes], tmp_path: Path) -> None:
    chance = random.Random(f"{_SEED} {folder} {damage.__name__}")
    files = sorted(path for path in (ROOT / "examples" / folder).iterdir() if path.suffix in (".cir", ".asc", ".qsch", ".kicad_sch", ".sch", ".osim"))
    assert files
    for number in range(12):
        source = chance.choice(files)
        target = tmp_path / f"damaged{source.suffix}"
        target.write_bytes(damage(source.read_bytes(), chance))
        started = time.perf_counter()
        try:
            _read(target)
        except Exception as exc:
            raise AssertionError(f"number {number}, made from {source.name}") from exc
        assert time.perf_counter() - started < _LONGEST


_LINES = (
    "V1 a 0 1", "R1 a 0 1k", ".param x=1", "X1 a b s", "x1 p=1", ".model m d(is=1)", ".subckt s a b", ".ends", "B1 a 0 V=", "D1 a", "Q1 c b e",
    "M1 d g s m", "+ x=1", ".tran 1u 1m", "K1 L1 L2", "L1 a 0 1 rser=", "C1 a 0 {x", ".meas tran x max", ".lib", ".include", ".func f(x) {x}",
    "A1 a b c d e f g h BUF", ".ic", ".save", ".four", ".options", "J1 a b", "G1 a 0 laplace", ".global", "E1 a 0 value", "S1 a b", "T1 a 0 b 0",
)  # fmt: skip


def test_odd_netlists(tmp_path: Path) -> None:
    chance = random.Random(_SEED)
    path = tmp_path / "odd.cir"
    for _ in range(600):
        lines = [list(chance.choice(_LINES)) for _ in range(chance.randint(1, 10))]
        for line in lines:
            for _ in range(chance.randrange(4)):
                at = chance.randrange(len(line) + 1)
                line[at : at + chance.randrange(3)] = chance.choice("(){}=+-*/.,;:'\"$#%&!? \tab01")
        text = "\n".join(["odd", *map("".join, lines), ".end"])
        path.write_text(text, encoding="utf-8")
        try:
            _read(path)
        except Exception as exc:
            raise AssertionError(text) from exc


# Name, netlist, exit code of the program, and a word of the explanation.
EVIL = (
    ("no .ends", "V1 a 0 1\nX1 a 0 s\n.subckt s a b\nR1 a b 1k\n.op", 1, "never closed"),
    ("no ground", "V1 a b 1\nR1 a b 1k\n.op", 1, "no ground"),
    ("two sources", "V1 a 0 1\nV2 a 0 2\nR1 a 0 1k\n.op", 1, "parallel"),
    ("unknown model", "V1 a 0 1\nD1 a 0 NOPE\n.op", 1, "model"),
    ("unknown block", "V1 a 0 1\nX1 a 0 NOPE\n.op", 1, "unknown subckt"),
    ("text as value", "V1 a 0 1\nR1 a 0 hello\n.op", 1, "hello"),
    ("empty", "", 1, "nothing to simulate"),
    ("time in words", "V1 a 0 1\nR1 a 0 1k\n.tran x y", 1, ".tran"),
    ("block in itself", "V1 a 0 1\nX1 a 0 s\n.subckt s a b\nX1 a b s\n.ends\n.op", 1, "unknown subckt"),
    ("parameters in a ring", ".param a={b} b={a}\nV1 a 0 {a}\nR1 a 0 1k\n.op", 1, "rror"),
    ("division by zero", "V1 a 0 1\nR1 a 0 {1/0}\n.op", 1, "inf"),
    ("no such file", ".include missing.lib\nV1 a 0 1\nR1 a 0 1k\n.op", 1, "rror"),
    ("includes itself", ".include {file}\nV1 a 0 1\nR1 a 0 1k\n.op", 1, "rror"),
    ("endless steps", "V1 a 0 1\nR1 a 0 {r}\n.step param r 1 1e9 1\n.op", 1, "more than"),
    ("steps of nothing", "V1 a 0 1\nR1 a 0 {r}\n.step param r 1 10 0\n.op", 1, "increment is 0"),
    ("deep parentheses", f"V1 a 0 1\nR1 a 0 {{{'(' * 3000}1{')' * 3000}}}\n.op", 1, "rror"),
    ("no resistance", "V1 a 0 1\nR1 a b 0\nR2 b 0 1k\n.op", 0, ""),
    ("floating nodes", "V1 a 0 1\nR1 a 0 1k\nC1 b c 1n\nC2 b c 1n\n.op", 0, ""),
)


def test_evil_circuits_end_with_a_code_and_an_explanation(tmp_path: Path) -> None:
    """In processes of their own, as nothing else would notice that ngspice has crashed."""
    try:
        load_library()
    except NgspiceError as exc:
        pytest.skip(str(exc))

    def run(case: tuple[int, tuple[str, str, int, str]]) -> str:
        number, (name, body, code, word) = case
        path = tmp_path / f"evil{number}.cir"
        path.write_text(f"evil\n{body.replace('{file}', path.name)}\n.end\n" if body else "", encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "-b", str(path), *(["-m", "MAX V(a)"] if code == 0 else [])],
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )  # fmt: skip
        is_right = done.returncode == code and word in done.stderr and "Traceback" not in done.stderr
        return "" if is_right else f"{name}: code {done.returncode}: {done.stderr[-300:]}"

    with ThreadPoolExecutor(4) as pool:
        assert not [problem for problem in pool.map(run, enumerate(EVIL)) if problem]
