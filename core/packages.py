"""Which package a part comes in, and which of its legs belongs to which pin of the symbol.

SPICE numbers the pins of a transistor collector, base, emitter; the legs of the
real part are numbered otherwise, and differently from one type to the next. A
mistake here makes a board that does not work, so only types whose numbering is
known are listed. For all others the user has to look in the data sheet.

Footprints have the names of the libraries that come with KiCad.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.models import Component

_THT, _SMD = "Package_TO_SOT_THT:", "Package_TO_SOT_SMD:"
TO92, TO18, TO126 = f"{_THT}TO-92_Inline", f"{_THT}TO-18-3", f"{_THT}TO-126-3_Vertical"
TO220, TO3, SOT23 = f"{_THT}TO-220-3_Vertical", f"{_THT}TO-3", f"{_SMD}SOT-23"
DO35, DO41 = "Diode_THT:D_DO-35_SOD27_P7.62mm_Horizontal", "Diode_THT:D_DO-41_SOD81_P10.16mm_Horizontal"
DO201 = "Diode_THT:D_DO-201AD_P15.24mm_Horizontal"


def _dip(legs: int) -> str:
    return f"Package_DIP:DIP-{legs}_W7.62mm"


@dataclass(frozen=True)
class Package:
    """What a part looks like on a board.

    Attributes:
        footprint: Its name in KiCad's libraries.
        units: For each unit in the package, the legs in the order of the
            pins of the symbol. Most parts have one unit.
    """

    footprint: str
    units: tuple[tuple[str, ...], ...]


def _one(footprint: str, legs: str) -> Package:
    return Package(footprint, (tuple(legs.split()),))


def _gates(footprint: str, supply: str, *units: str) -> Package:
    return Package(footprint, tuple((*unit.split(), *supply.split()) for unit in units))


_SINGLE_AMPLIFIER = _one(_dip(8), "3 2 7 4 6")
_DUAL_AMPLIFIER = Package(_dip(8), (("3", "2", "8", "4", "1"), ("5", "6", "8", "4", "7")))
_QUAD_AMPLIFIER = Package(
    _dip(14), tuple(tuple(unit.split()) for unit in ("3 2 4 11 1", "5 6 4 11 7", "10 9 4 11 8", "12 13 4 11 14"))
)
_INVERTERS = _gates(_dip(14), "14 7", "1 2", "3 4", "5 6", "9 8", "11 10", "13 12")
_TTL_GATES = _gates(_dip(14), "14 7", "1 2 3", "4 5 6", "9 10 8", "12 13 11")
_CMOS_GATES = _gates(_dip(14), "14 7", "1 2 3", "5 6 4", "8 9 10", "12 13 11")

# The order is that of the symbols: C B E, D G S, A K, and + - V+ V- OUT.
_TABLE: tuple[tuple[str, Package], ...] = (
    ("BC546 BC547 BC548 BC549 BC550 BC237 BC337 BC556 BC557 BC558 BC559 BC560 BC307 BC327", _one(TO92, "1 2 3")),
    ("2N3904 2N3906 PN2222A PN2907A MPS2222A MPS2907A 2N4401 2N4403", _one(TO92, "3 2 1")),
    ("2SC1815 2SA1015", _one(TO92, "2 3 1")),
    ("BF199", _one(TO92, "1 3 2")),
    ("BC107 BC108 BC109 2N2222 2N2222A 2N2907 2N2907A", _one(TO18, "3 2 1")),
    ("BC846 BC847 BC856 BC857 MMBT3904 MMBT3906 BFT92", _one(SOT23, "3 1 2")),
    ("BD135 BD136 BD137 BD138 BD139 BD140 BD237 BD238", _one(TO126, "2 3 1")),
    ("TIP31C TIP32C TIP41C TIP42C TIP120 TIP121 TIP122 TIP125 TIP126 TIP127 MJE13005 MJE13007", _one(TO220, "2 1 3")),
    ("2N3055 MJ2955", _one(TO3, "3 1 2")),
    ("BF245A BF245B BF245C", _one(TO92, "3 1 2")),
    ("2N7000", _one(TO92, "3 2 1")),
    ("BS170 BS250", _one(TO92, "1 2 3")),
    ("2N7002 BSS138 BSS84 IRLML2502 IRLML6401 IRLML6402", _one(SOT23, "3 1 2")),
    ("IRF510 IRF520 IRF530 IRF540N IRF640 IRF740 IRF840 IRFZ44N IRLZ44N IRL540N IRF9510 IRF9520 IRF9530 IRF9540N IRF9640 "
     "IRF4905 FQP27P06", _one(TO220, "2 1 3")),
    ("1N4148 1N914 1N4448 BAV21 1N5711", _one(DO35, "2 1")),
    ("BZX55C2V7 BZX55C3V3 BZX55C3V9 BZX55C4V7 BZX55C5V1 BZX55C5V6 BZX55C6V2 BZX55C6V8 BZX55C7V5 BZX55C8V2 BZX55C9V1 BZX55C10 "
     "BZX55C12 BZX55C15 BZX55C18 BZX55C24", _one(DO35, "2 1")),
    ("1N4001 1N4002 1N4004 1N4007 1N4937 1N5817 1N5819 UF4007", _one(DO41, "2 1")),
    ("1N4728A 1N4732A 1N4733A 1N4734A 1N4735A 1N4739A 1N4742A 1N4744A 1N4749A 1N4751A", _one(DO41, "2 1")),
    ("1N5401 1N5404 1N5408 1N5822", _one(DO201, "2 1")),
    ("SS14", _one("Diode_SMD:D_SMA", "2 1")),
    ("LM741 NE5534 OP07 TL071 TL081 LF351 LF356 OPA134 LM318 AD817 TLV2371 OPA340", _SINGLE_AMPLIFIER),
    ("LM358 NE5532 RC4558 TL072 TL082 OPA2134 MCP6002 MCP602 LMV358 TLV2372 OPA2340 TS912", _DUAL_AMPLIFIER),
    ("LM324 TL074 TL084 MCP6004 LMV324", _QUAD_AMPLIFIER),
    ("74LS00 74HC00 74LS08 74LS32 74LS86", _TTL_GATES),
    ("74LS02", _gates(_dip(14), "14 7", "2 3 1", "5 6 4", "8 9 10", "11 12 13")),
    ("74LS04 74HC04 74LS14 74HC14 CD40106", _INVERTERS),
    ("CD4001 CD4011 CD4093", _CMOS_GATES),
    ("74LS74 74HC74", _gates(_dip(14), "14 7", "2 3 4 1 5 6", "12 11 10 13 9 8")),
    ("74LS138", _one(_dip(16), "1 2 3 6 4 5 15 14 13 12 11 10 9 7 16 8")),
    ("74LS244", _one(_dip(20), "1 2 4 6 8 19 11 13 15 17 18 16 14 12 9 7 5 3 20 10")),
    ("74LS595 74HC595", _one(_dip(16), "14 11 10 12 13 15 1 2 3 4 5 6 7 9 16 8")),
)  # fmt: skip
PACKAGES = {name: package for names, package in _TABLE for name in names.split()}

_BY_SYMBOL = {
    "resistor": _one("Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal", "1 2"),
    "capacitor": _one("Capacitor_THT:C_Disc_D5.0mm_W2.5mm_P5.00mm", "1 2"),
    "inductor": _one("Inductor_THT:L_Axial_L5.3mm_D2.2mm_P10.16mm_Horizontal_Vishay_IM-1", "1 2"),
    "led": _one("LED_THT:LED_D5.0mm", "2 1"),
    "potentiometer": _one("Potentiometer_THT:Potentiometer_Bourns_3296W_Vertical", "1 3 2"),
    "fuse": _one("Fuse:Fuseholder_Cylinder-5x20mm_Schurter_0031_8201_Horizontal_Open", "1 2"),
    "button": _one("Button_Switch_THT:SW_PUSH_6mm", "1 2"),
}
_BY_LETTER = {"R": "resistor", "C": "capacitor", "L": "inductor"}
_UNPOLARIZED = frozenset({"resistor", "capacitor", "inductor", "fuse", "button", "switch"})


def _kind(part: Component) -> str:
    """Return the symbol, also of a part from another program that has its own drawing."""
    letter = part.symbol.prefix.upper()
    return _BY_LETTER[letter] if letter in _BY_LETTER and len(part.symbol.pins) == 2 else part.symbol.name


def can_be_turned(part: Component) -> bool:
    """Tell whether the two legs can be swapped, so that any numbering is right."""
    return _kind(part) in _UNPOLARIZED and len(part.symbol.pins) == 2


def package_of(part: Component) -> Package | None:
    """Return the usual package of a part, or None if it is not known."""
    name = (part.value.split() or [""])[0].upper()
    if (found := PACKAGES.get(name)) is not None and all(len(unit) == len(part.symbol.pins) for unit in found.units):
        return found
    return _BY_SYMBOL.get(_kind(part))
