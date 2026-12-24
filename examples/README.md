# Examples

Open them from **File > Open Example** in OpenSimEDA, then press F5.

| Folder | Format | Opens in |
| --- | --- | --- |
| `opensimeda` | `.osim` | OpenSimEDA |
| `spice` | `.cir` | ngspice and other SPICE programs |
| `ltspice` | `.asc` | LTspice |
| `qspice` | `.qsch` | QSPICE |
| `kicad` | `.kicad_sch` | KiCad |
| `qucs-s` | `.sch` | Qucs-S |
| `micro-cap` | `.cir` | Micro-Cap 12 |
| `multisim` | `.cir` | NI Multisim, as a netlist |

A comment in most circuits tells what they do and what theory says about
it. `tests/test_examples.py` opens every file, simulates it in OpenSimEDA and
compares the result with the theory. The files have not been opened in the
other programs.

The circuits from 12 on hold program code, so you are asked before they run.
Number 14 needs a C compiler (`python -m pip install ziglang`), and number 15
needs OpenVAF as well.

Micro-Cap has fewer circuits, because only R, C, L, D and V can be written in
its format. Multisim drawings (`.ms14`) can be read but not written, so there
are none here.

The files are made by `python -m tools.build_examples`; change that script and
not the files. In `qucs-s` and `ltspice`, files whose names end in the name of
a part (`_Q1.sch`, `OPA.asy`) belong to the circuits beside them.
