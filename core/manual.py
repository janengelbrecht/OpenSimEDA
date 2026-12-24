"""The manual: a page for each directive, part and instrument, and for each task.

It is part of the program, so it works without a network. The pages are written
in Markdown. Links beginning with ``page:`` lead to other pages.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache

from core.advisor import TOPICS
from core.models import Component, SymbolKind
from core.symbols import BUILTIN_SYMBOLS


@dataclass(frozen=True)
class Page:
    """One page.

    Attributes:
        key: By which links and F1 find it: a directive, ``part:`` and the name
            of a symbol, ``topic:`` and a mistake, or a word.
        title: Its heading.
        chapter: Where it is in the table of contents.
        text: What it says, in Markdown.
        example: A netlist that can be opened with a click.
        traces: What to plot when the example has run.
    """

    key: str
    title: str
    chapter: str
    text: str
    example: str = ""
    traces: tuple[str, ...] = ()


START, DIRECTIVES, PARTS, INSTRUMENTS, MISTAKES = "How to", "Directives", "Parts", "Instruments", "Mistakes and messages"
CHAPTERS = (START, DIRECTIVES, PARTS, INSTRUMENTS, MISTAKES)

_FILTER = "V1 in 0 DC 0 AC 1 SINE(0 1 1k)\nR1 in out 1k\nC1 out 0 159.155n\n"

_GUIDES: tuple[tuple[str, str, str], ...] = (
    ("start", "First steps", """
1. Pick a part in the library, or press **R**, **C**, **L**, **D** or **V**, and click on the sheet to place it. Space turns it.
2. Press **W** and draw wires from pin to pin.
3. Every circuit needs a **ground**: press **G**. All voltages are measured from it.
4. Double-click a value to change it, for example `4.7k` or `SINE(0 1 1k)`.
5. Press **F4** to choose [what to simulate](page:analyses), and **F5** to run it.
6. Click a wire to see its voltage in the graph, or a part to see its current.

Under *File > Open Example* there are finished circuits. Press **F1** with the mouse over anything to read about it.
"""),
    ("values", "Writing values", """
| Suffix | Means | | Suffix | Means |
|---|---|---|---|---|
| `T` | 10^12 | | `m` | 10^-3 |
| `G` | 10^9 | | `u` | 10^-6 |
| `Meg` | 10^6 | | `n` | 10^-9 |
| `k` | 10^3 | | `p` | 10^-12 |
| | | | `f` | 10^-15 |

Upper and lower case are the same, so there are two traps: `1M` is one **milli**ohm (write `1Meg`), and `1F` is one **femto**farad (write `1`).
The decimal sign is always a point. `4k7` is read as `4.7k` for resistors, capacitors, inductors and sources; anywhere else, write `4.7k`.

An expression goes in braces: `{2*R}`. See [.param](page:.param).

Values of sources: `DC 5`, `AC 1`, `SINE(offset amplitude frequency)`, `PULSE(low high delay rise fall width period)`, `PWL(t1 v1 t2 v2 ...)`,
`EXP(...)`, `SFFM(...)`, and `wavefile="sound.wav" chan=0`. They can be combined: `DC 0 AC 1 SINE(0 1 1k)`.
"""),
    ("drawing", "Drawing", """
| Key | | Key | |
|---|---|---|---|
| **W** | wire | **Ctrl+R** | turn |
| **B** | bus | **E** | mirror |
| **N** | name a net | **M** | move without the wires |
| **T** | text or directive | **F2** | change the value |
| **G** | ground | **H** | highlight a net |
| **F** | show all | **Z** | zoom to an area |

Wires follow when parts are moved, and find a way around other parts. Hold **Ctrl** for a slanted wire, and **Alt** while dragging to tear a part loose.
Two nets with the same name are connected. A name that starts with `$G_` reaches all sheets.
All keys can be changed in *Edit > Keyboard Shortcuts*.
"""),
    ("analyses", "Choosing an analysis", """
Press **F4**, or press **T** and write one of these on the sheet:

| You want | Use |
|---|---|
| voltages against time | [.tran](page:.tran) |
| gain against frequency | [.ac](page:.ac), or [.fra](page:.fra) for circuits that switch |
| a characteristic curve | [.dc](page:.dc) |
| the voltages at rest | [.op](page:.op) |
| noise | [.noise](page:.noise) |
| the same for other values | [.step](page:.step), [.mc](page:.mc), [.wc](page:.wc) |
| one figure from a curve | [.meas](page:.meas) |

**F6** runs without end, so that switches, knobs and [instruments](page:instruments) can be used while the circuit works.
"""),
    ("graph", "The graph", """
Click a wire or a part, or write an expression such as `V(out)*I(R1)`, `db(V(out)/V(in))`, `ph(V(out))`, `avg(V(out))` or `d(V(out))`.

**C** shows two cursors, **Z** zooms to an area, and **F** shows everything. FFT and distortion are in the field above the graph.
Right-click for pictures and tables. Graphs and drawings can be copied with *Edit > Copy Picture*.
"""),
    ("instruments", "Instruments", """
Place one from *Instruments* in the library, connect it, and double-click it to open its front panel. Most show signals while the circuit runs:
press **F6**. A probe can be dragged from the panel to any wire, instead of drawing one.

Instruments work on the top-level sheet only.
"""),
    ("models", "Models of real parts", """
The library has 371 common parts. To use another one, drag its `.lib`, `.mod` or `.sub` file onto the sheet, or paste the text of the model in
*SPICE model* among the properties of a part. The model is saved with the drawing.

*Models > Make Model* makes one from figures of a data sheet. Your own parts are kept in a folder of their own, which updates leave alone.
Models from other programs are translated; what cannot be translated is mentioned in the log. Encrypted models cannot be used.
"""),
    ("blocks", "Sheets, blocks and locks", """
*Sheet > New Sheet* makes a sheet for a part of the circuit. Give it ports: labels (**N**) of the type input, output or both.
Then place it with *Place > Sheet Block* as often as you like. Double-click a block to open its sheet.

**Locked blocks.** *Sheet > Lock Block* hides the contents of the selected block behind a password. Others can connect, simulate and measure on
it, but not see the drawing, the netlist or the inner signals. *Unlock Block* brings it back.

The drawing is encrypted with your password. **If you forget it, the drawing is gone**, so keep a copy. The simulator needs the netlist
without a password, so an expert who studies this open program can dig that out. Use locks for exercises, not for trade secrets.
"""),
    ("production", "Parts lists and circuit boards", """
*File > Parts and Board* lists what has to be bought. Equal parts are put together, and sources, probes and instruments are left out.
Fill in footprint, manufacturer and part number there. **Suggest** fills in common packages.

**Legs.** SPICE numbers the pins of a transistor collector, base, emitter; the real part does not. *Legs* has the number on the package for each
pin, in the order that is shown. For parts that the program knows, *Suggest* fills them in. For all others look in the data sheet: a mistake
here gives a board that does not work. Parts with the same name under *Chip* are units of one package.

The list can be saved for Excel (`.xlsx`) or as `.csv`, and the netlist for KiCad, Altium (Protel), OrCAD, PADS and Eagle.
"""),
    ("saving", "Saving and backups", """
Each minute a backup is made of what has not been saved. If the program or the computer stops, it is offered the next time you start.
A backup is deleted when you save, or close the program yourself.

*File > Export* writes the circuit for LTspice, QSPICE, KiCad, Qucs-S and Micro-Cap, and pictures as SVG, PDF, PNG and BMP. Pictures are always
drawn on white, to save ink. *Help > Pack Error Report* collects what is needed to find a mistake in the program.
"""),
    ("scripts", "Python", """
The *Python* panel runs scripts that change values, simulate and read results:

```
circuit["R1"].value = "2.2k"
results = circuit.run(".ac dec 50 10 100k")
print(results.measure("MAX db(V(out))"))
```

*Simulate > Find Component Values* searches for values that meet a goal. Other programs can take control through *Allow Programs to Connect*.
"""),
    ("code", "Code blocks", """
*Place > Code Block* makes a part whose behaviour is written in Python, C, C++, Verilog or Verilog-A. C and C++ need a compiler, and Verilog-A
needs OpenVAF. Code in a file from someone else only runs after you have allowed it: it can do anything that you can.
"""),
)  # fmt: skip

_CARDS: tuple[tuple[str, str, str, str, str], ...] = (
    (".tran", "Voltages and currents against time", """
`.tran <step> <stop> [<start> [<largest step>]] [uic]`

The simulator chooses its own steps; `<step>` is only a hint. If a curve looks angular, give a largest step. `uic` skips the operating point and
starts from the values of [.ic](page:.ic). `.tran 10m` is short for a run of 10 ms.
""", _FILTER + ".tran 5u 5m", "V(in) V(out)"),
    (".ac", "Gain and phase against frequency", """
`.ac dec|oct|lin <points> <from> <to>`

One source must have an AC value, such as `AC 1`; with 1, the output is the gain. The circuit is treated as linear around its operating
point, so nothing clips. For circuits that switch, use [.fra](page:.fra).
""", _FILTER + ".ac dec 50 10 100k", "V(out)"),
    (".dc", "A quantity against a voltage or current", """
`.dc <source> <from> <to> <step> [<second source> <from> <to> <step>]`

Moves a source, or `temp` or a resistor, in steps. With a second one there is a curve for each of its values.
""", "V1 c 0 DC 0\nI1 0 b DC 0\nQ1 c b 0 QN\n.model QN NPN(IS=1e-14 BF=200 VAF=100)\n.dc V1 0 5 0.05 I1 10u 50u 10u", "-I(V1)"),
    (".op", "Voltages and currents at rest", """
`.op`

The values are written on the sheet; **O** shows and hides them, and they follow every change of the circuit. It is also the start of `.ac`, `.noise` and `.tran`.
""", "V1 in 0 DC 10\nR1 in out 1k\nR2 out 0 3k\n.op", ""),
    (".noise", "Noise against frequency", """
`.noise V(<out>) <source> dec|oct|lin <points> <from> <to>`

`onoise` is the noise at the output and `inoise` the same seen from the input, per root hertz. The totals are written to the log.
""", "V1 in 0 DC 0 AC 1\nR1 in out 100k\nC1 out 0 1n\n.noise V(out) V1 dec 20 10 1Meg", "onoise_spectrum"),
    (".step", "Repeat for other values", """
`.step param <name> <from> <to> <step>`  
`.step param <name> list <value> <value> ...`  
`.step <part> <from> <to> <step>`, `.step temp ...`, and `dec` or `oct` for even steps on a logarithmic scale

There is a curve for each value, and a table of the [measurements](page:.meas). The runs share the cores of the processor.
""", "V1 in 0 AC 1\nR1 in out {R}\nC1 out 0 100n\n.param R=1k\n.step param R list 500 1k 2k 4k\n.ac dec 50 10 100k", "V(out)"),
    (".param", "Names for values", """
`.param <name>=<value> [<name>=<expression> ...]`

Use the name in braces: a resistor of `{R}` or `{2*R}`.
""", "V1 in 0 DC 10\nR1 in out {R}\nR2 out 0 {3*R}\n.param R=1k\n.op", ""),
    (".meas", "One figure from a curve", """
`.meas tran|ac|dc|noise <name> MAX|MIN|PP|AVG|RMS|INTEG <expression> [FROM=<a>] [TO=<b>]`  
`.meas ... <name> FIND <expression> AT=<x>`  
`.meas ... <name> WHEN <expression>=<value> [RISE|FALL|CROSS=<number>|LAST]`  
`.meas ... <name> TRIG <expression> VAL=<v> RISE=1 TARG <expression> VAL=<v> FALL=1`  
`.meas ... <name> PARAM <expression with other measurements>`

The figures are in the log, and with [.step](page:.step) in a graph.
""", _FILTER + ".ac dec 50 10 100k\n.meas ac corner WHEN vdb(out)=-3.0103\n.meas ac peak MAX vdb(out)", "V(out)"),
    (".mc", "Chance: Monte Carlo", """
`.mc <runs> [gauss|uniform]`

Repeats the analyses while all parts that have a *Tolerance* among their properties vary by chance. This directive is our own.
""", "V1 in 0 DC 10\nR1 in out 1k tol=5%\nR2 out 0 1k\n.mc 50\n.op\n.meas op level FIND V(out) AT=0", ""),
    (".wc", "The worst case", """
`.wc [<quantity>]`

Finds the largest and smallest value of a quantity, such as `V(out)`, within the *Tolerance* of all parts. Without a quantity, all corners are
simulated. This directive is our own.
""", "V1 in 0 DC 10\nR1 in out 1k tol=5%\nR2 out 0 1k tol=5%\n.wc V(out)\n.op", ""),
    (".four", "Harmonics and distortion", """
`.four <frequency> [<harmonics>] V(<net>)`

Works on the last period of a [.tran](page:.tran). The result is in the log. The graph has an FFT as well.
""", "V1 in 0 SINE(0 5 1k)\nR1 in out 1k\nD1 out 0 DX\n.model DX D(IS=1e-14)\n.tran 1u 10m 0 1u\n.four 1k 9 V(out)", "V(out)"),
    (".fra", "Frequency response in time", """
`.fra Tstop=<time to settle> [Tstart=...] [dTmax=...]`

For circuits that switch, where [.ac](page:.ac) does not work. Place a [frequency response analyser](page:part:fra) where the loop is to be broken.
Small sines are added, one at a time. The crossover frequency and the phase margin are in the log. Far below the crossover frequency, the gain of
a switching circuit can be several dB wrong; raise `pp` on the analyser to improve it.
""", "", ""),
    (".tf", "Gain and resistances for direct current", """
`.tf V(<out>) <source>`

Gives the gain, and the input and output resistance, for small changes around the operating point.
""", "V1 in 0 DC 10\nR1 in out 1k\nR2 out 0 3k\n.tf V(out) V1", ""),
    (".sens", "Which part matters most", """
`.sens V(<out>)`

Tells in the log how much the voltage at rest changes when each value changes by one percent.
""", "V1 in 0 DC 10\nR1 in out 1k\nR2 out 0 3k\n.sens V(out)", ""),
    (".pz", "Poles and zeros", """
`.pz <in+> <in-> <out+> <out-> vol|cur pol|zer|pz`

Poles in the right half of the plane mean that the circuit is not stable. Only for circuits without transmission lines.
""", _FILTER + ".pz in 0 out 0 vol pz", ""),
    (".wave", "Write a sound file", """
`.wave <file.wav> <bits> <samples per second> V(<net>) [V(<net>)]`

Needs a [.tran](page:.tran). Full scale is 1 V. The file is put next to the project, and a file that is not from this program is never replaced.
""", "", ""),
    (".ic", "Start from given voltages", """
`.ic V(<net>)=<value> ...`

Holds the nets at these voltages while the operating point is found, and then lets go. It gets oscillators going.
""", "R1 a 0 1k\nC1 a 0 1u\n.ic V(a)=5\n.tran 10u 5m", "V(a)"),
    (".nodeset", "A hint for the operating point", """
`.nodeset V(<net>)=<value> ...`

Where to begin looking. Unlike [.ic](page:.ic) it does not force anything, so it helps circuits with more than one state at rest.
""", "", ""),
    (".model", "The data of a semiconductor", """
`.model <name> D|NPN|PNP|NMOS|PMOS|NJF|PJF|VDMOS|SW|... (<parameter>=<value> ...)`

Use the name as the value of the part. It can also be pasted as the *SPICE model* of a part. See [models](page:models).
""", "V1 a 0 DC 0\nD1 a 0 DX\n.model DX D(IS=1e-14 N=1 RS=0.1)\n.dc V1 0 0.8 0.01", "I(D1)"),
    (".subckt", "A circuit as a part", """
`.subckt <name> <node> <node> ... [<parameter>=<default> ...]`, lines, and `.ends`

A sheet of its own does the same with a drawing: see [blocks](page:blocks).
""", "V1 in 0 SINE(0 1 1k)\nX1 in out half\nR3 out 0 1Meg\n.subckt half a b\nR1 a b 1k\nR2 b 0 1k\n.ends\n.tran 5u 3m", "V(in) V(out)"),
    (".include", "Use a file with models", """
`.include <file>`

The file is looked for next to the project. A model that is dragged onto the sheet instead is saved with the drawing, and cannot get lost.
""", "", ""),
    (".lib", "Use a file with models", """
`.lib <file> [<section>]`

Like [.include](page:.include), but can pick one section of the file.
""", "", ""),
    (".func", "A function of your own", """
`.func <name>(<argument>, ...) {<expression>}`
""", "V1 in 0 DC 3\nB1 out 0 V=square(V(in))\nR1 out 0 1k\n.func square(x) {x*x}\n.op", ""),
    (".global", "Nets that reach all sheets", """
`.global <net> ...`

A label that starts with `$G_` does the same.
""", "", ""),
    (".temp", "The temperature", """
`.temp <degrees Celsius>`

27 if nothing else is said. Several temperatures give a run for each. See also [.step](page:.step) with `temp`.
""", "V1 a 0 DC 0\nD1 a 0 DX\n.model DX D(IS=1e-14)\n.dc V1 0 0.8 0.01\n.step temp list -20 27 85", "I(D1)"),
    (".save", "Keep only some signals", """
`.save V(<net>) I(<part>) ...`

Saves memory and time in long simulations. Signals that a [.meas](page:.meas) needs are kept as well.
""", _FILTER + ".tran 5u 5m\n.save V(out)", "V(out)"),
    (".options", "Settings of the simulator", """
`.options <name>=<value> ...`

| Setting | Usual | |
|---|---|---|
| `reltol` | 0.001 | relative accuracy; smaller is slower |
| `abstol` | 1p | smallest current that matters |
| `vntol` | 1u | smallest voltage that matters |
| `method` | trap | `gear` calms ringing from step to step |
| `gmin` | 1p | conductance across junctions |
| `rshunt`, `cshunt` | none | from each net to ground; helps against floating nets |
""", "", ""),
    (".ends", "The end of a subcircuit", "Ends a [.subckt](page:.subckt).", "", ""),
)  # fmt: skip

_SAME = {".measure": ".meas", ".inc": ".include", ".option": ".options", ".params": ".param", ".end": ".ends", ".fourier": ".four"}

# More than what the description of the symbol says.
_ABOUT: Mapping[str, str] = {
    "ground": "Node 0, from which all voltages are measured. Every circuit needs one.",
    "resistor": "The value is in ohms: `4.7k`, `1Meg`, or `{R}`. Parameters: `tc1`, `tc2`. A *Tolerance* is used by [.mc](page:.mc) and [.wc](page:.wc).",
    "capacitor": "The value is in farads: `100n`. Parameters: `ic` for the voltage at the start (with `uic`), and `Rser` for the losses.",
    "inductor": "The value is in henries: `10m`. Parameters: `ic` and `Rser`. Couple two with the directive `K1 L1 L2 0.98` to make a transformer.",
    "diode": "The value is the name of a [.model](page:.model).",
    "npn": "The value is the name of a [.model](page:.model). The pins are collector, base, emitter.",
    "nmos": "The value is the name of a [.model](page:.model). The bulk is connected to the source.",
    "voltage": "See [writing values](page:values) for the forms it can have. An AC analysis needs `AC 1`.",
    "bvoltage": "The value is a formula: `V=V(a)*V(b)`. Functions such as `sin`, `exp`, `if` and `limit`, and `time`, can be used.",
    "bcurrent": "The value is a formula: `I=V(a)/1k`.",
    "opamp": "A simple model with a gain-bandwidth product of 1 MHz. The library has models of real ones.",
    "fuse": "The value is the current it can bear. It blows if there is more, and is whole again at the next start.",
    "led": "The value sets the colour. It shines on the sheet while the circuit runs.",
    "fra": "Placed in a feedback loop, *OUT* at the output of what drives it and *IN* where the signal goes. Used by [.fra](page:.fra). "
           "Parameters: `fstart`, `fend`, `dec` (points per decade) and `pp` (size of the added signal). They must be numbers.",
    "iv_analyzer": "Tests a diode or transistor on its own, whatever else is on the sheet. Connect a diode to 1 and 2, a transistor to all three.",
    "network_analyzer": "Measures S-parameters with 50 ohms at both ports. They are shown in decibels, on a Smith chart or on a polar one. "
                        "Direct current is blocked, so the operating point is not disturbed.",
    "logic_converter": "Turns a circuit into a truth table, a table into the simplest expression, and an expression into gates. Up to eight inputs, "
                       "one output, and no memory such as flip-flops.",
    "wattmeter": "*V+* and *V-* go across the load, *I+* and *I-* in series with it.",
    "logic_analyzer": "Digital outputs of the simulator reach 3.3 V, so choose CMOS 3.3 V to see them right.",
}  # fmt: skip
_ABOUT_SAME = {"pnp": "npn", "pmos": "nmos", "schottky": "diode", "zener": "diode", "varicap": "diode", "njf": "diode", "pjf": "diode",
               "fra_impedance": "fra", "logic_analyzer16": "logic_analyzer"}  # fmt: skip


def _part_page(name: str) -> Page:
    symbol = BUILTIN_SYMBOLS[name]
    text = _ABOUT.get(name) or _ABOUT.get(_ABOUT_SAME.get(name, ""), "")
    title = symbol.description.partition(";")[0].partition(":")[0]
    lines = [symbol.description + ".", "", text, ""]
    if len(symbol.pins) > 1:
        lines += ["**Pins**, in the order of the netlist: " + ", ".join(f"`{pin.name}`" for pin in symbol.ordered_pins), ""]
    if symbol.default_params:
        lines += ["**Parameters:** " + ", ".join(f"`{key}` ({value or 'none'})" for key, value in symbol.default_params.items()), ""]
    is_instrument = symbol.kind is SymbolKind.INSTRUMENT or symbol.category == INSTRUMENTS
    if is_instrument:
        lines.append("See [instruments](page:instruments) for how to open it.")
    return Page(f"part:{name}", title, INSTRUMENTS if is_instrument else PARTS, "\n".join(lines))


@lru_cache(maxsize=1)
def pages() -> Mapping[str, Page]:
    """Return all pages by their keys, in the order of the table of contents."""
    found = [Page(key, title, START, text.strip()) for key, title, text in _GUIDES]
    found += [
        Page(card, f"{card} \u2013 {title}", DIRECTIVES, text.strip(), example, tuple(traces.split())) for card, title, text, example, traces in _CARDS
    ]
    found += [_part_page(name) for name in BUILTIN_SYMBOLS]
    for key, topic in TOPICS.items():
        remedies = "\n".join(f"- {item}" for item in topic.remedies)
        found.append(Page(f"topic:{key}", topic.title, MISTAKES, f"{topic.cause}\n\n**What to do**\n\n{remedies}"))
    return {page.key: page for page in found}


def page_of_text(text: str) -> str:
    """Return the page about the directive in a line; the one about values if there is none."""
    match = re.match(r"\s*(\.\w+)", text)
    card = match.group(1).lower() if match is not None else ""
    card = _SAME.get(card, card)
    return card if card in pages() else "analyses" if card else "values"


def page_of_part(part: Component, family: str = "") -> str:
    """Return the page about a placed part."""
    if part.symbol.kind is SymbolKind.BLOCK or part.symbol.behavior == "locked":
        return "blocks"
    if part.symbol.behavior == "code":
        return "code"
    letters = {"Q": "part:npn", "D": "part:diode", "M": "part:nmos", "J": "part:njf", "R": "part:resistor", "C": "part:capacitor",
               "L": "part:inductor", "V": "part:voltage", "I": "part:current"}  # fmt: skip
    for name in (family, part.symbol.name):
        if f"part:{name}" in pages():
            return f"part:{name}"
    return letters.get(part.symbol.prefix.upper(), "models")


def search(words: str) -> list[Page]:
    """Return the pages that have all the words, those with one in the title first."""
    wanted = words.casefold().split()
    found = [page for page in pages().values() if all(word in f"{page.title} {page.text}".casefold() for word in wanted)]
    return sorted(found, key=lambda page: not all(word in page.title.casefold() for word in wanted))
