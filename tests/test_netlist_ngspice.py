"""Checks generated netlists against a real ngspice, where one is available."""

from __future__ import annotations

import pytest

from core.models import NetlistGenerator, Point, Schematic, format_spice_value, parse_spice_value
from core.symbols import BUILTIN_SYMBOLS as S
from tests.conftest import RunNgspice
from tests.test_models import attenuator_project, divider

pytestmark = pytest.mark.ngspice


def place(sheet: Schematic, symbol: str, value: str | None, *nets: str) -> None:
    """Place a part away from the others and label its pins, in SPICE order."""
    part = sheet.place(S[symbol], Point(200 * len(sheet.components), 0), value=value)
    for (_, position), net in zip(part.pin_positions(), nets, strict=True):
        sheet.add_label(net, position)


def test_divider(run_ngspice: RunNgspice) -> None:
    result = run_ngspice(NetlistGenerator(divider()).generate(), "v(out)", "i(V1)")
    assert result["v(out)"] == pytest.approx(5.0)
    assert result["i(V1)"] == pytest.approx(-5e-3)


def test_hierarchy(run_ngspice: RunNgspice) -> None:
    result = run_ngspice(NetlistGenerator(attenuator_project()).generate(), "v(b)", "v(c)")
    assert result["v(b)"] == pytest.approx(4.0)
    assert result["v(c)"] == pytest.approx(2.0)


def test_number_suffixes_match_ngspice(run_ngspice: RunNgspice) -> None:
    texts = ["1T", "2G", "3Meg", "4k", "5", "6m", "7u", "8n", "9p", "1.5f", "2a", "3mil", "4F", "5megohm"]
    texts.append(format_spice_value(12345.678))
    sheet = Schematic("suffixes")
    for index, text in enumerate(texts):
        place(sheet, "voltage", f"DC {text}", f"n{index}", "0")
    names = [f"v(n{index})" for index in range(len(texts))]
    result = run_ngspice(NetlistGenerator(sheet).generate(), *names)
    for name, text in zip(names, texts):
        assert result[name] == pytest.approx(parse_spice_value(text), rel=1e-5), text


def test_every_builtin_symbol_simulates(run_ngspice: RunNgspice) -> None:
    sheet = Schematic("all parts")
    place(sheet, "voltage", "DC 5", "vp", "0")
    place(sheet, "voltage", "DC -5", "vn", "0")
    place(sheet, "voltage", "DC 2", "g", "0")
    loads: list[tuple[str, str]] = []

    def loaded(symbol: str, value: str | None, supply: str, *nets: str) -> None:
        node = f"o{len(loads)}"
        place(sheet, symbol, value, *(node if net == "*" else net for net in nets))
        place(sheet, "resistor", "1k", supply, node)
        loads.append((symbol, f"v({node})"))

    loaded("diode", None, "vp", "*", "0")
    loaded("zener", None, "vp", "0", "*")
    loaded("schottky", None, "vp", "*", "0")
    loaded("varicap", None, "vp", "0", "*")
    loaded("inductor", None, "vp", "*", "0")
    loaded("capacitor", None, "vp", "*", "0")
    loaded("current", "DC 1m", "vp", "*", "0")
    loaded("bvoltage", "V=2*V(g)", "0", "*", "0")
    loaded("bcurrent", "I=1m*V(g)", "0", "*", "0")
    loaded("vcvs", "3", "0", "*", "0", "g", "0")
    loaded("vccs", "1m", "0", "*", "0", "g", "0")
    loaded("njf", None, "vp", "*", "0", "0")
    loaded("pjf", None, "vn", "*", "0", "0")
    loaded("nmos", None, "vp", "*", "g", "0")
    loaded("nmos4", None, "vp", "*", "g", "0", "0")
    loaded("pmos", None, "vn", "*", "vn", "0")
    loaded("pmos4", None, "vn", "*", "vn", "0", "0")
    place(sheet, "voltage", "DC 1", "s", "0")  # V4: sense source carrying -1 mA
    place(sheet, "resistor", "1k", "s", "0")
    loaded("cccs", "V4 2", "0", "*", "0")
    loaded("ccvs", "V4 1k", "0", "*", "0")
    place(sheet, "voltage", "DC 1", "in", "0")
    loaded("opamp", None, "0", "in", "*", "vp", "vn", "*")
    place(sheet, "resistor", "1Meg", "vp", "bn")
    loaded("npn", None, "vp", "*", "bn", "0")
    place(sheet, "resistor", "1Meg", "vn", "bp")
    loaded("pnp", None, "vn", "*", "bp", "0")

    assert {symbol for symbol, _ in loads} | {"voltage", "resistor", "ground"} == {
        name for name, symbol in S.items() if symbol.category not in ("Digital", "Interactive", "Instruments", "Custom models", "Thermal")  # tested elsewhere
    }
    netlist = NetlistGenerator(sheet).generate()
    assert netlist.diagnostics == []
    result = run_ngspice(netlist, *(name for _, name in loads))
    value = {symbol: result[name] for symbol, name in loads}
    assert 0.5 < value["diode"] < 0.9
    assert 4.5 < value["zener"] < 5.1
    assert 0.2 < value["schottky"] < 0.4 and value["varicap"] == pytest.approx(5, abs=1e-3)
    assert value["opamp"] == pytest.approx(1, abs=1e-3)
    assert value["inductor"] == pytest.approx(0, abs=1e-6)
    assert value["capacitor"] == pytest.approx(5)
    assert value["current"] == pytest.approx(4)
    assert value["bvoltage"] == pytest.approx(4)
    assert value["bcurrent"] == pytest.approx(-2)
    assert value["vcvs"] == pytest.approx(6)
    assert value["vccs"] == pytest.approx(-2)
    assert value["cccs"] == pytest.approx(2)
    assert value["ccvs"] == pytest.approx(-1)
    # Each transistor conducts, and complementary types mirror each other.
    for n_type, p_type in (("npn", "pnp"), ("njf", "pjf"), ("nmos4", "pmos4"), ("nmos", "pmos")):
        assert -0.1 < value[n_type] < 4.8, n_type
        assert -4.8 < value[p_type] < 0.1, p_type
    assert value["nmos"] == pytest.approx(value["nmos4"])
    assert value["pmos"] == pytest.approx(value["pmos4"])
    assert value["npn"] == pytest.approx(-value["pnp"], rel=1e-3)
    assert value["njf"] == pytest.approx(-value["pjf"], rel=1e-3)
