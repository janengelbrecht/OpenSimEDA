"""Builds ``library/*.lib`` from the collection in ``models/``.

    python tools/build_library.py [--index FILE]

For each part in ``modeller.txt`` all models of that name are tried in ngspice.
The first that behaves like the part is taken. If there is none, a model is made
from typical data-sheet figures, and the part says so in its note.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tools.logic as logic  # noqa: E402
from core.dialect import translate  # noqa: E402
from core.library import LibraryError, Part, definitions, extract  # noqa: E402
from core.model_maker import bipolar, diode, jfet, mosfet, opamp, varicap, zener  # noqa: E402
from core.models import to_spice_ascii  # noqa: E402
from core.spice_text import decode_text, self_contained  # noqa: E402

NGSPICE = Path(os.environ.get("NGSPICE_EXE", ROOT / "Spice64/bin/ngspice_con.exe"))
SKIPPED = {".asc", ".asy", ".plt", ".html", ".pdf", ".zip", ".gif", ".wav", ".log", ".png", ".djvu", ".exe", ".bak",
           ".raw", ".dll", ".jpg", ".m", ".as"}  # fmt: skip
SOURCES = ("cmp", "basic_models", "special_models", "MicroCap", "lib", "sub", "modelos", "examples")
CATEGORIES = {
    1: ("NPN small signal", "npn"), 2: ("PNP small signal", "pnp"), 3: ("NPN power", "npn"), 4: ("PNP power", "pnp"),
    5: ("NPN HF", "npn"), 6: ("PNP HF", "pnp"), 7: ("NPN VHF/UHF", "npn"), 8: ("PNP VHF/UHF", "pnp"),
    9: ("JFET N-channel", "njf"), 10: ("JFET P-channel", "pjf"), 11: ("MOSFET N-channel", "nmos"),
    12: ("MOSFET P-channel", "pmos"), 13: ("Op-amps", "opamp"), 14: ("Op-amps rail-to-rail", "opamp"),
    15: ("TTL logic", ""), 16: ("CMOS logic", ""), 17: ("Silicon diodes", "diode"), 18: ("Germanium diodes", "diode"),
    19: ("Zener diodes", "zener"), 20: ("Varicaps", "varicap"),
}  # fmt: skip
SCHOTTKY = {"BAT54", "1N5711", "1N5817", "1N5819", "1N5822", "SS14", "MBR1645"}
DARLINGTON = {"TIP120", "TIP121", "TIP122", "BD679", "BDX53C", "MJE800", "TIP125", "TIP126", "TIP127", "BD680", "BDX54C", "MJE700"}
# These are listed among the PNP and P-channel parts, but the real ones are not.
OPPOSITE = {"BFG35": "npn", "BFP193": "npn", "BFS18": "npn", "BF246A": "njf", "BF247A": "njf"}
# The same chip under another name, or in another case or number.
SAME = {
    "MPS2222A": "2N2222A", "MPS2907A": "2N2907A", "MCP6002": "MCP6001", "MCP6004": "MCP6001", "MCP602": "MCP601",
    "OPA2340": "OPA340", "OPA2134": "OPA134", "MMBFJ177": "J177", "BD136": "BD138", "2N2905": "2N2907",
}  # fmt: skip
# Transition frequencies in MHz, on-resistances at 10 V (or 4.5 V), gain-bandwidth products in MHz.
FT = {
    "BF199": 550, "BF240": 380, "BF241": 350, "BF254": 260, "BF255": 200, "BF494": 260, "BF495": 200, "2N2369": 500,
    "2N3866": 800, "2N4427": 800, "2N5109": 1200, "2SC1674": 600, "2SC3355": 6500, "BFR91": 5000, "BFR96": 5000,
    "MPSH10": 650, "BF324": 450, "BF450": 325, "BF451": 325, "BF506": 550, "BF509": 750, "2N2905": 200, "2N3638": 150,
    "2N4258": 700, "2N5160": 700, "2SA1016": 110, "MPSH81": 600, "BFT92": 5000, "BFR90": 5000, "BFR91A": 6000,
    "BFR92A": 5000, "BFR93A": 6000, "BFG135": 7000, "BFG520": 9000, "BFG540": 9000, "BFP420": 25000, "BFS17": 1500,
    "2N918": 900, "2N5179": 1400, "2SC3356": 7000, "2SC3357": 6500, "2SC5006": 4500, "NE68133": 9000, "MRF901": 4500,
    "BFT93": 5000, "BFG31": 5000, "BFG35": 4000, "BFP193": 8000, "BFQ149": 5000, "2N4957": 1600, "2SA1022": 300,
    "MRF536": 5000, "BFS18": 200,
}  # fmt: skip
RDS = {
    "2N7000": 5, "2N7002": 7.5, "BS170": 5, "BSS138": 3.5, "VN10KM": 5, "IRLML2502": 0.045, "IRF510": 0.54,
    "IRF520": 0.27, "IRF530": 0.16, "IRF540N": 0.044, "IRF640": 0.18, "IRF740": 0.55, "IRF840": 0.85, "IRFZ44N": 0.0175,
    "IRLZ44N": 0.022, "IRL540N": 0.044, "STP55NF06L": 0.018, "FDP8870": 0.0039, "IPP041N04N": 0.0041, "BS250": 14,
    "BSS84": 10, "VP0106": 8, "IRLML6401": 0.05, "IRLML6402": 0.065, "NDS356AP": 0.2, "IRF9510": 1.2, "IRF9520": 0.6,
    "IRF9530": 0.3, "IRF9540N": 0.117, "IRF9640": 0.5, "IRF4905": 0.02, "FQP27P06": 0.07, "NDP6020P": 0.05,
    "SPP80P06P": 0.023, "DMP3098L": 0.065,
}  # fmt: skip
LOGIC_LEVEL = {"IRLML6401", "IRLML6402", "IRLML2502", "NDP6020P"}  # thresholds below 1.6 V
GBW = {
    "LM741": 1, "LM358": 1, "LM324": 1, "NE5532": 10, "NE5534": 10, "LM301A": 1, "LM1458": 1, "RC4558": 3, "OP07": 0.6,
    "OP27": 8, "OP37": 63, "TL071": 3, "TL072": 3, "TL074": 3, "TL081": 3, "TL082": 3, "TL084": 3, "LF351": 4,
    "LF353": 4, "LF356": 5, "OPA134": 8, "OPA2134": 8, "AD711": 4, "AD712": 4, "LM318": 15, "AD817": 50, "EL2020": 50,
    "MCP6001": 1, "MCP601": 2.8, "LMV358": 1, "LMV324": 1, "TLV2371": 3, "TLV2372": 3, "TLV2462": 6.4, "AD820": 1.9,
    "AD822": 1.9, "AD8605": 10, "OPA340": 5.5, "OPA350": 38, "TS912": 1.2, "TS922": 4, "MAX492": 0.5, "TLC2272": 2.2,
}  # fmt: skip
VARICAPS = {  # picofarads at volts, twice
    "BB105": (17.5, 1, 2.3, 25), "BB109": (29, 3, 5.2, 25), "BB112": (470, 1, 21, 8), "BB139": (29, 3, 5, 25),
    "BB204": (39, 3, 14.5, 30), "BB405": (11, 3, 2.2, 28), "BB809": (30, 3, 5.2, 25), "BB910": (38, 0.5, 2.5, 28),
    "1SV101": (30, 3, 13, 9), "1SV149": (490, 1, 25, 8), "MV209": (29, 3, 5.6, 25), "MV2105": (15, 4, 7.5, 25),
    "MV2109": (33, 4, 15, 25), "SMV1232": (4.15, 0, 0.72, 15),
}  # fmt: skip
SMALL_GERMANIUM = (0.33, 1e-3, 1.0, 10e-3)
GOLD_BONDED = (0.30, 1e-3, 0.42, 10e-3)
GERMANIUM: dict[str, tuple[float, float, float, float, float]] = {  # forward points and reverse voltage
    "1N34A": (*SMALL_GERMANIUM, 60), "1N60": (0.35, 1e-3, 0.9, 10e-3, 40), "1N270": (*GOLD_BONDED, 80),
    "1N277": (*GOLD_BONDED, 100), "1N91": (0.12, 1e-3, 0.4, 0.15, 100), "AA112": (*SMALL_GERMANIUM, 20),
    "AA113": (*SMALL_GERMANIUM, 65), "AA116": (0.30, 1e-3, 0.9, 10e-3, 30), "AA118": (0.31, 1e-3, 1.05, 10e-3, 90),
    "AA119": (0.36, 1e-3, 1.3, 10e-3, 45), "AA143": (*GOLD_BONDED, 30), "OA47": (0.29, 1e-3, 0.39, 10e-3, 25),
    "OA70": (0.34, 1e-3, 1.2, 10e-3, 22), "OA79": (0.33, 1e-3, 1.1, 10e-3, 45), "OA81": (0.33, 1e-3, 1.15, 10e-3, 115),
    "OA85": (0.32, 1e-3, 1.0, 10e-3, 115), "OA90": (0.33, 1e-3, 1.0, 10e-3, 30), "OA91": (*SMALL_GERMANIUM, 115),
    "OA95": (0.32, 1e-3, 0.95, 10e-3, 115), "D9E": (0.33, 1e-3, 0.95, 10e-3, 50),
}  # fmt: skip
ZENER_SLOPE = {2.7: 85, 3.3: 85, 3.9: 85, 4.7: 60, 5.1: 35, 5.6: 25, 6.2: 10, 6.8: 8, 7.5: 7, 8.2: 7, 9.1: 10, 10: 15,
               12: 20, 15: 30, 18: 50, 24: 80}  # fmt: skip


def bjt_figures(hfe: float, ft: float, i_max: float, v_max: float, cob: float) -> tuple[float, ...]:
    """Put figures in megahertz and picofarads into the right order."""
    return hfe, ft * 1e6, i_max, v_max, cob * 1e-12


BIPOLARS = {
    "2SC2458": bjt_figures(200, 80, 0.15, 50, 2), "BD249C": bjt_figures(45, 3, 25, 100, 500),
    "BD250C": bjt_figures(45, 3, 25, 100, 500), "BF241": bjt_figures(75, 350, 0.025, 40, 0.4),
    "BF254": bjt_figures(115, 260, 0.03, 20, 0.9), "BF255": bjt_figures(67, 200, 0.03, 20, 0.9),
    "2SC1674": bjt_figures(90, 600, 0.02, 20, 1), "BF451": bjt_figures(60, 325, 0.025, 40, 0.5),
    "BF506": bjt_figures(45, 550, 0.03, 30, 0.6), "BF509": bjt_figures(70, 750, 0.03, 35, 0.5),
    "2SA1016": bjt_figures(200, 110, 0.05, 100, 2.2), "2N4957": bjt_figures(40, 1600, 0.03, 30, 0.6),
    "2SA1022": bjt_figures(110, 300, 0.03, 20, 1), "2SC3356": bjt_figures(120, 7000, 0.1, 12, 0.7),
    "2SC5006": bjt_figures(120, 4500, 0.1, 12, 0.7), "BFG31": bjt_figures(60, 5000, 0.1, 15, 1.4),
    "BFG35": bjt_figures(70, 4000, 0.15, 18, 1.4), "BFQ149": bjt_figures(50, 5000, 0.1, 15, 1.5),
    "BFP193": bjt_figures(100, 8000, 0.08, 12, 0.6), "BFS18": bjt_figures(67, 200, 0.03, 20, 0.9),
    "MRF536": bjt_figures(60, 5000, 0.03, 10, 0.8), "MRF901": bjt_figures(80, 4500, 0.03, 15, 0.5),
    "2N918": bjt_figures(60, 900, 0.05, 15, 1.2), "BFG520": bjt_figures(120, 9000, 0.07, 15, 0.4),
    "BFG540": bjt_figures(120, 9000, 0.12, 15, 0.7), "BFR92A": bjt_figures(90, 5000, 0.03, 15, 0.4),
    "NE68133": bjt_figures(100, 9000, 0.065, 10, 0.5), "2N4427": bjt_figures(60, 800, 0.4, 20, 3),
    "2N5109": bjt_figures(70, 1200, 0.4, 20, 2.5), "2N3866": bjt_figures(60, 800, 0.4, 30, 2.6),
}  # fmt: skip
MOSFETS = {  # threshold, resistance, at, voltage, and three capacitances in picofarads
    "STP55NF06L": (1.7, 0.014, 10, 60, 1700, 300, 105), "FDP8870": (2.0, 0.0034, 10, 30, 5200, 970, 570),
    "FQP27P06": (3, 0.055, 10, 60, 1100, 510, 120), "NDP6020P": (0.9, 0.041, 4.5, 20, 1590, 725, 215),
    "SPP80P06P": (3, 0.021, 10, 60, 4026, 1252, 467), "DMP3098L": (1.8, 0.056, 10, 30, 336, 70, 49),
    "BSS138": (1.3, 0.7, 10, 50, 27, 13, 6),
}  # fmt: skip
OPAMPS: dict[str, dict[str, float]] = {
    "LM1458": {"gbw": 1e6, "slew": 0.5e6, "supply_current": 1.4e-3, "bias": 80e-9, "output_resistance": 75},
    "TLV2462": {"gbw": 6.4e6, "slew": 1.6e6, "supply_current": 0.5e-3, "headroom_high": 0.02, "headroom_low": 0.02},
    "MCP6001": {"gbw": 1e6, "slew": 0.6e6, "supply_current": 0.1e-3, "headroom_high": 0.02, "headroom_low": 0.02},
    "TS912": {"gbw": 1.4e6, "slew": 1e6, "supply_current": 0.3e-3, "headroom_high": 0.02, "headroom_low": 0.02},
    "TS922": {"gbw": 4e6, "slew": 1.3e6, "supply_current": 1e-3, "headroom_high": 0.02, "headroom_low": 0.02,
              "current_limit": 80e-3},
}  # fmt: skip
ORDERS = {"EL2020": (2, 1, 5, 3, 4)}  # op-amps with the nodes in another order than + - V+ V- out
UNITS = {"LM358": "one of two", "LM324": "one of four", "TL072": "one of two", "TL074": "one of four", "TL082": "one of two",
         "TL084": "one of four", "NE5532": "one of two", "LM1458": "one of two", "RC4558": "one of two", "LF353": "one of two",
         "OPA2134": "one of two", "AD712": "one of two", "MCP6002": "one of two", "MCP6004": "one of four",
         "MCP602": "one of two", "LMV358": "one of two", "LMV324": "one of four", "TLV2372": "one of two",
         "TLV2462": "one of two", "AD822": "one of two", "OPA2340": "one of two", "TS912": "one of two",
         "TS922": "one of two", "MAX492": "one of two", "TLC2272": "one of two"}  # fmt: skip
LOGIC: dict[str, tuple[Callable[[str, logic.Family], logic.LogicPart], str]] = {
    "00": (lambda n, f: logic.gate(n, f, "nand"), "NAND gate, one of four"),
    "02": (lambda n, f: logic.gate(n, f, "nor"), "NOR gate, one of four"),
    "04": (lambda n, f: logic.gate(n, f, "inverter"), "Inverter, one of six"),
    "08": (lambda n, f: logic.gate(n, f, "and"), "AND gate, one of four"),
    "14": (lambda n, f: logic.gate(n, f, "inverter", True), "Inverter with Schmitt trigger, one of six"),
    "32": (lambda n, f: logic.gate(n, f, "or"), "OR gate, one of four"),
    "86": (lambda n, f: logic.gate(n, f, "xor"), "XOR gate, one of four"),
    "74": (lambda n, f: logic.flip_flop(n, f, True), "D flip-flop, one of two"),
    "90": (logic.decade_counter, "Decade counter"),
    "138": (logic.decoder, "3-to-8 decoder"),
    "244": (logic.line_driver, "Octal buffer with tri-state outputs"),
    "595": (logic.shift_register, "8-bit shift register with latch"),
    "4001": (lambda n, f: logic.gate(n, f, "nor"), "NOR gate, one of four"),
    "4011": (lambda n, f: logic.gate(n, f, "nand"), "NAND gate, one of four"),
    "4013": (lambda n, f: logic.flip_flop(n, f, False), "D flip-flop, one of two"),
    "4017": (logic.johnson_counter, "Decade counter with ten outputs"),
    "4040": (logic.binary_counter, "12-bit binary counter"),
    "4049": (lambda n, f: logic.gate(n, f, "inverter"), "Inverter, one of six"),
    "4066": (lambda n, f: logic.analog_switch(n), "Analog switch, one of four"),
    "4093": (lambda n, f: logic.gate(n, f, "nand", True), "NAND gate with Schmitt trigger, one of four"),
    "40106": (lambda n, f: logic.gate(n, f, "inverter", True), "Inverter with Schmitt trigger, one of six"),
}  # fmt: skip


# --------------------------------------------------------------------------- #
# The collection
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Found:
    """A definition in one of the files."""

    file: str
    start: int
    kind: str
    is_subcircuit: bool


def scan(cache: Path) -> dict[str, list[Found]]:
    """Index the collection by lower-case name; this takes minutes the first time."""
    if cache.is_file():
        stored = json.loads(cache.read_text("utf-8"))
        return {name: [Found(*item) for item in items] for name, items in stored.items()}
    pattern = re.compile(r"^[ \t]*\.(model|subckt)[ \t]+([^\s(]+)[ \t(]*(\w*)", re.IGNORECASE | re.MULTILINE)
    index: defaultdict[str, list[Found]] = defaultdict(list)
    for path in sorted((ROOT / "models").rglob("*")):
        if path.suffix.lower() not in SKIPPED and path.is_file():
            for match in pattern.finditer(content(path.relative_to(ROOT / "models").as_posix())):
                is_subcircuit = match.group(1).lower() == "subckt"
                index[match.group(2).lower()].append(
                    Found(path.relative_to(ROOT / "models").as_posix(), match.start(), match.group(3).lower(), is_subcircuit)
                )
    cache.write_text(json.dumps({k: [[f.file, f.start, f.kind, f.is_subcircuit] for f in v] for k, v in index.items()}), "utf-8")
    return index


@lru_cache(maxsize=400)
def content(file: str) -> str:
    """Return a file of the collection."""
    return decode_text((ROOT / "models" / file).read_bytes())


class Collection:
    """Finds definitions, with everything they need from the same file."""

    def __init__(self, index: dict[str, list[Found]]) -> None:
        self.index = index
        self._files: defaultdict[str, dict[str, Found]] = defaultdict(dict)
        for name, items in index.items():
            for item in items:
                self._files[item.file].setdefault(name, item)

    def text(self, found: Found, depth: int = 0, done: set[str] | None = None) -> str:
        """Return a definition without comments, or an empty string if it is broken."""
        done = set() if done is None else done
        lines = [line.rstrip() for line in content(found.file)[found.start : found.start + 300_000].split("\n")]
        kept = [lines[0].strip()]
        level = 1
        for line in lines[1:]:
            card = line.strip().lower()
            if not found.is_subcircuit:
                if card.startswith("+"):
                    kept.append(line.strip())
                elif card and card[0] != "*":
                    break
                continue
            level += card.startswith(".subckt") - card.startswith(".ends")
            if level == 0:
                break
            if card and card[0] != "*":
                kept.append(line.strip())
        if not found.is_subcircuit:
            return to_spice_ascii("\n".join(kept))
        if level:
            return ""
        kept.append(".ends")
        name = kept[0].split()[1].lower()
        inner = {line.split()[1].split("(")[0].lower() for line in kept[1:] if re.match(r"\.(model|subckt)\s+\S", line, re.I)}
        words = {word for line in kept[1:] for word in re.split(r"[\s=(){},]+", line.lower())}
        for word in sorted(words - inner - done - {name}):
            other = self._files[found.file].get(word)
            if other is not None and depth < 3 and not word.isdigit():
                done.add(word)
                kept.append(self.text(other, depth + 1, done))
        return to_spice_ascii("\n".join(line for line in kept if line))

    def candidates(self, name: str, kinds: tuple[str, ...]) -> Iterator[tuple[str, Found, str]]:
        """Yield the definitions that may be the part, the most trusted first."""
        key = name.lower()
        ending = re.compile(re.escape(key) + r"(_|-|/)?(b|c|a|ub|d|ph|my|p|n|on|nxp|plp)", re.IGNORECASE)
        names = [key, *(letter + key for letter in "qdjmx"), *sorted((n for n in self.index if ending.fullmatch(n)), key=_suffix)]
        seen: set[str] = set()
        for wanted in names:
            for found in sorted(self.index.get(wanted, ()), key=self._rank):
                if not found.is_subcircuit and found.kind not in kinds or found.kind == "ako":
                    continue
                text = self.text(found)
                same = re.sub(r"\s+", "", text.lower())
                if text and same not in seen:
                    seen.add(same)
                    yield wanted, found, text

    def _rank(self, found: Found) -> tuple[bool, int, int]:
        place = next((i for i, source in enumerate(SOURCES) if found.file.startswith(source)), len(SOURCES))
        count = 0 if found.is_subcircuit else self.text(found).count("=")
        return found.is_subcircuit, place, -count


def _suffix(name: str) -> tuple[int, int]:
    """Prefer the middle gain group."""
    return "bca".find(name[-1]) % 4, len(name)


# --------------------------------------------------------------------------- #
# The tests
# --------------------------------------------------------------------------- #


def simulate(lines: list[str], *commands: str) -> dict[str, float]:
    """Run a deck and return what it prints."""
    lines = [part for line in lines for part in line.split("\n")]
    deck = "\n".join(["test", *translate([*lines, ".control", *commands, ".endc"]).lines, ".end"])
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "test.cir"
        path.write_text(deck, "utf-8")
        try:
            result = subprocess.run([NGSPICE, "-b", path], capture_output=True, timeout=15, cwd=folder, check=False)
        except subprocess.TimeoutExpired:
            return {}
    text = result.stdout.decode("latin-1")
    pattern = r"(?m)^\s*([\w#()@\[\].-]+)\s*=\s*([-+]?[\d.]+(?:e[-+]?\d+)?)"
    return {match.group(1).lower(): float(match.group(2)) for match in re.finditer(pattern, text, re.IGNORECASE)}


def orders(text: str, name: str, pins: int) -> list[tuple[int, ...]]:
    """Return the possible orders of the pins of a subcircuit, the usual one first."""
    chosen = next(item for item in definitions(text) if item.name.lower() == name.lower())
    if not chosen.is_subcircuit:
        return [()]
    return list(itertools.permutations(range(1, pins + 1))) if len(chosen.ports) == pins else []


def element(letter: str, name: str, nodes: tuple[str, ...], order: tuple[int, ...]) -> str:
    """Return a line that connects a model."""
    if order:
        return " ".join(["X1", *(nodes[number - 1] for number in order), name])
    return " ".join([f"{letter}1", *nodes, name])


def test_bipolar(part: str, category: int, text: str, name: str, order: tuple[int, ...]) -> str:
    """Return what is wrong with a bipolar transistor, or an empty string."""
    is_pnp = _symbol(part, category) == "pnp"
    sign, is_big = "-" if is_pnp else "", category in (3, 4)
    base = "1m" if part in DARLINGTON else "5m" if is_big else "20u"
    got = simulate(
        [text, element("Q", name, ("c", "b", "0"), order), f"V1 c 0 {sign}5", f"I1 0 b {sign}{base}"],
        "op", "print i(v1) v(b)", f"alter v1 {sign}0.0", "alter i1 0", "op",
        f"alter v1 {'' if is_pnp else '-'}3", f"alter i1 0", "op", "let back=i(v1)", "print back",
    )  # fmt: skip
    if "i(v1)" not in got:
        return "does not run"
    if (got["i(v1)"] < 0) == is_pnp:
        return "wrong polarity"
    gain = abs(got["i(v1)"]) / {"1m": 1e-3, "5m": 5e-3, "20u": 20e-6}[base]
    voltage = abs(got["v(b)"])
    low, high = (300, 60_000) if part in DARLINGTON else (12, 250) if is_big else (50, 950) if category < 3 else (15, 300)
    if not low <= gain <= high:
        return f"gain {gain:.0f}"
    if not (0.8 if part in DARLINGTON else 0.38) <= voltage <= (2.2 if part in DARLINGTON else 1.05 if is_big else 0.96):
        return f"base voltage {voltage:.2f}"
    if not order and (ft := FT.get(part)) is not None:
        transit = re.search(r"\btf\s*=\s*([-+\d.e]+)\s*([a-z]*)", text, re.IGNORECASE)
        scale = {"p": 1e-12, "n": 1e-9, "f": 1e-15, "u": 1e-6}
        value = float(transit.group(1)) * scale.get(transit.group(2)[:1].lower(), 1) if transit else 0
        fastest = 1 / (2 * math.pi * value) / 1e6 if value else 0
        if not 0.6 * ft <= fastest <= 5 * ft:
            return f"too {'fast' if fastest > ft else 'slow'}: {fastest:.0f} MHz"
    return ""


def test_jfet(part: str, category: int, text: str, name: str, order: tuple[int, ...]) -> str:
    """Return what is wrong with a JFET."""
    is_p = _symbol(part, category) == "pjf"
    sign, back = ("-", "") if is_p else ("", "-")
    got = simulate([text, element("J", name, ("d", "g", "0"), order), f"V1 d 0 {sign}10", "V2 g 0 0"],
                   "op", "print i(v1) i(v2)", f"alter v2 {back}15", "op", "let off=i(v1)", "print off")  # fmt: skip
    if "i(v1)" not in got or "off" not in got:
        return "does not run"
    if (got["i(v1)"] < 0) == is_p:
        return "wrong polarity"
    if not 0.2e-3 <= abs(got["i(v1)"]) <= 0.3 or abs(got.get("i(v2)", 0)) > 1e-5:
        return f"IDSS {abs(got['i(v1)']) * 1e3:.2f} mA"
    return "does not turn off" if abs(got["off"]) > 1e-5 else ""


def test_mosfet(part: str, category: int, text: str, name: str, order: tuple[int, ...]) -> str:
    """Return what is wrong with a MOSFET: resistance, leakage, body diode or threshold."""
    is_p = category == 12
    sign, back = ("-", "") if is_p else ("", "-")
    nodes = ("d", "g", "0") if order or "vdmos" in text.lower() else ("d", "g", "0", "0")
    drive = 4.5 if part in LOGIC_LEVEL else 10
    got = simulate(
        [text, element("M", name, nodes, order), f"V1 d 0 {sign}0.05", f"V2 g 0 {sign}{drive}"],
        "op", "let on=i(v1)", "let gate=i(v2)", "print on gate", "alter v2 0", f"alter v1 {sign}10", "op", "let off=i(v1)",
        "print off", f"alter v1 {back}1.2", "op", "let body=i(v1)", "print body", f"alter v1 {sign}10",
        f"dc v2 0 {sign}6 {sign}0.02", f"meas dc vth when i(v1)={'1m' if is_p else '-1m'}",
    )  # fmt: skip
    if not {"on", "off", "body"} <= got.keys() or not got["on"]:
        return "does not run"
    if (got["on"] < 0) == is_p:
        return "wrong polarity"
    resistance = 0.05 / abs(got["on"])
    if not 0.15 * RDS[part] <= resistance <= 1.35 * RDS[part]:
        return f"on-resistance {resistance:.3g}"
    if abs(got["off"]) > 3e-4:
        return f"leaks {abs(got['off']):.1e} A"
    if abs(got["gate"]) > 1e-4:
        return "the gate conducts"
    if abs(got["body"]) < 0.02 or (got["body"] > 0) == is_p:
        return "no body diode"
    threshold = abs(got.get("vth", 0))
    low, high = (0.5, 1.7) if part in LOGIC_LEVEL else (0.9, 5)
    return "" if low <= threshold <= high else f"threshold {threshold:.2f} V"


def test_opamp(part: str, category: int, text: str, name: str, order: tuple[int, ...]) -> str:
    """Return what is wrong with an op-amp: offset, bandwidth or supply current."""
    supply = 2.5 if category == 14 else 15
    nodes = ("p", "m", "vp", "vn", "o")
    has_resistor = part == "EL2020"  # works with current feedback, and needs it
    circuit = [text, element("X", name, nodes, order), f"V1 vp 0 {supply}", f"V2 vn 0 -{supply}", "V3 p 0 dc 0.5 ac 1",
               f"R2 o m {'820' if has_resistor else '1m'}", "R1 o 0 10k"]  # fmt: skip
    got = simulate(circuit, "op", "print v(o) i(v1)", "ac dec 20 1k 1g", "meas ac bw when vdb(o)=-3 fall=1",
                   "let g=mag(v(o)/(v(p)-v(m)))", "meas ac gbw when g=1 fall=1", "meas ac g10k find g at=10k")  # fmt: skip
    if "v(o)" not in got:
        return "does not run"
    if abs(got["v(o)"] - 0.5) > 0.02:
        return f"output {got['v(o)']:.3f} V instead of 0.5 V"
    if abs(got.get("i(v1)", 0)) > 25e-3:
        return f"supply current {abs(got['i(v1)']) * 1e3:.0f} mA"
    width = got.get("bw", 0) / 1e6 if has_resistor else max(got.get("g10k", 0) * 0.01, 0)
    if part in ("AD817", "OP37", "OPA350"):  # open-loop gain does not fall at 10 kHz yet
        width = max(width, got.get("gbw", 0) / 1e6)
    return "" if 0.4 * GBW[part] <= width <= 2.6 * GBW[part] else f"bandwidth {width:.2f} MHz"


def test_diode(part: str, category: int, text: str, name: str, order: tuple[int, ...]) -> str:
    """Return what is wrong with a diode."""
    connection = element("D", name, ("a", "0"), order)
    if category == 20:
        c1, v1, c2, v2 = VARICAPS[part]
        got = simulate([text, connection, f"V1 a 0 dc -{v1} ac 1"], "ac lin 1 1meg 1meg", "let c=abs(imag(i(v1)))/6.2831853",
                       "print c", f"alter v1 -{v2}", "ac lin 1 1meg 1meg", "let e=abs(imag(i(v1)))/6.2831853", "print e")  # fmt: skip
        if "c" not in got or "e" not in got:
            return "does not run"
        first, second = got["c"] * 1e6, got["e"] * 1e6
        is_right = 0.75 * c1 <= first <= 1.3 * c1 and 0.7 * c2 <= second <= 1.4 * c2
        return "" if is_right else f"{first:.1f} pF at {v1} V and {second:.1f} pF at {v2} V"
    got = simulate([text, connection, "I1 0 a 1m"], "op", "let f=v(a)", "print f", "alter i1 -5m", "op", "let r=v(a)", "print r")
    if "f" not in got or "r" not in got:
        return "does not run"
    forward = got["f"]
    if category == 19:
        nominal = zener_voltage(part)
        test = 1.0 / nominal / 4 if part.startswith("1N") else 5e-3
        got = simulate([text, connection, f"I1 a 0 {test:.4g}"], "op", "let r=v(a)", "print r")
        voltage = -got.get("r", 0)
        return "" if abs(voltage / nominal - 1) <= 0.06 else f"{voltage:.2f} V"
    low, high = (0.1, 0.45) if category == 18 else (0.08, 0.45) if part in SCHOTTKY else (0.42, 0.72)
    return "" if low <= forward <= high else f"forward voltage {forward:.2f} V at 1 mA"


TESTS: dict[int, tuple[Callable[[str, int, str, str, tuple[int, ...]], str], tuple[str, ...], int]] = {
    **{n: (test_bipolar, ("npn",) if n % 2 else ("pnp",), 3) for n in range(1, 9)},
    9: (test_jfet, ("njf",), 3), 10: (test_jfet, ("pjf",), 3),
    11: (test_mosfet, ("nmos", "vdmos"), 3), 12: (test_mosfet, ("pmos", "vdmos"), 3),
    13: (test_opamp, (), 5), 14: (test_opamp, (), 5),
    **{n: (test_diode, ("d",), 2) for n in (17, 18, 19, 20)},
}  # fmt: skip


def zener_voltage(part: str) -> float:
    """Return the nominal voltage of a Zener diode."""
    known = {"1N4728A": 3.3, "1N4732A": 4.7, "1N4733A": 5.1, "1N4734A": 5.6, "1N4735A": 6.2, "1N4739A": 9.1, "1N4742A": 12.0,
             "1N4744A": 15.0, "1N4749A": 24.0, "1N4751A": 30.0}  # fmt: skip
    return known[part] if part in known else float(part[6:].replace("V", "."))


def _symbol(part: str, category: int) -> str:
    symbol = OPPOSITE.get(part, CATEGORIES[category][1])
    return "schottky" if part in SCHOTTKY else symbol


# --------------------------------------------------------------------------- #
# Making the library
# --------------------------------------------------------------------------- #


def made(part: str, category: int) -> str:
    """Make a model from figures, or return an empty string if there are none here."""
    kind = _symbol(part, category).upper()
    if part in BIPOLARS:
        return bipolar(part, kind, *BIPOLARS[part])
    if part in ("BF246A", "BF247A"):
        return jfet(part, "NJF", 50e-3, 4.5, 15e-12, 3.5e-12)
    if part in MOSFETS:
        vth, rds, at, volts, *caps = MOSFETS[part]
        return mosfet(part, kind, vth, rds, at, volts, *(c * 1e-12 for c in caps))
    if part in OPAMPS:
        return opamp(part, **OPAMPS[part])
    if part == "1N5408":
        return diode(part, 0.6, 1e-3, 0.95, 3, 1000, 50e-12, 5e-6)
    if part in GERMANIUM:
        vf, i_f, vf2, if2, volts = GERMANIUM[part]
        return diode(part, vf, i_f, vf2, if2, volts, 1e-12)
    if category == 19:
        voltage = zener_voltage(part)
        current = 1.0 / voltage / 4 if part.startswith("1N") else 5e-3
        return zener(part, voltage, current, ZENER_SLOPE.get(voltage, 0) if current == 5e-3 else 0)
    if part in VARICAPS:
        c1, v1, c2, v2 = VARICAPS[part]
        return varicap(part, c1 * 1e-12, v1, c2 * 1e-12, v2)
    return ""


def with_five_ports(text: str, name: str) -> str:
    """Hide the pins for compensation, with the usual capacitor between them."""
    chosen = next(item for item in definitions(text) if item.name.lower() == name.lower())
    if len(chosen.ports) != 7:
        return text
    capacitor = f"Ccomp 6 7 {'30p' if name.lower().startswith('lm301') else '22p'}\n"  # for a gain of one
    # In these files the first pins are +, -, V+, V- and out, and the last two are those.
    outer = f".subckt {name} inp inn vcc vee out\nX1 inp inn vcc vee out 6 7 {name}_CORE\n{capacitor}"
    core = re.sub(rf"(?i)^\.subckt\s+{re.escape(name)}", f".subckt {name}_CORE", text)
    return f"{outer}{core}\n.ends"


def renamed(text: str, old: str, new: str) -> str:
    """Give the main definition the name of the part."""
    pattern = rf"(?im)^(\.(?:model|subckt|ends)\s+){re.escape(old)}(?![^\s(])"
    return re.sub(pattern, lambda match: match.group(1) + new, text)


def build(collection: Collection, category: int, part: str) -> tuple[Part | None, list[str]]:
    """Find or make one part; also returns what was wrong with those before it."""
    title, _ = CATEGORIES[category]
    unit = UNITS.get(part, "")
    if category in (15, 16):
        family = logic.LS if part.startswith("74LS") else logic.HC if part.startswith("74HC") else logic.CD
        make, about = LOGIC[re.sub(r"^(74LS|74HC|CD)", "", part)]
        chip = make(part, family)
        note = "Made for OpenSimEDA. The supply pins must be connected."
        return Part(part, title, chip.text, chip.symbol, part, about, chip.order, chip.left, chip.right, note), []
    if part in SAME:
        original, problems = build(collection, category, SAME[part])
        if original is not None:
            text = renamed(original.text, SAME[part], part)
            note = f"The same chip as {SAME[part]}. {original.note}"
            return replace(original, name=part, model=part, text=text, note=note, description=unit), problems
    test, kinds, pins = TESTS[category]
    if part in OPPOSITE:
        kinds = (OPPOSITE[part],)
    problems = []
    for wanted, found, text in itertools.islice(collection.candidates(part, kinds), 8):
        name = text.split()[1].split("(")[0]
        if pins == 5:
            text = with_five_ports(text, name)
        text = self_contained(text, name)
        problem = "has another number of pins"
        try:
            tried = [ORDERS[part]] if part in ORDERS else orders(text, name, pins)[: 1 if pins == 5 else None]
            for order in tried:
                problem = test(part, category, text, name, order)
                if not problem:
                    note = f"From {found.file}" + (f", {wanted.upper()}" if wanted != part.lower() else "")
                    symbol = _symbol(part, category)
                    if part in OPPOSITE:
                        note += f". The real part is {'N-channel' if symbol == 'njf' else 'NPN'}."
                    text = renamed(text, name, part)
                    return Part(part, title, text, symbol, part, unit, order if order != tuple(range(1, pins + 1)) else (), note=note), problems
                if problem == "does not run":
                    break
        except (LibraryError, StopIteration) as exc:
            problem = str(exc)
        problems.append(f"{found.file}: {wanted}: {problem}")
    text = made(part, category)
    if not text:
        return None, problems
    note = "Approximate: made from typical figures of a data sheet."
    if part in OPPOSITE:
        note += f" The real part is {'N-channel' if _symbol(part, category) == 'njf' else 'NPN'}."
    name = text.split()[1].split("(")[0]
    problem = test(part, category, text, name, orders(text, name, pins)[0])
    if problem:
        problems.append(f"made here: {problem}")
        return None, problems
    return Part(part, title, text, _symbol(part, category), part, unit, note=note), problems


def wanted_parts() -> list[tuple[int, str]]:
    """Read the list that the user made."""
    category, found = 0, []
    for line in (ROOT / "modeller.txt").read_text("utf-8").splitlines():
        if match := re.match(r"(\d+)\. ", line):
            category = int(match.group(1))
        elif line.startswith("\u2022") and category and "Ofte" not in line:
            names = re.split(r",\s*(?![^()]*\))", line.split(":", 1)[-1].lstrip("\u2022 "))
            found += [(category, re.sub(r"\s*\(.*?\)", "", name).strip()) for name in names if name.strip()]
    return found


def main() -> int:
    """Build everything and report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=Path(tempfile.gettempdir()) / "opensimeda-models.json")
    parser.add_argument("--only", default="", help="names of parts to try, separated by commas; nothing is written")
    options = parser.parse_args()
    collection = Collection(scan(options.index))
    wanted = [item for item in wanted_parts() if not options.only or item[1] in options.only.split(",")]
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda item: build(collection, *item), wanted))
    files: defaultdict[int, list[Part]] = defaultdict(list)
    made_here = 0
    for (category, name), (part, problems) in zip(wanted, results):
        if part is None or options.only or part.note.startswith("Approximate"):
            print(f"{category} {name}: {part.note if part else 'MISSING'}")
            print("\n".join(f"    {problem}" for problem in problems))
        if part is not None:
            made_here += "Approximate" in part.note
            if all(part.name != other.name for parts in files.values() for other in parts):  # some are listed twice
                files[category].append(part)
    count = sum(map(len, files.values()))
    print(f"{count} parts, {made_here} of them made from figures, {sum(part is None for part, _ in results)} missing")
    if not options.only:
        for category, parts in files.items():
            title = CATEGORIES[category][0]
            path = ROOT / "library" / f"{category:02} {title.lower().replace('/', '-')}.lib"
            head = f"* {title}. Made by tools/build_library.py; changes are lost when it is run again.\n\n"
            path.write_text(head + "\n".join(f"{part.header()}\n{part.text}\n" for part in parts), "utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())