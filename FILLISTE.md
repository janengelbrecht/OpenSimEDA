# Filer til GitHub

Lavet af `python -m tools.list_files`. Kør den igen, når der er kommet nye filer.

I alt 400 filer, 18,7 MB. Ingen fil er i nærheden af GitHubs grænse på 100 MB.

| Gruppe | Filer | Størrelse | |
|---|---|---|---|
| Programmet | 134 | 2,1 MB | Skal med. Uden disse filer starter programmet ikke. |
| ngspice (Windows) | 12 | 15,1 MB | Skal med, for at der kan simuleres på Windows. Mapperne skal hedde præcis dette. |
| Eksempler | 81 | 0,4 MB | Skal med. Åbnes fra File > Open Example. |
| Test og værktøjer | 169 | 1,0 MB | Skal med, hvis andre skal kunne udvikle på programmet. Programmet kører uden. |
| Dokumentation og opsætning af Git | 4 | 0,1 MB | Bør med. |

## Hvor filerne skal ligge

```
OpenSimEDA/
+-- core/
|   +-- analysis/
|   |   +-- __init__.py
|   |   +-- bench.py
|   |   +-- bode.py
|   |   +-- csv_export.py
|   |   +-- dataset.py
|   |   +-- deck.py
|   |   +-- expression.py
|   |   +-- fra.py
|   |   +-- measure.py
|   |   +-- plan.py
|   |   +-- raw_file.py
|   |   +-- report.py
|   |   +-- scope.py
|   |   +-- special.py
|   |   +-- spectrum.py
|   |   \-- wave.py
|   +-- code/
|   |   +-- __init__.py
|   |   +-- blocks.py
|   |   +-- compilers.py
|   |   +-- examples.py
|   |   +-- runtime.py
|   |   +-- security.py
|   |   \-- verilog.py
|   +-- engine/
|   |   +-- scripts/
|   |   |   \-- spinit
|   |   +-- __init__.py
|   |   +-- background.py
|   |   +-- bindings.py
|   |   +-- buffers.py
|   |   +-- engine.py
|   |   +-- resources.py
|   |   +-- session.py
|   |   +-- tuning.py
|   |   +-- waveforms.py
|   |   \-- worker.py
|   +-- __init__.py
|   +-- advisor.py
|   +-- api.py
|   +-- cli.py
|   +-- client.py
|   +-- completion.py
|   +-- dialect.py
|   +-- doctor.py
|   +-- drawing.py
|   +-- editing.py
|   +-- erc.py
|   +-- error_report.py
|   +-- errors.py
|   +-- fixes.py
|   +-- interactive.py
|   +-- laplace.py
|   +-- library.py
|   +-- live_edit.py
|   +-- locked.py
|   +-- logic.py
|   +-- manual.py
|   +-- model_index.py
|   +-- model_maker.py
|   +-- models.py
|   +-- online.py
|   +-- optimize.py
|   +-- packages.py
|   +-- parallel.py
|   +-- probing.py
|   +-- production.py
|   +-- router.py
|   +-- script_examples.py
|   +-- script_host.py
|   +-- sealed.py
|   +-- sound.py
|   +-- spice_text.py
|   +-- symbols.py
|   +-- test_circuits.py
|   \-- texts.py
+-- examples/
|   +-- kicad/
|   |   +-- 01_rc_lowpass.kicad_sch
|   |   +-- 02_rlc_resonance.kicad_sch
|   |   +-- 03_bridge_rectifier.kicad_sch
|   |   +-- 04_common_emitter.kicad_sch
|   |   +-- 05_inverting_amplifier.kicad_sch
|   |   +-- 06_astable_multivibrator.kicad_sch
|   |   +-- 07_mosfet_switch.kicad_sch
|   |   \-- 08_diode_curve.kicad_sch
|   +-- ltspice/
|   |   +-- 01_rc_lowpass.asc
|   |   +-- 02_rlc_resonance.asc
|   |   +-- 03_bridge_rectifier.asc
|   |   +-- 04_common_emitter.asc
|   |   +-- 05_inverting_amplifier.asc
|   |   +-- 06_astable_multivibrator.asc
|   |   +-- 07_mosfet_switch.asc
|   |   +-- 08_diode_curve.asc
|   |   \-- OPA.asy
|   +-- micro-cap/
|   |   +-- 01_rc_lowpass.cir
|   |   +-- 02_rlc_resonance.cir
|   |   +-- 03_bridge_rectifier.cir
|   |   \-- 08_diode_curve.cir
|   +-- multisim/
|   |   +-- 01_rc_lowpass.cir
|   |   +-- 02_rlc_resonance.cir
|   |   +-- 03_bridge_rectifier.cir
|   |   +-- 04_common_emitter.cir
|   |   +-- 05_inverting_amplifier.cir
|   |   +-- 06_astable_multivibrator.cir
|   |   +-- 07_mosfet_switch.cir
|   |   \-- 08_diode_curve.cir
|   +-- opensimeda/
|   |   +-- 01_rc_lowpass.osim
|   |   +-- 02_rlc_resonance.osim
|   |   +-- 03_bridge_rectifier.osim
|   |   +-- 04_common_emitter.osim
|   |   +-- 05_inverting_amplifier.osim
|   |   +-- 06_astable_multivibrator.osim
|   |   +-- 07_mosfet_switch.osim
|   |   +-- 08_diode_curve.osim
|   |   +-- 09_lamp_and_switch.osim
|   |   +-- 10_converter_with_bus.osim
|   |   +-- 11_filter_with_instruments.osim
|   |   +-- 12_controller_in_python.osim
|   |   +-- 13_counter_in_verilog.osim
|   |   +-- 14_pulse_width_in_c.osim
|   |   \-- 15_device_in_verilog_a.osim
|   +-- qspice/
|   |   +-- 01_rc_lowpass.qsch
|   |   +-- 02_rlc_resonance.qsch
|   |   +-- 03_bridge_rectifier.qsch
|   |   +-- 04_common_emitter.qsch
|   |   +-- 05_inverting_amplifier.qsch
|   |   +-- 06_astable_multivibrator.qsch
|   |   +-- 07_mosfet_switch.qsch
|   |   \-- 08_diode_curve.qsch
|   +-- qucs-s/
|   |   +-- 01_rc_lowpass.sch
|   |   +-- 02_rlc_resonance.sch
|   |   +-- 03_bridge_rectifier.sch
|   |   +-- 03_bridge_rectifier_D1.cir
|   |   +-- 03_bridge_rectifier_D1.sch
|   |   +-- 04_common_emitter.sch
|   |   +-- 04_common_emitter_Q1.cir
|   |   +-- 04_common_emitter_Q1.sch
|   |   +-- 05_inverting_amplifier.sch
|   |   +-- 05_inverting_amplifier_X1.cir
|   |   +-- 05_inverting_amplifier_X1.sch
|   |   +-- 06_astable_multivibrator.sch
|   |   +-- 06_astable_multivibrator_Q1.cir
|   |   +-- 06_astable_multivibrator_Q1.sch
|   |   +-- 07_mosfet_switch.sch
|   |   +-- 07_mosfet_switch_M1.cir
|   |   +-- 07_mosfet_switch_M1.sch
|   |   +-- 08_diode_curve.sch
|   |   +-- 08_diode_curve_D1.cir
|   |   \-- 08_diode_curve_D1.sch
|   +-- spice/
|   |   +-- 01_rc_lowpass.cir
|   |   +-- 02_rlc_resonance.cir
|   |   +-- 03_bridge_rectifier.cir
|   |   +-- 04_common_emitter.cir
|   |   +-- 05_inverting_amplifier.cir
|   |   +-- 06_astable_multivibrator.cir
|   |   +-- 07_mosfet_switch.cir
|   |   \-- 08_diode_curve.cir
|   \-- README.md
+-- io_parsers/
|   +-- __init__.py
|   +-- common.py
|   +-- formats.py
|   +-- kicad.py
|   +-- kicad_sim.py
|   +-- layout.py
|   +-- logic.py
|   +-- ltspice.py
|   +-- microcap.py
|   +-- multisim.py
|   +-- pkware.py
|   +-- plt.py
|   +-- qspice.py
|   +-- qucs.py
|   \-- spice.py
+-- Spice64/
|   +-- bin/
|   |   +-- samplerate.dll
|   |   \-- sndfile.dll
|   \-- docs/
|       \-- COPYING
+-- Spice64_dll/
|   +-- dll-vs/
|   |   +-- libomp140.x86_64.dll
|   |   \-- ngspice.dll
|   \-- lib/
|       \-- ngspice/
|           +-- analog.cm
|           +-- digital.cm
|           +-- spice2poly.cm
|           +-- table.cm
|           +-- tlines.cm
|           +-- xtradev.cm
|           \-- xtraevt.cm
+-- tests/
|   +-- golden/
|   |   +-- behavioral.cir
|   |   +-- behavioral.json
|   |   +-- bjt_output.cir
|   |   +-- bjt_output.json
|   |   +-- bjt_switch.cir
|   |   +-- bjt_switch.json
|   |   +-- bjt_transfer.cir
|   |   +-- bjt_transfer.json
|   |   +-- bridge_dc.cir
|   |   +-- bridge_dc.json
|   |   +-- bridge_rectifier.cir
|   |   +-- bridge_rectifier.json
|   |   +-- buck_averaged.cir
|   |   +-- buck_averaged.json
|   |   +-- buck_diode.cir
|   |   +-- buck_diode.json
|   |   +-- butterworth5.cir
|   |   +-- butterworth5.json
|   |   +-- ce_amplifier.cir
|   |   +-- ce_amplifier.json
|   |   +-- ce_amplifier_ac.cir
|   |   +-- ce_amplifier_ac.json
|   |   +-- clamp.cir
|   |   +-- clamp.json
|   |   +-- clipper.cir
|   |   +-- clipper.json
|   |   +-- cmos_inverter.cir
|   |   +-- cmos_inverter.json
|   |   +-- cmos_vtc.cir
|   |   +-- cmos_vtc.json
|   |   +-- controlled_sources.cir
|   |   +-- controlled_sources.json
|   |   +-- current_mirror.cir
|   |   +-- current_mirror.json
|   |   +-- current_pulse.cir
|   |   +-- current_pulse.json
|   |   +-- differential_pair.cir
|   |   +-- differential_pair.json
|   |   +-- diode_cold.cir
|   |   +-- diode_cold.json
|   |   +-- diode_dc.cir
|   |   +-- diode_dc.json
|   |   +-- diode_hot.cir
|   |   +-- diode_hot.json
|   |   +-- diode_recovery.cir
|   |   +-- diode_recovery.json
|   |   +-- doubler.cir
|   |   +-- doubler.json
|   |   +-- emitter_follower_regulator.cir
|   |   +-- emitter_follower_regulator.json
|   |   +-- half_wave.cir
|   |   +-- half_wave.json
|   |   +-- initial_charge.cir
|   |   +-- initial_charge.json
|   |   +-- integrator.cir
|   |   +-- integrator.json
|   |   +-- inverting.cir
|   |   +-- inverting.json
|   |   +-- inverting_ac.cir
|   |   +-- inverting_ac.json
|   |   +-- jfet_amplifier.cir
|   |   +-- jfet_amplifier.json
|   |   +-- jfet_transfer.cir
|   |   +-- jfet_transfer.json
|   |   +-- line_mismatch.cir
|   |   +-- line_mismatch.json
|   |   +-- mos_amplifier_ac.cir
|   |   +-- mos_amplifier_ac.json
|   |   +-- mos_output.cir
|   |   +-- mos_output.json
|   |   +-- mos_transfer.cir
|   |   +-- mos_transfer.json
|   |   +-- nested_subcircuits.cir
|   |   +-- nested_subcircuits.json
|   |   +-- parameters.cir
|   |   +-- parameters.json
|   |   +-- push_pull.cir
|   |   +-- push_pull.json
|   |   +-- rc_ac.cir
|   |   +-- rc_ac.json
|   |   +-- rc_sine.cir
|   |   +-- rc_sine.json
|   |   +-- rc_step.cir
|   |   +-- rc_step.json
|   |   +-- rl_step.cir
|   |   +-- rl_step.json
|   |   +-- rlc_ac.cir
|   |   +-- rlc_ac.json
|   |   +-- rlc_ringing.cir
|   |   +-- rlc_ringing.json
|   |   +-- sallen_key.cir
|   |   +-- sallen_key.json
|   |   +-- source_damped_sine.cir
|   |   +-- source_damped_sine.json
|   |   +-- source_exp.cir
|   |   +-- source_exp.json
|   |   +-- source_follower.cir
|   |   +-- source_follower.json
|   |   +-- source_pwl.cir
|   |   +-- source_pwl.json
|   |   +-- source_sffm.cir
|   |   +-- source_sffm.json
|   |   +-- transformer.cir
|   |   +-- transformer.json
|   |   +-- twin_t.cir
|   |   +-- twin_t.json
|   |   +-- zener_dc.cir
|   |   \-- zener_dc.json
|   +-- __init__.py
|   +-- conftest.py
|   +-- fake_ngspice.py
|   +-- gl_probe.py
|   +-- test_analysis.py
|   +-- test_api.py
|   +-- test_automation.py
|   +-- test_benchmarks.py
|   +-- test_buffers.py
|   +-- test_canvas.py
|   +-- test_code_blocks.py
|   +-- test_code_ui.py
|   +-- test_crash_log.py
|   +-- test_csv_zoom.py
|   +-- test_diagnosis.py
|   +-- test_diagnosis_ui.py
|   +-- test_dialect.py
|   +-- test_editing.py
|   +-- test_end_to_end.py
|   +-- test_engine.py
|   +-- test_examples.py
|   +-- test_fuzz.py
|   +-- test_golden.py
|   +-- test_help.py
|   +-- test_instrument_ui.py
|   +-- test_instruments.py
|   +-- test_kicad.py
|   +-- test_layout.py
|   +-- test_library.py
|   +-- test_library_ui.py
|   +-- test_locked.py
|   +-- test_logic.py
|   +-- test_microcap.py
|   +-- test_models.py
|   +-- test_multisim.py
|   +-- test_netlist_ngspice.py
|   +-- test_online.py
|   +-- test_parallel.py
|   +-- test_parsers_schematic.py
|   +-- test_parsers_spice.py
|   +-- test_production.py
|   +-- test_qucs.py
|   +-- test_report.py
|   +-- test_safety.py
|   +-- test_scripting.py
|   +-- test_sheet_editing.py
|   +-- test_special.py
|   +-- test_symbol_editor.py
|   +-- test_testers.py
|   +-- test_ui.py
|   \-- test_waveform.py
+-- tools/
|   +-- __init__.py
|   +-- benchmark.py
|   +-- build_examples.py
|   +-- build_golden.py
|   +-- build_library.py
|   +-- build_portable.py
|   +-- library_sources.py
|   +-- list_files.py
|   \-- logic.py
+-- ui/
|   +-- instruments/
|   |   +-- __init__.py
|   |   +-- base.py
|   |   +-- bode_plotter.py
|   |   +-- generators.py
|   |   +-- logic_analyzer.py
|   |   +-- manager.py
|   |   +-- meters.py
|   |   +-- oscilloscope.py
|   |   +-- testers.py
|   |   \-- widgets.py
|   +-- resources/
|   |   +-- arrow.svg
|   |   \-- check.svg
|   +-- __init__.py
|   +-- autosave.py
|   +-- background.py
|   +-- code_blocks.py
|   +-- console.py
|   +-- crash_log.py
|   +-- dialogs.py
|   +-- document.py
|   +-- help.py
|   +-- interaction.py
|   +-- items.py
|   +-- main_window.py
|   +-- model_dialogs.py
|   +-- online_dialog.py
|   +-- operating_point.py
|   +-- optimize_dialog.py
|   +-- panels.py
|   +-- production.py
|   +-- remote.py
|   +-- report.py
|   +-- scene.py
|   +-- script_process.py
|   +-- sheet_gl.py
|   +-- shortcuts.py
|   +-- simulation.py
|   +-- spice_edit.py
|   +-- symbol_editor.py
|   +-- theme.py
|   +-- view.py
|   \-- waveform.py
+-- .gitattributes
+-- .gitignore
+-- FILLISTE.md
+-- LICENSE
+-- main.py
+-- modeller.txt
+-- pyproject.toml
+-- README.md
\-- requirements.txt
```

## Skal ikke uploades

| Hvad | Hvorfor |
|---|---|
| `.venv/` | Python-pakker. Andre laver deres egen med `pip install -r requirements.txt` |
| `.mypy_cache/`, `.pytest_cache/`, `__pycache__/` | Midlertidige filer |
| `models/` | 260 MB i 35.789 filer fra mange kilder uden samlet licens. Bruges kun til at bygge `library/` igen |
| `library/` | De 371 dele. Over halvdelen af modellerne har forbeholdte rettigheder. Programmet virker uden, men kun med de indbyggede symboler |
| Resten af `Spice64/` | Konsolprogrammet, eksempler og dokumentation. Bruges kun af nogle af testene, som springes over uden |
| Resten af `Spice64_dll/` | `.osdi`-modeller, header og importbibliotek. Programmet indlæser dem ikke |
| `CLAUDE.md`, `PROJECT_STATE.md`, `Hvad der mangler.txt`, `claude prompt.md`, `kravspecifikation.txt`, `hvad programmet også skal kunne.txt`, `automatiseret test tilsidst.txt` | Dine egne noter. Programmet bruger dem ikke |
| `user/` og filen `portable` | Findes kun i den bærbare udgave (`python -m tools.build_portable MAPPE`) |
| `*.osim` i rodmappen | Dine egne projekter |

`.gitignore` holder alt dette ude, hvis du bruger `git add .`. Trækker du
filer ind i browseren, gælder `.gitignore` ikke; brug da kopien nedenfor.

## Licenser: tjek, før du gør det offentligt

- **`library/`**: `library/SOURCES.md` viser for hver af de 371 dele, hvor modellen
  er fra, og hvad kilden siger om at kopiere den. **Over halvdelen har "All rights
  reserved" eller et forbud mod videregivelse i kilden**, de fleste fra LTspices
  egne standardfiler (Analog Devices). Derfor er `library/` ikke med på
  listen. Behold mappen på din egen maskine. Eksemplerne på listen er
  tjekket og indeholder ingen af modellerne.
- **ngspice** har blandede licenser, mest BSD. De står i `Spice64/docs/COPYING`,
  som skal med.
- **`sndfile.dll`**, **`samplerate.dll`** og **`libomp140.x86_64.dll`** følger
  med ngspice, men har deres egne licenser, som ikke står i `COPYING`. Tjek dem.
- **`LICENSE`** er GNU AGPL v3, som allerede lå i mappen.

## Sådan gør du

En ren kopi med kun de rigtige filer, klar til upload (mappen må ikke findes i forvejen):

```powershell
.\.venv\Scripts\python.exe -m tools.list_files --copy "$HOME\Desktop\OpenSimEDA-upload"
```

Sådan installerer andre programmet bagefter (Python 3.11 eller nyere):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

På Linux bruges systemets `libngspice` i stedet for DLL-filerne. Det er ikke prøvet.

## Filliste

### Programmet

```
core/__init__.py
core/advisor.py
core/analysis/__init__.py
core/analysis/bench.py
core/analysis/bode.py
core/analysis/csv_export.py
core/analysis/dataset.py
core/analysis/deck.py
core/analysis/expression.py
core/analysis/fra.py
core/analysis/measure.py
core/analysis/plan.py
core/analysis/raw_file.py
core/analysis/report.py
core/analysis/scope.py
core/analysis/special.py
core/analysis/spectrum.py
core/analysis/wave.py
core/api.py
core/cli.py
core/client.py
core/code/__init__.py
core/code/blocks.py
core/code/compilers.py
core/code/examples.py
core/code/runtime.py
core/code/security.py
core/code/verilog.py
core/completion.py
core/dialect.py
core/doctor.py
core/drawing.py
core/editing.py
core/engine/__init__.py
core/engine/background.py
core/engine/bindings.py
core/engine/buffers.py
core/engine/engine.py
core/engine/resources.py
core/engine/scripts/spinit
core/engine/session.py
core/engine/tuning.py
core/engine/waveforms.py
core/engine/worker.py
core/erc.py
core/error_report.py
core/errors.py
core/fixes.py
core/interactive.py
core/laplace.py
core/library.py
core/live_edit.py
core/locked.py
core/logic.py
core/manual.py
core/model_index.py
core/model_maker.py
core/models.py
core/online.py
core/optimize.py
core/packages.py
core/parallel.py
core/probing.py
core/production.py
core/router.py
core/script_examples.py
core/script_host.py
core/sealed.py
core/sound.py
core/spice_text.py
core/symbols.py
core/test_circuits.py
core/texts.py
io_parsers/__init__.py
io_parsers/common.py
io_parsers/formats.py
io_parsers/kicad.py
io_parsers/kicad_sim.py
io_parsers/layout.py
io_parsers/logic.py
io_parsers/ltspice.py
io_parsers/microcap.py
io_parsers/multisim.py
io_parsers/pkware.py
io_parsers/plt.py
io_parsers/qspice.py
io_parsers/qucs.py
io_parsers/spice.py
LICENSE
main.py
pyproject.toml
requirements.txt
ui/__init__.py
ui/autosave.py
ui/background.py
ui/code_blocks.py
ui/console.py
ui/crash_log.py
ui/dialogs.py
ui/document.py
ui/help.py
ui/instruments/__init__.py
ui/instruments/base.py
ui/instruments/bode_plotter.py
ui/instruments/generators.py
ui/instruments/logic_analyzer.py
ui/instruments/manager.py
ui/instruments/meters.py
ui/instruments/oscilloscope.py
ui/instruments/testers.py
ui/instruments/widgets.py
ui/interaction.py
ui/items.py
ui/main_window.py
ui/model_dialogs.py
ui/online_dialog.py
ui/operating_point.py
ui/optimize_dialog.py
ui/panels.py
ui/production.py
ui/remote.py
ui/report.py
ui/resources/arrow.svg
ui/resources/check.svg
ui/scene.py
ui/script_process.py
ui/sheet_gl.py
ui/shortcuts.py
ui/simulation.py
ui/spice_edit.py
ui/symbol_editor.py
ui/theme.py
ui/view.py
ui/waveform.py
```

### ngspice (Windows)

```
Spice64/bin/samplerate.dll
Spice64/bin/sndfile.dll
Spice64/docs/COPYING
Spice64_dll/dll-vs/libomp140.x86_64.dll
Spice64_dll/dll-vs/ngspice.dll
Spice64_dll/lib/ngspice/analog.cm
Spice64_dll/lib/ngspice/digital.cm
Spice64_dll/lib/ngspice/spice2poly.cm
Spice64_dll/lib/ngspice/table.cm
Spice64_dll/lib/ngspice/tlines.cm
Spice64_dll/lib/ngspice/xtradev.cm
Spice64_dll/lib/ngspice/xtraevt.cm
```

### Eksempler

```
examples/kicad/01_rc_lowpass.kicad_sch
examples/kicad/02_rlc_resonance.kicad_sch
examples/kicad/03_bridge_rectifier.kicad_sch
examples/kicad/04_common_emitter.kicad_sch
examples/kicad/05_inverting_amplifier.kicad_sch
examples/kicad/06_astable_multivibrator.kicad_sch
examples/kicad/07_mosfet_switch.kicad_sch
examples/kicad/08_diode_curve.kicad_sch
examples/ltspice/01_rc_lowpass.asc
examples/ltspice/02_rlc_resonance.asc
examples/ltspice/03_bridge_rectifier.asc
examples/ltspice/04_common_emitter.asc
examples/ltspice/05_inverting_amplifier.asc
examples/ltspice/06_astable_multivibrator.asc
examples/ltspice/07_mosfet_switch.asc
examples/ltspice/08_diode_curve.asc
examples/ltspice/OPA.asy
examples/micro-cap/01_rc_lowpass.cir
examples/micro-cap/02_rlc_resonance.cir
examples/micro-cap/03_bridge_rectifier.cir
examples/micro-cap/08_diode_curve.cir
examples/multisim/01_rc_lowpass.cir
examples/multisim/02_rlc_resonance.cir
examples/multisim/03_bridge_rectifier.cir
examples/multisim/04_common_emitter.cir
examples/multisim/05_inverting_amplifier.cir
examples/multisim/06_astable_multivibrator.cir
examples/multisim/07_mosfet_switch.cir
examples/multisim/08_diode_curve.cir
examples/opensimeda/01_rc_lowpass.osim
examples/opensimeda/02_rlc_resonance.osim
examples/opensimeda/03_bridge_rectifier.osim
examples/opensimeda/04_common_emitter.osim
examples/opensimeda/05_inverting_amplifier.osim
examples/opensimeda/06_astable_multivibrator.osim
examples/opensimeda/07_mosfet_switch.osim
examples/opensimeda/08_diode_curve.osim
examples/opensimeda/09_lamp_and_switch.osim
examples/opensimeda/10_converter_with_bus.osim
examples/opensimeda/11_filter_with_instruments.osim
examples/opensimeda/12_controller_in_python.osim
examples/opensimeda/13_counter_in_verilog.osim
examples/opensimeda/14_pulse_width_in_c.osim
examples/opensimeda/15_device_in_verilog_a.osim
examples/qspice/01_rc_lowpass.qsch
examples/qspice/02_rlc_resonance.qsch
examples/qspice/03_bridge_rectifier.qsch
examples/qspice/04_common_emitter.qsch
examples/qspice/05_inverting_amplifier.qsch
examples/qspice/06_astable_multivibrator.qsch
examples/qspice/07_mosfet_switch.qsch
examples/qspice/08_diode_curve.qsch
examples/qucs-s/01_rc_lowpass.sch
examples/qucs-s/02_rlc_resonance.sch
examples/qucs-s/03_bridge_rectifier.sch
examples/qucs-s/03_bridge_rectifier_D1.cir
examples/qucs-s/03_bridge_rectifier_D1.sch
examples/qucs-s/04_common_emitter.sch
examples/qucs-s/04_common_emitter_Q1.cir
examples/qucs-s/04_common_emitter_Q1.sch
examples/qucs-s/05_inverting_amplifier.sch
examples/qucs-s/05_inverting_amplifier_X1.cir
examples/qucs-s/05_inverting_amplifier_X1.sch
examples/qucs-s/06_astable_multivibrator.sch
examples/qucs-s/06_astable_multivibrator_Q1.cir
examples/qucs-s/06_astable_multivibrator_Q1.sch
examples/qucs-s/07_mosfet_switch.sch
examples/qucs-s/07_mosfet_switch_M1.cir
examples/qucs-s/07_mosfet_switch_M1.sch
examples/qucs-s/08_diode_curve.sch
examples/qucs-s/08_diode_curve_D1.cir
examples/qucs-s/08_diode_curve_D1.sch
examples/README.md
examples/spice/01_rc_lowpass.cir
examples/spice/02_rlc_resonance.cir
examples/spice/03_bridge_rectifier.cir
examples/spice/04_common_emitter.cir
examples/spice/05_inverting_amplifier.cir
examples/spice/06_astable_multivibrator.cir
examples/spice/07_mosfet_switch.cir
examples/spice/08_diode_curve.cir
```

### Test og værktøjer

```
modeller.txt
tests/__init__.py
tests/conftest.py
tests/fake_ngspice.py
tests/gl_probe.py
tests/golden/behavioral.cir
tests/golden/behavioral.json
tests/golden/bjt_output.cir
tests/golden/bjt_output.json
tests/golden/bjt_switch.cir
tests/golden/bjt_switch.json
tests/golden/bjt_transfer.cir
tests/golden/bjt_transfer.json
tests/golden/bridge_dc.cir
tests/golden/bridge_dc.json
tests/golden/bridge_rectifier.cir
tests/golden/bridge_rectifier.json
tests/golden/buck_averaged.cir
tests/golden/buck_averaged.json
tests/golden/buck_diode.cir
tests/golden/buck_diode.json
tests/golden/butterworth5.cir
tests/golden/butterworth5.json
tests/golden/ce_amplifier.cir
tests/golden/ce_amplifier.json
tests/golden/ce_amplifier_ac.cir
tests/golden/ce_amplifier_ac.json
tests/golden/clamp.cir
tests/golden/clamp.json
tests/golden/clipper.cir
tests/golden/clipper.json
tests/golden/cmos_inverter.cir
tests/golden/cmos_inverter.json
tests/golden/cmos_vtc.cir
tests/golden/cmos_vtc.json
tests/golden/controlled_sources.cir
tests/golden/controlled_sources.json
tests/golden/current_mirror.cir
tests/golden/current_mirror.json
tests/golden/current_pulse.cir
tests/golden/current_pulse.json
tests/golden/differential_pair.cir
tests/golden/differential_pair.json
tests/golden/diode_cold.cir
tests/golden/diode_cold.json
tests/golden/diode_dc.cir
tests/golden/diode_dc.json
tests/golden/diode_hot.cir
tests/golden/diode_hot.json
tests/golden/diode_recovery.cir
tests/golden/diode_recovery.json
tests/golden/doubler.cir
tests/golden/doubler.json
tests/golden/emitter_follower_regulator.cir
tests/golden/emitter_follower_regulator.json
tests/golden/half_wave.cir
tests/golden/half_wave.json
tests/golden/initial_charge.cir
tests/golden/initial_charge.json
tests/golden/integrator.cir
tests/golden/integrator.json
tests/golden/inverting.cir
tests/golden/inverting.json
tests/golden/inverting_ac.cir
tests/golden/inverting_ac.json
tests/golden/jfet_amplifier.cir
tests/golden/jfet_amplifier.json
tests/golden/jfet_transfer.cir
tests/golden/jfet_transfer.json
tests/golden/line_mismatch.cir
tests/golden/line_mismatch.json
tests/golden/mos_amplifier_ac.cir
tests/golden/mos_amplifier_ac.json
tests/golden/mos_output.cir
tests/golden/mos_output.json
tests/golden/mos_transfer.cir
tests/golden/mos_transfer.json
tests/golden/nested_subcircuits.cir
tests/golden/nested_subcircuits.json
tests/golden/parameters.cir
tests/golden/parameters.json
tests/golden/push_pull.cir
tests/golden/push_pull.json
tests/golden/rc_ac.cir
tests/golden/rc_ac.json
tests/golden/rc_sine.cir
tests/golden/rc_sine.json
tests/golden/rc_step.cir
tests/golden/rc_step.json
tests/golden/rl_step.cir
tests/golden/rl_step.json
tests/golden/rlc_ac.cir
tests/golden/rlc_ac.json
tests/golden/rlc_ringing.cir
tests/golden/rlc_ringing.json
tests/golden/sallen_key.cir
tests/golden/sallen_key.json
tests/golden/source_damped_sine.cir
tests/golden/source_damped_sine.json
tests/golden/source_exp.cir
tests/golden/source_exp.json
tests/golden/source_follower.cir
tests/golden/source_follower.json
tests/golden/source_pwl.cir
tests/golden/source_pwl.json
tests/golden/source_sffm.cir
tests/golden/source_sffm.json
tests/golden/transformer.cir
tests/golden/transformer.json
tests/golden/twin_t.cir
tests/golden/twin_t.json
tests/golden/zener_dc.cir
tests/golden/zener_dc.json
tests/test_analysis.py
tests/test_api.py
tests/test_automation.py
tests/test_benchmarks.py
tests/test_buffers.py
tests/test_canvas.py
tests/test_code_blocks.py
tests/test_code_ui.py
tests/test_crash_log.py
tests/test_csv_zoom.py
tests/test_diagnosis.py
tests/test_diagnosis_ui.py
tests/test_dialect.py
tests/test_editing.py
tests/test_end_to_end.py
tests/test_engine.py
tests/test_examples.py
tests/test_fuzz.py
tests/test_golden.py
tests/test_help.py
tests/test_instrument_ui.py
tests/test_instruments.py
tests/test_kicad.py
tests/test_layout.py
tests/test_library.py
tests/test_library_ui.py
tests/test_locked.py
tests/test_logic.py
tests/test_microcap.py
tests/test_models.py
tests/test_multisim.py
tests/test_netlist_ngspice.py
tests/test_online.py
tests/test_parallel.py
tests/test_parsers_schematic.py
tests/test_parsers_spice.py
tests/test_production.py
tests/test_qucs.py
tests/test_report.py
tests/test_safety.py
tests/test_scripting.py
tests/test_sheet_editing.py
tests/test_special.py
tests/test_symbol_editor.py
tests/test_testers.py
tests/test_ui.py
tests/test_waveform.py
tools/__init__.py
tools/benchmark.py
tools/build_examples.py
tools/build_golden.py
tools/build_library.py
tools/build_portable.py
tools/library_sources.py
tools/list_files.py
tools/logic.py
```

### Dokumentation og opsætning af Git

```
.gitattributes
.gitignore
FILLISTE.md
README.md
```
