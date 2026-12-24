"""Explains the messages of ngspice, and finds the part of the drawing they are about."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from core.models import Diagnostic, Netlist, Severity


@dataclass(frozen=True)
class Topic:
    """An explanation for the user.

    Attributes:
        title: What is wrong, in a few words.
        cause: Why it happens.
        remedies: What to do, the most likely one first.
    """

    title: str
    cause: str
    remedies: tuple[str, ...]


TOPICS: dict[str, Topic] = {
    "ground": Topic(
        "The circuit has no ground",
        "All voltages are measured from node 0. Without it there is nothing to measure from.",
        ("Place a ground symbol (key G) on the net you want to call 0 V, often the minus side of the supply.",),
    ),
    "unconnected": Topic(
        "A pin is not connected",
        "Nothing else touches the pin. Often a wire ends just beside it.",
        ("Draw a wire to the pin (key W).", "If it is meant to be open, mark it as such. That puts a label on it."),
    ),
    "floating": Topic(
        "A net has no path for direct current to ground",
        "Capacitors, gates of MOSFETs and current sources do not hold a voltage at rest. The simulator has to guess one, and "
        "the message \"singular matrix\" often follows.",
        ("Connect the net to ground through a large resistor, such as 1 gigaohm.",
         "Check that no wire is missing. The two sides of a transformer each need a connection to ground."),
    ),
    "stimulus": Topic(
        "The AC analysis has no signal",
        "An AC analysis calculates how the circuit answers a small signal. The signal is the AC value of a source. SIN(...) and "
        "PULSE(...) are for transient analyses only, so without an AC value every voltage is zero, and the graph is empty.",
        ("Add AC 1 to the value of the source at the input, for example DC 0 AC 1 or AC 1 SIN(0 1 1k). With an amplitude of 1, "
         "the output is also the gain.",
         "The function generator has an AC value already."),
    ),
    "current": Topic(
        "Only current sources are connected to a net",
        "Each source insists on its own current, so nothing decides the voltage, and the currents may not even add up to zero.",
        ("Connect a resistor from the net to ground.", "Use a voltage source if you know the voltage."),
    ),
    "loop": Topic(
        "Voltage sources form a loop",
        "Two sources in parallel each insist on their own voltage, so the current between them is infinite or not defined. "
        "For direct current, a coil counts as a voltage source of 0 V.",
        ("Give one of them a small series resistance, such as 1 milliohm (parameter Rser).", "Remove one of the sources."),
    ),
    "outputs": Topic(
        "Outputs are connected to each other",
        "When one output is high and the other low, a large current flows between them.",
        ("Use a gate to combine the signals.", "Only outputs with an open collector or three states may share a wire."),
    ),
    "supply": Topic(
        "A chip has no supply",
        "Its supply pins are connected, but to nothing that delivers a voltage.",
        ("Connect a voltage source to the net.", "If the supply is on another net, give both the same label."),
    ),
    "value": Topic(
        "A value is not usable",
        "SPICE reads 10k, 4.7u and 1meg. M means milli, and F means femto. A formula or a parameter must be in braces.",
        ("Write the number with a SPICE prefix: f p n u m k meg g t.", "Put names of parameters in braces: {Rload}."),
    ),
    "singular": Topic(
        "Singular matrix: the equations have no single solution",
        "Some voltage or current is not decided by the circuit. The usual causes are a net without a path to ground, and "
        "voltage sources or coils in a loop.",
        ("Connect the net to ground through a large resistor, such as 1 gigaohm.",
         "Give voltage sources and coils that are in parallel a small series resistance (Rser=1m)."),
    ),
    "start": Topic(
        "No operating point was found",
        "Before a simulation starts, all voltages at rest must be found. ngspice tried several ways (gmin stepping and source "
        "stepping) and failed. Sudden steps in formulas, and feedback without any delay, are the usual causes.",
        ("Leave the Convergence Doctor on (Simulate menu). It tries other methods by itself.",
         "Add capacitors where the real circuit has them, for example 10 pF from an output to ground.",
         "Give the simulator a hint: .nodeset V(out)=2.5", "For a transient, add uic to .tran to start from zero."),
    ),
    "timestep": Topic(
        "Timestep too small",
        "Something in the circuit changes faster than the simulator can follow, even in the shortest step it can take. Ideal "
        "switches and diodes together with coils do that, and so do formulas that divide by zero or jump.",
        ("Leave the Convergence Doctor on (Simulate menu). It tries Gear integration and looser tolerances by itself.",
         "Give switches and diodes a little capacitance (100 pF) and series resistance.",
         "Give sources rise and fall times above zero.", "Set reltol to 0.01 with: .option reltol=0.01"),
    ),
    "slow": Topic(
        "The simulation has almost stopped",
        "The time step has fallen to a tiny part of what you asked for. A small inductance that rings together with an ideal "
        "switch or diode often causes that.",
        ("Use Gear integration: .option method=gear", "Put a resistor and capacitor (a snubber) across the switch.",
         "Leave out inductances of a few nanohenries if they do not matter to you."),
    ),
    "huge": Topic(
        "A result is not physical",
        "No real circuit reaches such values. Often a diode or an ideal source has no resistance to limit the current, a "
        "formula divides by zero, or a net is not connected to ground.",
        ("Add the series resistance that the real circuit has.", "Check the model: does the diode have RS?"),
    ),
    "model": Topic(
        "A model is missing",
        "The part refers to a model that is neither in the project nor in the library.",
        ("Choose the part in the library, or drop the model file of the maker on the sheet.",
         "Type the model under SPICE model in the properties of the part.", "Check the spelling of the value."),
    ),
    "pins": Topic(
        "The number of pins does not fit the model",
        "The symbol has more or fewer pins than the .subckt line of the model has nodes.",
        ("Import the model again (Models menu) and choose a symbol with the right number of pins.",),
    ),
    "parameter": Topic(
        "A parameter is not known",
        "A name in braces, or in a line of settings, is not defined.",
        ("Define it on the sheet with .param name=value", "Check the spelling. A plain number needs no braces."),
    ),
    "directive": Topic(
        "A directive is not understood",
        "ngspice does not know this line, or its numbers are not valid.",
        ("Set the analysis up with F4, which writes the line for you.", "The order is: .tran step stop"),
    ),
    "duplicate": Topic(
        "Two parts have the same name",
        "Every part needs a reference of its own.",
        ("Change the reference of one of them.", "Look for a part in a text on the sheet with the same name."),
    ),
    "formula": Topic(
        "A formula cannot be calculated",
        "It divides by zero, or takes the logarithm or root of a negative number, at some point of the simulation.",
        ("Keep the argument away from zero: ln(max(V(a),1n))", "Limit the result with min and max."),
    ),
}

_Finder = Callable[["_Locator", re.Match[str]], Diagnostic]


class _Locator:
    """Finds parts and nets of the drawing from names in the netlist."""

    def __init__(self, netlist: Netlist) -> None:
        self._components = {name.casefold(): key for key, name in netlist.element_names.items()}
        self._names = netlist.element_names
        self._nets = {net.casefold(): net for net in netlist.pin_nets.values()}

    def place(self, name: str) -> tuple[str | None, tuple[str, ...]]:
        """Return the component and the nets a name of ngspice stands for."""
        plain = name.strip("\"'").casefold()
        if plain in self._nets:
            return None, (self._nets[plain],)
        parts = re.split(r"[.#]", plain)
        for part in (plain.partition("#")[0], *parts):  # v.x_u8.vlp#branch is inside x_u8
            if part in self._components:
                return self._components[part], ()
        for element, key in self._components.items():  # helpers of a part, such as v_xfg1_s
            if any(part.startswith(f"{element}_") or part.endswith(f"_{element}") for part in parts if len(element) > 1):
                return key, ()
        return None, ()

    def finding(self, topic: str, text: str, name: str = "", severity: Severity = Severity.ERROR) -> Diagnostic:
        """Describe a problem; ``name`` is the place, as ngspice calls it in the text."""
        component, nets = self.place(name) if name else (None, ())
        shown = re.sub(r"^[A-Za-z]_", "", self._names[component]) if component is not None else next(iter(nets), "")
        if shown:  # ngspice has it in lower case
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", lambda _: shown, text)
        return Diagnostic(severity, text, component, None, topic, nets=nets)


def _singular(at: _Locator, found: re.Match[str]) -> Diagnostic:
    name = found.group(1)
    what = f"the current through {name.partition('#')[0].rpartition('.')[2].upper()}" if "#branch" in name else f"the voltage of {name}"
    return at.finding("singular", f"Singular matrix: {what} cannot be determined", name)


def _step(at: _Locator, found: re.Match[str]) -> Diagnostic:
    where, name = found.group(1), found.group(2)
    is_start = "initial" in where
    when = re.search(r"time = ([\d.e+-]+)", where)
    moment = "" if when is None else f" at t = {float(when.group(1)):.4g} s"
    title = "No starting point was found" if is_start else f"Timestep too small{moment}"
    return at.finding("start" if is_start else "timestep", f"{title}; the trouble is at {name}", name)


def _element_line(topic: str, text: str) -> _Finder:
    """Make a finder for messages after a line with the element."""
    return lambda at, found: at.finding(topic, text.format(*found.groups()), found.group(1))


# Matched against all that ngspice said about a circuit, in this order.
_RULES: tuple[tuple[re.Pattern[str], _Finder], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE | re.MULTILINE), finder)
    for pattern, finder in (
        (r"timestep too small; (.*?): trouble with (?:node|instance|\S+-instance)?\s*\"?([^\s\"]+)", _step),
        (r"unknown subckt: (\S+)[^\n]*?(\S+)\s*(?:\w+=\S*\s*)*$",
         _element_line("model", "{0}: there is no subcircuit called {1}")),
        (r"too many parameters for subcircuit type \"([^\"]+)\" \(instance: x?([^)]+)\)",
         lambda at, m: at.finding("pins", f"{m[2]}: the number of pins does not fit the subcircuit {m[1]}", m[2])),
        (r"^(\S+) [^\n]*\n\s*could not find a valid modelname", _element_line("model", "{0}: its model was not found")),
        (r"can't find model '([^']+)' from line\s*\n\s*(\S+)",
         lambda at, m: at.finding("model", f"{m[2]}: there is no model called {m[1]}", m[2])),
        (r"undefined parameter \[([^\]]+)\]", lambda at, m: at.finding("parameter", f"The parameter {m[1]} is not defined")),
        (r"^(\S+) [^\n]*\n\s*unknown parameter \(([^)]+)\)", _element_line("parameter", "{0}: {1} is not known")),
        (r"^(\S+) [^\n]*\n\s*device already exists", _element_line("duplicate", "{0} exists more than once")),
        (r"unimplemented dot command '([^']+)'",
         lambda at, m: at.finding("directive", f"ngspice does not know the directive {m[1]}")),
        (r"(TSTOP|TSTEP) is invalid[^\n]*", lambda at, m: at.finding("directive", "The times in .tran are not valid")),
        (r"unable to find definition of model (\S+)", lambda at, m: at.finding("model", f"There is no model called {m[1]}", m[1])),
        (r"(?:divide by zero|out of range|argument|domain)[^\n]*(?:\bb\S*)", lambda at, m: at.finding("formula", m[0].strip())),
        (r"singular matrix:\s+check nodes?\s+(\S+)", _singular),
        (r"operating point|op failed", lambda at, m: at.finding("start", "No operating point was found")),
        (r"timestep too small", lambda at, m: at.finding("timestep", "Timestep too small")),
    )
)


def explain(messages: str, netlist: Netlist) -> Diagnostic | None:
    """Return what the messages of a failed simulation mean, with the place if it can be found."""
    locator = _Locator(netlist)
    for pattern, finder in _RULES:
        if (match := pattern.search(messages)) is not None:
            return finder(locator, match)
    return None


_LIMIT = 1e8


def implausible(values: dict[str, float], netlist: Netlist) -> Diagnostic | None:
    """Return a warning if a voltage or current is far beyond what exists."""
    worst = max(values, key=lambda name: abs(values[name]), default="")
    if not worst or abs(values[worst]) < _LIMIT:
        return None
    is_current = worst.endswith("#branch") or worst.startswith("@")
    name = worst.partition("#")[0] if is_current else worst
    text = f"{'The current in' if is_current else 'The voltage at'} {name.strip('@')} is {values[worst]:.2g} {'A' if is_current else 'V'}"
    return _Locator(netlist).finding("huge", f"{text}, which no real circuit reaches", re.sub(r"^@|\[.*", "", name), Severity.WARNING)
