"""Tests of the boolean algebra behind the logic converter, and of its gates."""

from __future__ import annotations

import random

import pytest

from core.logic import LogicError, depth_of, gates_of, parse_logic, result_of, rows, simplified, table_of
from core.models import NetlistGenerator, Point, Schematic, Severity
from core.symbols import BUILTIN_SYMBOLS as S
from io_parsers.logic import draw_gates


@pytest.mark.parametrize(
    ("text", "names", "table"),
    [
        ("AB", "AB", "0001"), ("a and not b", "AB", "0010"), ("A'B + C", "ABC", "01110101"), ("!A & ~B", "AB", "1000"), ("/A || B", "AB", "1101"),
        ("A nand B", "AB", "1110"), ("A nor B", "AB", "1000"), ("A xnor B", "AB", "1001"), ("(A+B)'", "AB", "1000"), ("A''", "A", "01"),
        ("A ^ B ^ C", "ABC", "01101001"), ("A + B C", "ABC", "00011111"), ("A + 1", "A", "11"), ("A \u2295 B\u00b7C", "ABC", "00011110"),
    ],
)  # fmt: skip
def test_expressions(text: str, names: str, table: str) -> None:
    assert "".join("01"[value] for value in table_of(parse_logic(text), names)) == table


@pytest.mark.parametrize(("text", "message"), [("", "no expression"), ("A+", "not complete"), ("(A", "missing"), ("A)B", "not expected"),
                                                ("Q", "not known"), ("A++B", "not expected"), ("A + (+", "not expected")])  # fmt: skip
def test_mistakes(text: str, message: str) -> None:
    with pytest.raises(LogicError, match=message):
        parse_logic(text)


def test_simplified() -> None:
    assert simplified([False, True, True, False], "AB") == "AB' + A'B"
    assert simplified([value == "1" for value in "00010111"], "ABC") == "AB + AC + BC"
    assert simplified([False] * 4, "AB") == "0" and simplified([True, None], "A") == "1"
    assert simplified([None, True, False, False], "AB") == "A'", "what does not matter is used"
    segment_e = [value in (0, 2, 6, 8) if value < 10 else None for value in range(16)]
    assert simplified(segment_e, "ABCD") == "CD' + B'D'"


def _any_text(depth: int, names: str) -> str:
    if depth == 0:
        return random.choice(names)
    a, b = _any_text(depth - 1, names), _any_text(random.randrange(depth), names)
    return random.choice([f"({a})'", f"({a})({b})", f"({a}+{b})", f"({a} ^ {b})", f"({a} nand {b})", f"({a} xnor {b})", f"({a} nor {b})", f"({a}+0)", f"({a}^1)"])


def test_random_expressions_survive_every_conversion() -> None:
    random.seed(7)
    for _ in range(300):
        names = "ABCDE"[: random.randint(1, 5)]
        term = parse_logic(_any_text(random.randint(1, 5), names))
        table = table_of(term, names)
        short = simplified(table, names)
        assert table_of(parse_logic(short), names) == table
        if short in ("0", "1"):
            with pytest.raises(LogicError, match="always the same"):
                gates_of(parse_logic(short))
            continue
        for uses_nand in (False, True):
            gates = gates_of(term, uses_nand)
            assert [result_of(gates, dict(zip(names, bits))) for bits in rows(len(names))] == table
            assert not uses_nand or {gate.kind for gate in gates} == {"nand"}


def test_gates() -> None:
    assert [gate.kind for gate in gates_of(parse_logic("(AB)'"))] == ["nand"]
    assert [gate.kind for gate in gates_of(parse_logic("A"))] == ["buffer"]
    assert len(gates_of(parse_logic("AB + AC + BC"), uses_nand=True)) == 6
    assert [gate.inputs for gate in gates_of(parse_logic("AA"), uses_nand=True)] == [("A", "A"), ("g1", "g1")]
    assert max(depth_of(gates_of(parse_logic("ABCDEFGH"))).values()) == 3, "as few gates in a row as possible"


def test_drawn_gates() -> None:
    sheet = Schematic("main")
    sheet.place(S["ground"], Point(0, 0))
    sheet.add_label("b", Point(40, 40))
    names = draw_gates(sheet, gates_of(parse_logic("A'B + C")))
    assert names == {"A": "A", "B": "B_2", "C": "C", "OUT": "OUT"}
    assert {part.symbol.name for part in sheet.components.values()} == {"ground", "inverter", "and", "or"}
    netlist = NetlistGenerator(sheet).generate()
    assert not [item for item in netlist.diagnostics if item.severity is Severity.ERROR]
    assert {"A", "B_2", "C", "OUT"} <= set(netlist.pin_nets.values())
