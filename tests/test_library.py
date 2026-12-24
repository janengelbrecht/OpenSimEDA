"""Tests of the parts library, the model index and the model maker."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from core import model_maker
from core.engine.bindings import NgspiceError
from core.engine.bindings import load_library as load_engine
from core.engine.session import NgspiceSession, SimulationState
from core.library import (
    Library,
    LibraryError,
    Part,
    apply_part,
    definitions,
    extract,
    match_pins,
    model_text,
    part_from,
    part_of,
    rename_own_model,
    set_model,
    standard_folder,
    suggest_symbol,
)
from core.model_index import ModelIndex, read_entry
from core.models import Component, Netlist, NetlistGenerator, Point, Project, Schematic, Severity, SymbolDef
from core.symbols import BUILTIN_SYMBOLS as S
from tests.conftest import ROOT, RunNgspice

AMPLIFIER = """\
* two parts that belong together
.param gain=1e5
.subckt MYAMP inp inn vcc vee out  ; the usual order
E1 x 0 inp inn {gain}
R1 x out 50
D1 out vcc DCLAMP
.ends MYAMP
.model DCLAMP D(IS=1p)
.model OTHER NPN(BF=80
+ IS=1f)
"""


@pytest.fixture(scope="module")
def library() -> Library:
    return Library(own=Path("no such folder"))


def place(sheet: Schematic, symbol: SymbolDef, nets: dict[str, str], value: str | None = None) -> Component:
    """Place a part and label its pins by their names."""
    part = sheet.place(symbol, Point(400 * len(sheet.components), 0), value=value)
    for pin, position in part.pin_positions():
        sheet.add_label(nets[pin.name], position)
    return part


# -- definitions ------------------------------------------------------------------------------------ #


def test_definitions_are_found_with_their_continuations() -> None:
    amplifier, clamp, other = definitions(AMPLIFIER)
    assert amplifier.ports == ("inp", "inn", "vcc", "vee", "out") and amplifier.text.endswith(".ends MYAMP")
    assert (clamp.kind, clamp.family) == ("D", "diode")
    assert other.text == ".model OTHER NPN(BF=80\n+ IS=1f)" and other.family == "npn"


def test_ports_end_where_parameters_begin() -> None:
    for header in (".subckt A p n PARAMS: R=1", ".subckt A p n R=1", ".subckt A p\n+ n R = 1"):
        assert definitions(f"{header}\nR1 p n {{R}}\n.ends")[0].ports == ("p", "n"), header


@pytest.mark.parametrize(
    ("text", "message"),
    [(".subckt A 1 2\nR1 1 2 1k", "no .ends"), (".model", "needs a name"), (".model X", "needs a name and a type")],
)
def test_damaged_definitions(text: str, message: str) -> None:
    with pytest.raises(LibraryError, match=re.escape(message)):
        definitions(text)
    good = ".model D1 D(IS=1f)"
    assert [item.name for item in definitions(f"{text}\n{good}", is_strict=False)][-1:] == ["D1"]


def test_extract_brings_what_is_needed_and_no_more() -> None:
    text = extract(AMPLIFIER, "myamp")
    assert ".param gain" in text and "DCLAMP D" in text and "OTHER" not in text


def test_symbols_are_guessed() -> None:
    guesses = {
        ".model A D": "diode", ".model A PJF": "pjf", ".model A VDMOS(pchan Vto=-1)": "pmos", ".model A SW": "",
        ".subckt A D G S\nM1 D G S S X\n.model X NMOS\n.ends": "nmos",
        ".subckt A drain gate source\nM1 drain gate source source X\n.model X PMOS\n.ends": "pmos",
        ".subckt A in+ in- vcc vee out\nR1 in+ in- 1\n.ends": "opamp", ".subckt A 1 2 3 4\nR1 1 2 1\n.ends": "",
    }  # fmt: skip
    for text, symbol in guesses.items():
        assert suggest_symbol(definitions(text)[0]) == symbol, text


def test_pins_are_matched_by_name() -> None:
    assert match_pins(S["npn"], ("e", "b", "c")) == (3, 2, 1)
    assert match_pins(S["opamp"], ("out", "vin-", "vin+", "vee", "vcc")) == (5, 2, 1, 4, 3)
    assert match_pins(S["npn"], ("1", "2", "3")) == (1, 2, 3)  # nothing known
    assert match_pins(S["npn"], ("1", "2")) is None


# -- the standard library ----------------------------------------------------------------------------- #


def listed_names() -> list[str]:
    """All names in the user's list."""
    names, category = [], False
    for line in (ROOT / "modeller.txt").read_text("utf-8").splitlines():
        category = category or bool(re.match(r"\d+\. ", line))
        if line.startswith("\u2022") and category and "Ofte" not in line:
            found = re.split(r",\s*(?![^()]*\))", line.split(":", 1)[-1].lstrip("\u2022 "))
            names += [re.sub(r"\s*\(.*?\)", "", name).strip() for name in found if name.strip()]
    return names


@pytest.mark.standard_library
def test_every_listed_model_is_there(library: Library) -> None:
    names = listed_names()
    assert len(names) > 360 and library.errors == []
    assert [name for name in names if name not in library] == []


def test_every_part_is_complete(library: Library) -> None:
    for part in library:
        symbol = part.symbol_def()
        assert part.category and part.note and symbol.default_value in symbol.models, part.name
        assert [pin.number for pin in symbol.ordered_pins] == list(range(1, len(symbol.pins) + 1)), part.name


CATEGORY_FILES = sorted(standard_folder().glob("*.lib"))


def netlist_of(path: Path, library: Library) -> Netlist:
    """Put all parts of a file in one circuit. This checks their text, not what they do."""
    sheet = Schematic("all")
    place(sheet, S["voltage"], {"+": "vcc", "-": "0"}, "DC 5")
    for part in library:
        if part.path == path:
            symbol = part.symbol_def()
            place(sheet, symbol, {pin.name: _net(pin.name, len(sheet.components)) for pin in symbol.pins})
    netlist = NetlistGenerator(sheet).generate()
    problems = [item for item in netlist.diagnostics if item.severity is not Severity.INFO and "only one" not in item.message]
    assert problems == []
    return netlist


@pytest.mark.ngspice
@pytest.mark.parametrize("path", CATEGORY_FILES, ids=lambda path: path.stem[:2])
def test_ngspice_accepts_every_part(path: Path, library: Library, run_ngspice: RunNgspice) -> None:
    assert run_ngspice(netlist_of(path, library), "v(vcc)")["v(vcc)"] == pytest.approx(5)


def test_the_engine_accepts_every_part(library: Library) -> None:
    """The application uses the DLL, which finds its code models in another way than the program."""
    try:
        session = NgspiceSession(load_engine())
    except NgspiceError as exc:
        pytest.skip(str(exc))
    try:
        for path in CATEGORY_FILES:
            netlist = netlist_of(path, library)
            session.load([netlist.title, *netlist.body, ".op", ".end"])
            session.run()
            assert session.wait(20) is SimulationState.FINISHED, path.stem
            assert session.plots[0].read("vcc") == pytest.approx([5]), path.stem
    finally:
        session.close()

def _net(pin: str, number: int) -> str:
    return "vcc" if pin.lower() in ("vcc", "v+") else f"out{number}" if pin == "OUT" else "0"


@pytest.mark.ngspice
def test_an_opamp_and_a_transistor_do_their_job(library: Library, run_ngspice: RunNgspice) -> None:
    sheet = Schematic("follower")
    place(sheet, S["voltage"], {"+": "vp", "-": "0"}, "DC 12")
    place(sheet, S["voltage"], {"+": "vn", "-": "0"}, "DC -12")
    place(sheet, S["voltage"], {"+": "in", "-": "0"}, "DC 1")
    place(sheet, library["TL072"].symbol_def(), {"+": "in", "-": "out", "V+": "vp", "V-": "vn", "OUT": "out"})
    place(sheet, library["BC547"].symbol_def(), {"C": "c", "B": "b", "E": "0"})
    place(sheet, S["resistor"], {"1": "vp", "2": "c"}, "1k")
    place(sheet, S["resistor"], {"1": "vp", "2": "b"}, "10k")
    place(sheet, library["IRF540N"].symbol_def(), {"D": "d", "G": "vp", "S": "0"})
    place(sheet, S["resistor"], {"1": "vp", "2": "d"}, "12")
    result = run_ngspice(NetlistGenerator(sheet).generate(), "v(out)", "v(c)", "v(d)")
    assert result["v(out)"] == pytest.approx(1, abs=0.02)
    assert 0 < result["v(c)"] < 0.3
    assert result["v(d)"] == pytest.approx(0.044, abs=0.02)


# -- searching ------------------------------------------------------------------------------------------ #


@pytest.mark.standard_library
@pytest.mark.parametrize(
    ("text", "first"),
    [("LM 358", "LM358"), ("lm358n", "LM358"), ("bc-547", "BC547"), ("ml358", "LM358"), ("2N 3055", "2N3055"),
     ("irfz44", "IRFZ44N"), ("74hc14", "74HC14")],
)  # fmt: skip
def test_search_forgives(library: Library, text: str, first: str) -> None:
    assert library.search(text)[0].name == first


@pytest.mark.standard_library
def test_search_by_type_and_speed(library: Library) -> None:
    assert {part.category for part in library.search("zener")} == {"Zener diodes"}
    assert len(library.search("opamp")) >= 40 and len(library.search("nand")) >= 3
    assert library.search("nothing like this") == [] and len(library.search("")) == len(library)
    start = time.perf_counter()
    for text in ("lm358", "transistor", "qqqqqq", "bc"):
        library.search(text)
    assert (time.perf_counter() - start) / 4 < 0.1


# -- the user's own parts -------------------------------------------------------------------------------- #


@pytest.mark.standard_library
def test_own_parts_are_kept_apart(tmp_path: Path) -> None:
    library = Library(own=tmp_path / "own")
    count = len(library)
    part = part_from(definitions(AMPLIFIER)[0], AMPLIFIER, "Mine")
    saved = library.save(part)
    assert library.is_own(saved) and saved.symbol == "opamp" and not library.is_own(library["LM358"])
    again = Library(own=tmp_path / "own")
    assert len(again) == count + 1 and again["myamp"].symbol_def().models == saved.symbol_def().models
    with pytest.raises(LibraryError, match="belongs to the program"):
        again.remove(again["LM358"])
    again.remove(again["MYAMP"])
    assert "MYAMP" not in Library(own=tmp_path / "own")


def test_own_part_comes_before_the_standard_one(tmp_path: Path) -> None:
    library = Library(own=tmp_path)
    library.save(Part("BC547", "Mine", ".model BC547 NPN(BF=123)", "npn", "BC547"))
    assert "BF=123" in library["BC547"].text and len(library.search("bc547")) == 1


@pytest.mark.standard_library
def test_damaged_files_do_not_stop_the_others(tmp_path: Path) -> None:
    (tmp_path / "bad.lib").write_text("*# {not json}\n.model A D\n", "utf-8")
    (tmp_path / "plain.lib").write_text(AMPLIFIER, "utf-8")
    library = Library(own=tmp_path)
    assert len(library.errors) == 1 and "bad.lib" in library.errors[0]
    assert library["MYAMP"].category == "plain" and "LM358" in library


def test_unusable_part_is_not_saved(tmp_path: Path) -> None:
    library = Library(own=tmp_path)
    with pytest.raises(LibraryError, match="does not fit"):
        library.save(Part("X", "Mine", ".model X PNP", "npn", "X"))
    assert not list(tmp_path.iterdir())


# -- models typed by the user ----------------------------------------------------------------------------- #


def test_model_of_a_diode() -> None:
    part = Component.create(S["diode"], "D1")
    set_model(part, ".model FAST D(IS=1n)")
    assert part.value == "FAST" and model_text(part) == ".model FAST D(IS=1n)" and S["diode"].models.get("FAST") is None
    set_model(part, "")
    assert model_text(part) == "" and part.value == "FAST"


def test_model_changes_the_kind_of_line() -> None:
    sheet = Schematic()
    part = place(sheet, S["nmos"], {"D": "d", "G": "g", "S": "0"})
    set_model(part, ".subckt FET s g d\nR1 d s 1\nR2 g s 1meg\n.ends")
    assert "X_M1 0 g d FET" in NetlistGenerator(sheet).generate().text
    set_model(part, ".model FET VDMOS(Vto=3)")
    assert "\nM1 d g 0 FET" in NetlistGenerator(sheet).generate().text


@pytest.mark.parametrize(
    ("symbol", "text", "message"),
    [
        ("npn", ".model X PNP(BF=1)", "does not fit"), ("npn", ".subckt X 1 2\nR1 1 2 1\n.ends", "2 nodes"),
        ("npn", "BF=100", "starts with .model"), ("diode", ".model X D(IS=1f", "parentheses"),
        ("custom2", ".subckt X 1 2\nR1 1 2 1", "no .ends"),
    ],
)  # fmt: skip
def test_mistakes_in_models(symbol: str, text: str, message: str) -> None:
    part = Component.create(S[symbol], "X1")
    before = part.value, part.symbol
    with pytest.raises(LibraryError, match=message):
        set_model(part, text)
    assert (part.value, part.symbol) == before


@pytest.mark.ngspice
def test_custom_parts_of_two_to_six_pins(run_ngspice: RunNgspice) -> None:
    sheet = Schematic("custom")
    place(sheet, S["voltage"], {"+": "a", "-": "0"}, "DC 1")
    parts = []
    for count in range(2, 7):
        symbol = S[f"custom{count}"]
        assert len(symbol.pins) == count
        nets = {pin.name: "0" for pin in symbol.pins} | {"1": f"n{count}"}
        parts.append(place(sheet, symbol, nets))
        place(sheet, S["resistor"], {"1": "a", "2": f"n{count}"}, "1k")
    set_model(parts[0], "R1 1 2 3k")  # only the inside
    assert parts[0].symbol.models["CUSTOM2"].startswith(".subckt CUSTOM2 1 2\n")
    result = run_ngspice(NetlistGenerator(sheet).generate(), "v(n2)", "v(n3)", "v(n6)")
    assert result["v(n2)"] == pytest.approx(0.75)
    assert result["v(n3)"] == pytest.approx(0.6)  # 1k + 1k in parallel with 1k
    assert result["v(n6)"] == pytest.approx(1.2 / 2.2)


@pytest.mark.ngspice
def test_two_models_of_the_same_name(run_ngspice: RunNgspice) -> None:
    sheet = Schematic("same")
    place(sheet, S["voltage"], {"+": "a", "-": "0"}, "DC 1")
    for node, value in (("x", "1k"), ("y", "3k")):
        part = place(sheet, S["custom2"], {"1": node, "2": "0"})
        set_model(part, f"R1 1 2 {{r}}\n.param r={value}")
        place(sheet, S["resistor"], {"1": "a", "2": node}, "1k")
    result = run_ngspice(NetlistGenerator(sheet).generate(), "v(x)", "v(y)")
    assert (result["v(x)"], result["v(y)"]) == (pytest.approx(0.5), pytest.approx(0.75))


def test_custom_name_follows_the_value() -> None:
    part = Component.create(S["custom3"], "X1")
    rename_own_model(part, "MIXER gain=2")
    assert part.value == "MIXER gain=2" and part.symbol.models["MIXER"].startswith(".subckt MIXER ")


@pytest.mark.standard_library
def test_library_model_for_a_placed_part(library: Library) -> None:
    part = Component.create(S["npn"], "Q1")
    assert apply_part(part, library["2N2222"]) and part.value == "2N2222" and "2N2222" in model_text(part)
    assert not apply_part(part, library["LM358"])
    with pytest.raises(LibraryError, match="PNP"):
        apply_part(part, library["2N2907"])


@pytest.mark.standard_library
@pytest.mark.parametrize("name", ["LM358", "74HC14", "BZX55C5V1", "74LS138", "TIP120"])
def test_placed_part_can_be_saved_again(library: Library, name: str) -> None:
    symbol = library[name].symbol_def()
    again = part_of(Component.create(symbol, "X1"), "COPY", "Mine").symbol_def()
    assert {(pin.number, pin.name) for pin in again.pins} == {(pin.number, pin.name) for pin in symbol.pins}
    assert again.models == symbol.models and again.prefix == symbol.prefix


@pytest.mark.standard_library
def test_models_survive_saving(library: Library) -> None:
    sheet = Schematic("Main")
    part = place(sheet, library["LM358"].symbol_def(), dict.fromkeys(("+", "-", "V+", "V-", "OUT"), "0"))
    restored = Project.from_dict(Project.single(sheet).to_dict()).sheets["Main"].components[part.id]
    assert model_text(restored) == model_text(part)


def test_number_traps_are_reported() -> None:
    sheet = Schematic()
    place(sheet, S["resistor"], {"1": "a", "2": "0"}, "1M")
    place(sheet, S["capacitor"], {"1": "a", "2": "0"}, "1F")
    place(sheet, S["resistor"], {"1": "a", "2": "0"}, "1meg")
    messages = [item.message for item in NetlistGenerator(sheet).generate().diagnostics]
    assert len(messages) == 2 and "milliohms" in messages[0] and "femtofarads" in messages[1]


# -- the index ---------------------------------------------------------------------------------------------- #


def test_index_follows_the_files(tmp_path: Path) -> None:
    folder = tmp_path / "models"
    folder.mkdir()
    (folder / "a.lib").write_text(AMPLIFIER, "utf-8")
    (folder / "b.lb5").write_bytes(".model LM-358X D(IS=1f)\n".encode("utf-16"))
    (folder / "picture.png").write_text(".model NOT D", "utf-8")
    index = ModelIndex(tmp_path / "index.sqlite")
    assert index.search("lm358") == [] and index.build(folder) == 4
    (entry,) = index.search("LM 358")
    assert (entry.name, entry.kind, entry.path.name) == ("LM-358X", "D", "b.lb5")
    assert read_entry(entry)[0].family == "diode"
    assert [item.name for item in index.search("amp")] == ["MYAMP", "DCLAMP"]
    (folder / "b.lb5").unlink()
    (folder / "a.lib").write_text(".model NEWONE D", "utf-8")
    seen: list[tuple[int, int]] = []
    assert index.build(folder, lambda done, count: seen.append((done, count))) == 1 and seen[-1] == (1, 1)
    with pytest.raises(LibraryError, match="cannot read"):
        read_entry(entry)


def test_index_can_be_stopped(tmp_path: Path) -> None:
    (tmp_path / "a.lib").write_text(AMPLIFIER, "utf-8")
    assert ModelIndex(tmp_path / "index.sqlite").build(tmp_path, is_cancelled=lambda: True) == 0


# -- models from figures -------------------------------------------------------------------------------------- #


def deck(*lines: str) -> Netlist:
    return Netlist("test", [part for line in lines for part in line.split("\n")], [])


@pytest.mark.ngspice
def test_made_diodes_pass_through_their_points(run_ngspice: RunNgspice) -> None:
    result = run_ngspice(deck(
        model_maker.diode("A", 0.62, 1e-3, 1.0, 0.1, 100), "D1 a 0 A", "I1 0 a 1m", "D2 b 0 A", "I2 0 b 100m",
        model_maker.zener("Z", 5.1, 5e-3, 35), "D3 0 c Z", "I3 0 c 5m", "D4 0 d Z", "I4 0 d 6m",
    ), "v(a)", "v(b)", "v(c)", "v(d)")  # fmt: skip
    assert result["v(a)"] == pytest.approx(0.62, abs=2e-3) and result["v(b)"] == pytest.approx(1, abs=5e-3)
    assert result["v(c)"] == pytest.approx(5.1, abs=0.01)
    assert result["v(d)"] - result["v(c)"] == pytest.approx(0.035, abs=0.006)


@pytest.mark.ngspice
def test_made_transistors(run_ngspice: RunNgspice) -> None:
    result = run_ngspice(deck(
        model_maker.bipolar("Q", "PNP", 200, 200e6, 0.2, 40, 4e-12), "Q1 c b 0 Q", "V1 c 0 -5", "I1 b 0 50u",
        model_maker.jfet("J", "NJF", 10e-3, 3), "J1 d 0 0 J", "V2 d 0 10",
        model_maker.mosfet("M", "NMOS", 3, 0.044, 10, 100, 1960e-12, 250e-12, 40e-12), "M1 e g 0 M", "I3 0 e 1", "V3 g 0 10",
    ), "i(v1)", "i(v2)", "v(e)")  # fmt: skip
    assert result["i(v1)"] == pytest.approx(10e-3, rel=0.15)
    assert result["i(v2)"] == pytest.approx(-10e-3, rel=0.1)
    assert result["v(e)"] == pytest.approx(0.044, rel=0.05)


@pytest.mark.parametrize("maker", model_maker.MAKERS, ids=lambda maker: maker.title)
def test_every_maker_gives_a_usable_part(maker: model_maker.Maker) -> None:
    text = maker.build("NEW1", {figure.key: figure.default for figure in maker.figures})
    symbol = Part("NEW1", "Mine", text, maker.symbol, "NEW1").symbol_def()
    assert symbol.default_value == "NEW1"
    required = next(figure for figure in maker.figures if not figure.is_optional)
    with pytest.raises(model_maker.MakerError, match="is missing"):
        maker.build("NEW1", {})
    with pytest.raises(model_maker.MakerError, match="not a number"):
        maker.build("NEW1", {figure.key: figure.default for figure in maker.figures} | {required.key: "4k7"})
    with pytest.raises(model_maker.MakerError, match="name"):
        maker.build("two words", {})


def test_impossible_figures() -> None:
    with pytest.raises(model_maker.MakerError, match="above the threshold"):
        model_maker.mosfet("M", "NMOS", 4, 0.1, 3, 60, 1e-9, 2e-10, 5e-11)
    with pytest.raises(model_maker.MakerError, match="must fall"):
        model_maker.varicap("V", 5e-12, 3, 30e-12, 25)