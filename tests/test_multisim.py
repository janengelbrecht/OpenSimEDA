"""Tests of designs and netlists from Multisim. The samples follow public descriptions; the program is not needed."""

from __future__ import annotations

import random
import struct
from collections.abc import Mapping
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from core.models import NetlistGenerator, Project
from io_parsers import multisim, pkware
from io_parsers.common import ParseError
from io_parsers.formats import export_file, import_file
from tests.conftest import RunNgspice, is_part, wiring

# --------------------------------------------------------------------------- #
# Compression
# --------------------------------------------------------------------------- #


class _Bits:
    def __init__(self) -> None:
        self.value = self.count = 0

    def add(self, value: int, count: int) -> None:
        self.value |= value << self.count
        self.count += count


def implode(data: bytes, *, has_codes: bool = True) -> bytes:
    """Compress as PKWARE does, with a simple search for copies."""
    text, length, distance = (list(zip(pkware.codes(pkware.lengths(table)), pkware.lengths(table)))
                              for table in (pkware._TEXT, pkware._LENGTH, pkware._DISTANCE))  # fmt: skip
    bits = _Bits()

    def add_length(span: int) -> None:
        symbol = next(i for i, base in enumerate(pkware._BASE) if base <= span < base + (1 << pkware._EXTRA[i]))
        bits.add(*length[symbol])
        bits.add(span - pkware._BASE[symbol], pkware._EXTRA[symbol])

    position = 0
    while position < len(data):
        span, start = 0, -1
        for size in (300, 40, 9, 3, 2):
            piece = data[position : position + size]
            reach = 256 if size == 2 else 4096
            at = data.rfind(piece, max(0, position - reach), position + size - 1) if len(piece) == size else -1
            if at >= 0:
                span, start = size, at
                break
        if span:
            bits.add(1, 1)
            add_length(span)
            back, low = position - start - 1, 2 if span == 2 else 6
            bits.add(*distance[back >> low])
            bits.add(back & ((1 << low) - 1), low)
            position += span
        else:
            bits.add(0, 1)
            bits.add(*(text[data[position]] if has_codes else (data[position], 8)))
            position += 1
    bits.add(1, 1)
    add_length(519)
    return bytes((int(has_codes), 6)) + bits.value.to_bytes((bits.count + 7) // 8, "little")


def pack(xml: str, block: int = 5000) -> bytes:
    data = xml.encode()
    pieces = [data[start : start + block] for start in range(0, len(data), block)]
    head = b"MSMCompressedElectronicsWorkbenchXML" + struct.pack("<Q", len(data))
    return head + b"".join(struct.pack("<II", len(piece), len(packed := implode(piece))) + packed for piece in pieces)


def test_known_stream() -> None:
    assert pkware.explode(bytes.fromhex("00048224258f807f"), 13) == b"AIAIAIAIAIAIA"  # the example that comes with zlib


@pytest.mark.parametrize("has_codes", [True, False])
def test_streams(has_codes: bool) -> None:
    source = random.Random(7)
    samples = [b"", b"a", b"aaaaaaaaaaaaaaaa" * 40, bytes(range(256)) * 3, bytes(source.randrange(256) for _ in range(3000)),
               b"".join(source.choice((b"<Item ID=", b"abc", b"R1", b"\0")) for _ in range(3000))]  # fmt: skip
    for sample in samples:
        assert pkware.explode(implode(sample, has_codes=has_codes), len(sample)) == sample


def test_damaged_streams() -> None:
    good = implode(b"The quick brown fox " * 20)
    with pytest.raises(pkware.PackError, match="more data"):
        pkware.explode(good, 100)
    for size in range(len(good) - 1):
        with pytest.raises(pkware.PackError):
            pkware.explode(good[:size], 400)
    source = random.Random(3)
    for _ in range(300):  # never anything but this error
        broken = bytearray(good)
        broken[source.randrange(len(broken))] ^= 1 << source.randrange(8)
        try:
            pkware.explode(bytes(broken), 400)
        except pkware.PackError:
            pass


# --------------------------------------------------------------------------- #
# Designs
# --------------------------------------------------------------------------- #


class _Builder:
    """Writes the parts of a design that matter for its circuit."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.nets: dict[str, int] = {}
        self.next = 100

    def item(self, body: str) -> int:
        self.next += 1
        self.items.append(f'<Item CiID="{self.next}">{body}</Item>')
        return self.next

    def model(self, name: str, text: str) -> int:
        return self.item(f'<CiModel LocalName="&amp;ASC{name}"><CiaCString String={quoteattr("&ASC" + text)}/></CiModel>')

    def part(self, name: str, pins: Mapping[str, str], template: str = "", params: tuple[str, ...] = (), model: int = 0, strings: str = "") -> None:
        values = "".join(f'<Item Value="{value}"/>' for value in params)
        texts = "".join(f'<Item String="&amp;ASC{text}"/>' for text in strings.split("|"))
        key = self.item(
            f'<CiComponent LocalName="&amp;ASC{name}" Model="{model}"><CiaParamList><parameters>{values}</parameters></CiaParamList>'
            f"<CiaCollString><strings>{texts}</strings></CiaCollString>"
            f"<CiaSpiceTmpltExprt String={quoteattr('&ASC' + template)}/></CiComponent>"
        )
        for pin, net in pins.items():
            if net and net not in self.nets:
                self.nets[net] = self.item(f'<CiNode LocalName="&amp;ASC{net}"/>')
            nodes = f'<Item CiID="{self.nets[net]}"/>' if net else ""
            self.item(f'<CiPort Component="{key}" LocalName="&amp;ASC{pin}"><Nodes>{nodes}</Nodes></CiPort>')

    def xml(self) -> str:
        return f'<?xml version="1.0"?>\n<MSMElectronicsWorkbench Schema="67"><Objects>{"".join(self.items)}</Objects></MSMElectronicsWorkbench>'


def amplifier() -> _Builder:
    made = _Builder()
    transistor = made.model("2N2222A", ".MODEL 2N2222A NPN (IS=1e-14 BF=200)")
    made.part("V1", {"1": "VCC", "2": "0"}, "v%p %t1 %t2 dc #0", ("12",))
    made.part("R1", {"1": "VCC", "2": "3"}, "r%p %t1 %t2 #0", ("1000000",))
    made.part("R2", {"1": "VCC", "2": "4"}, "r%p %t1 %t2 <#0*2>", ("500",))
    made.part("Q1", {"B": "3", "C": "4", "E": "0"}, "q%p %tC %tB %tE %m", model=transistor)
    made.part("GND1", {"1": "0"})
    return made


def load(tmp_path: Path, made: _Builder, *, packed: bool = True) -> tuple[Project, list[str]]:
    path = tmp_path / "design.ms14"
    path.write_bytes(pack(made.xml()) if packed else made.xml().encode())
    result = import_file(path)
    return result.project, [item.message for item in result.diagnostics]


@pytest.mark.parametrize("packed", [True, False])
def test_a_design(tmp_path: Path, packed: bool, run_ngspice: RunNgspice) -> None:
    project, messages = load(tmp_path, amplifier(), packed=packed)
    assert len(messages) == 1 and "drawn anew" in messages[0]
    names = {part.reference for part in project.root_sheet.components.values() if is_part(part)}
    assert names == {"V1", "R1", "R2", "Q1"}
    found = run_ngspice(NetlistGenerator(project).generate(), "v(vcc)", "v(4)")
    assert found["v(vcc)"] == 12 and found["v(4)"] == pytest.approx(12 - 1000 * 200 * 11.3e-6, abs=0.05)


def test_parts_without_a_template(tmp_path: Path) -> None:
    made = _Builder()
    diode = made.model("1N4148", ".MODEL 1N4148 D(IS=1n)")
    made.part("VCC", {"1": "VCC"}, params=("5",))
    made.part("R1", {"1": "VCC", "2": "a"}, params=("100",))
    made.part("D1", {"K": "0", "A": "a"}, model=diode)
    made.part("U7", {"1": "a", "2": "b"}, "%vsomething")
    made.part("C1", {"1": "a", "2": ""}, "c%p %t1 %t2 #1", ("1u",))
    project, messages = load(tmp_path, made)
    assert any("left out: U7" in message for message in messages)
    text = NetlistGenerator(project).generate().text
    assert "D1 a 0 1N4148" in text and "R1 VCC a 100" in text and "1u" in text


def test_instruments_become_ours(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    made = _Builder()
    made.model("FG", "vfgen_src_positive 3 2 dc 0 ac 2 sin(0 2 1000 0)")
    made.part("XFG1", {"1": "in", "2": "0", "3": ""}, strings="|x sin(0.5 2 1000 0)")
    made.part("XSC1", {"1": "in", "2": "out", "3": "", "4": "0", "5": "0", "6": ""})
    made.part("XSC2", {**{str(number): f"n{number}" for number in range(1, 5)}, "5": "", "6": "", "7": ""})
    made.part("XMM1", {"1": "out", "2": "0"})
    made.part("XBP1", {"1": "in", "2": "0", "3": "out", "4": "0"})
    made.part("XLA1", {str(number): f"d{number}" for number in range(1, 17)})
    made.part("XWG1", {"1": "d1"})
    made.part("XWM1", {"1": "in", "2": "0", "3": "out", "4": "w"})
    made.part("XFC1", {"1": "out"})
    made.part("XIV1", {"1": "i1", "2": "i2"})
    made.part("XNA1", {"1": "n1", "2": "n2"})
    made.part("XLC1", {str(number): f"d{number}" for number in range(1, 10)})
    made.part("XSA1", {"1": "out"})
    made.part("R1", {"1": "in", "2": "out"}, "r%p %t1 %t2 #0", ("1000",))
    made.part("R2", {"1": "w", "2": "0"}, "r%p %t1 %t2 #0", ("1000",))
    project, messages = load(tmp_path, made)
    kinds = {part.reference: part.symbol.name for part in project.root_sheet.components.values()}
    assert kinds["XFG1"] == "function_generator" and kinds["XSC1"] == "oscilloscope2" and kinds["XSC2"] == "oscilloscope4"
    assert (kinds["XMM1"], kinds["XBP1"], kinds["XLA1"], kinds["XWG1"]) == ("multimeter", "bode_plotter", "logic_analyzer16", "word_generator")
    assert [kinds[name] for name in ("XWM1", "XFC1", "XIV1", "XNA1", "XLC1")] == [
        "wattmeter", "frequency_counter", "iv_analyzer", "network_analyzer", "logic_converter"]
    assert "XSA1" not in kinds and any("spectrum analyzer" in message for message in messages)
    found = run_ngspice(NetlistGenerator(project).generate(), "maximum(in)", "maximum(out)", analysis="tran 1u 2m")
    assert found["maximum(in)"] == pytest.approx(2.5, rel=1e-2) and found["maximum(out)"] == pytest.approx(1.25, rel=1e-2)


def test_both_outputs_of_a_generator(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    made = _Builder()
    made.part("XFG1", {"1": "p", "2": "0", "3": "n"}, strings="|x sin(0 2 1000 0)")
    made.part("R1", {"1": "p", "2": "n"}, "r%p %t1 %t2 #0", ("1000",))
    project, _ = load(tmp_path, made)
    found = run_ngspice(NetlistGenerator(project).generate(), "maximum(p)", "maximum(p-n)", analysis="tran 1u 2m")
    assert found["maximum(p)"] == pytest.approx(2, rel=1e-2) and found["maximum(p-n)"] == pytest.approx(4, rel=1e-2)


def test_marks_on_texts() -> None:
    assert multisim.decode("&ASC5.1k") == "5.1k" and multisim.decode("&UNI10_uc100b5F") == "10\u00b5F"
    assert multisim.decode(None) == "" and multisim.decode("plain") == "plain"


def test_damaged_designs(tmp_path: Path) -> None:
    good, path = pack(amplifier().xml()), tmp_path / "broken.ms14"
    entity = b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><MSMElectronicsWorkbench/>'
    empty = b'<?xml version="1.0"?><MSMElectronicsWorkbench/>'
    huge = good[:36] + struct.pack("<Q", 1 << 60) + good[44:]
    for data in (b"", b"\xd0\xcf\x11\xe0 old", good[:40], good[:60], good[:-9], huge, entity, empty, b"<ElectronicsWorkbench><a>"):
        path.write_bytes(data)
        with pytest.raises(ParseError):
            import_file(path)
    with pytest.raises(ParseError, match="not written"):
        export_file(Project(), tmp_path / "new.ms14")


# --------------------------------------------------------------------------- #
# Netlists
# --------------------------------------------------------------------------- #

NETLIST = """** Design1 **
*
* NI Multisim to SPICE Netlist Export
* Generated by: someone
*

*## Multisim Component V1 ##*
vV1 in 0 dc 10 ac 1 0
+       distof1 0 0
+       distof2 0 0

*## Multisim Component R1 ##*
rR1 in out 1000 vresR1
.model vresR1 r(  )

*## Multisim Component R2 ##*
rR2 out 0 1000 vresR2
.model vresR2 r(  )

*## Multisim Component U1 ##*
xU1 out 0 LOAD
.subckt LOAD 1 2
rr1 1 2 1000
.ends

*## Multisim Component XMM1 ##*
xXMM1 out 0 MULTIMETER_VIRTUAL
"""


def test_an_exported_netlist(tmp_path: Path, run_ngspice: RunNgspice) -> None:
    path = tmp_path / "Design1.cir"
    path.write_text(NETLIST)
    result = import_file(path)
    sheet = result.project.root_sheet
    kinds = {part.reference: part.symbol.name for part in sheet.components.values() if is_part(part)}
    assert set(kinds) == {"V1", "R1", "R2", "XU1", "XMM1"} and kinds["XMM1"] == "multimeter"
    assert not any("Multisim Component" in text.text for text in sheet.texts.values())
    found = run_ngspice(NetlistGenerator(result.project).generate(), "v(out)")
    assert found["v(out)"] == pytest.approx(10 / 3, rel=1e-3)
    files, _ = export_file(result.project, tmp_path / "again.cir")
    again = [pins for _, pins in wiring(import_file(files[0]).project.root_sheet)]
    for _, pins in wiring(sheet):  # the meter is not in a netlist
        assert any({pin for pin in pins if pin[0] != "XMM1"} <= others for others in again)


def test_names() -> None:
    assert [multisim.tidy_name(name) for name in ("rR1", "vV1", "qQ1", "R1", "r1", "xU1", "vresR1")] == ["R1", "V1", "Q1", "R1", "R1", "XU1", "VresR1"]
    assert multisim.instrument_kind("XSC1") == "XSC" and multisim.instrument_kind("xXMM12") == "XMM" and not multisim.instrument_kind("XU1")
    assert not multisim.is_multisim_netlist("title\nR1 1 0 1k\n")


def test_names_do_not_clash(tmp_path: Path) -> None:
    path = tmp_path / "clash.cir"
    path.write_text("** Multisim **\n* Multisim\nrR1 a 0 1k\nR1 a 0 2k\n.end\n")
    values = sorted(part.value for part in import_file(path).project.root_sheet.components.values() if is_part(part))
    assert values == ["1k", "2k"]
