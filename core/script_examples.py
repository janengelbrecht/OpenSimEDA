"""Scripts to start from, for the menu of the Python console."""

from __future__ import annotations

from collections.abc import Mapping

EXAMPLES: Mapping[str, str] = {
    "Read results": '''\
# "circuit" is the drawing in the window. This runs the analyses on the sheet.
results = circuit.run()
print(results)
print(results.names())

# Any expression of the waveform viewer will do.
signal = results.names()[0]
print(signal, "ends at", results[signal][-1])
plot(results, signal)
''',
    "Sweep a part": '''\
# Simulates the circuit with several values of one part.
name = "R1"
values = series_values("E6", 1e3, 100e3)
figures = []
original = circuit[name].value
for value in values:
    circuit[name].value = value
    results = circuit.run(".op")
    figures.append(results["V(out)"][-1])
circuit[name].value = original
plot(values, out=figures, x=name)
''',
    "Find component values": '''\
# Finds values that can be bought, for a cut-off frequency of 1 kHz.
# The sheet needs an .ac analysis and this directive:
#   .meas ac fc WHEN mag(V(out))=0.7071
outcome = circuit.optimize(
    [Variable("R1", 1e3, 100e3, "E24"), Variable("C1", 1e-9, 1e-6, "E12")],
    [Goal("fc", GoalKind.EQUALS, 1000)],
)
print(outcome.best.values, outcome.best.figures)
''',
    "Statistics of tolerances": '''\
# Repeats the simulation with random values within 5 %.
import random

parts = {part: part.number for part in circuit if part.reference[0] in "RC"}
figures = []
for run in range(100):
    for part, number in parts.items():
        part.value = number * random.gauss(1, 0.05 / 3)
    figures.append(circuit.run(".op")["V(out)"][-1])
for part, number in parts.items():
    part.value = number
print(f"mean {np.mean(figures):.5g}, standard deviation {np.std(figures, ddof=1):.3g}")
plot(range(100), out=figures, x="run")
''',
    "Save results to a file": '''\
# Writes the first run to a table that a spreadsheet can read.
from pathlib import Path

results = circuit.run()
names = results.names()
columns = [results.x(names[0]), *(np.abs(results[name]) if np.iscomplexobj(results[name]) else results[name]
                                  for name in names)]
path = Path.home() / "results.csv"
header = ",".join([results.x_name(names[0]), *names])
np.savetxt(path, np.column_stack(columns), delimiter=",", header=header, comments="")
print("Written to", path)
''',
}
