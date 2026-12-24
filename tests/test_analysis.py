"""Tests of the analysis layer: plans, expressions, measurements and spectra."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping, Sequence

import numpy as np
import pytest

from core.analysis.dataset import Dataset, SignalNames, TableDataset, curve, is_monotonic
from core.analysis.deck import (
    AnalysisError,
    add_ammeters,
    parse_deck,
    scale_element,
    set_element,
    set_model_parameter,
    set_parameter,
    set_temperature,
)
from core.analysis.expression import ExpressionError, parse_expression
from core.analysis.measure import crossings, describe_fourier, parse_fourier, parse_measurement
from core.analysis.plan import AnalysisPlan, parse_step, parse_tolerance, statistics
from core.analysis.spectrum import WINDOWS, fourier, spectrum
from core.engine.bindings import NgspiceError
from core.engine.buffers import SampleStore
from core.engine.session import DigitalEvents, NgspiceSession, PlotData, RunOptions, SimulationState
from core.models import Netlist, NetlistGenerator, Orientation, Point, Rotation, Schematic
from core.probing import ProbeMap
from core.symbols import BUILTIN_SYMBOLS as S
from tests.test_models import divider

P = Point


def dataset(columns: Mapping[str, Sequence[float]], analysis: str = ".tran 1", names: SignalNames | None = None,
            ram_limit: int = 1 << 26) -> Dataset:  # fmt: skip
    """Build a dataset from real or complex columns."""
    arrays = {name: np.asarray(values) for name, values in columns.items()}
    is_complex = any(np.iscomplexobj(values) for values in arrays.values())
    parts = [p for a in arrays.values() for p in ((np.real(a), np.imag(a)) if is_complex else (a,))]
    store = SampleStore(len(parts), ram_limit)
    for row in np.column_stack(parts):
        store.slot()[:] = row
        store.commit()
    return Dataset(PlotData("tran1", "", tuple(arrays), is_complex, store), analysis, names=names)


@pytest.fixture
def waves() -> Dataset:
    t = np.linspace(0, 1, 1001)
    names = SignalNames(currents={"r1": (("@r1[i]", 1),), "q1:b": (("@q1[ib]", -1),)})
    return dataset({"time": t, "a": 3 * t, "b": 1 - t, "@r1[i]": t**2, "@q1[ib]": t, "v1#branch": -t}, names=names)


def value(text: str, data: Dataset, row: int = 500) -> complex:
    return complex(parse_expression(text).evaluate(data, 0, len(data))[row])


# -- expressions ------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("V(a)", 1.5), ("v( A )", 1.5), ("V(a,b)", 1.0), ("V(a)*I(R1)", 0.375), ("I(V1)", -0.5), ("Ib(Q1)", -0.5),
        ("I(Q1:B)", -0.5), ("@r1[i]", 0.25), ("1k+1", 1001), ("2meg/2", 1e6), ("-2^2", -4), ("2^-1", 0.5),
        ("2^3^2", 512), ("2+3*4", 14), ("(2+3)*4", 20), ("8/4/2", 1), ("5-2-1", 2), ("abs(-V(a))", 1.5),
        ("sqrt(4)", 2), ("sqrt(0-1)", 0), ("max(V(a),V(b),2)", 2), ("min(V(a),V(b))", 0.5), ("time*2", 1),
        ("V(a)>V(b)", 1), ("V(a)<1 | V(b)<1", 1), ("!(V(a)>V(b))", 0), ("if(V(a)>1, 7, 8)", 7), ("pi", math.pi),
        ("limit(V(a), 0, 1)", 1), ("u(V(b))+uramp(-1)", 1), ("db(10)", 20), ("log10(100)+ln(e)", 3), ("a+b", 2),
        ("d(V(a))", 3), ("integ(V(a))", 0.375), ("avg(V(a))", 1.5), ("rms(3)", 3), ("pp(V(a))", 3), ("1e-3", 1e-3),
        ("atan2(1,1)", math.pi / 4), ("pow(2,3)", 8), ("(0-8)^(1/3)", -2), ("V(0)", 0), ("hypot(3,4)", 5),
    ],
)  # fmt: skip
def test_expression_values(waves: Dataset, text: str, expected: float) -> None:
    assert value(text, waves) == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize(
    ("text", "unit"),
    [
        ("V(a)", "V"), ("V(a)*I(R1)", "W"), ("V(a)/I(R1)", "\u03a9"), ("V(a)-V(b)", "V"), ("2*V(a)+1", "V"),
        ("V(a)+I(R1)", ""), ("db(V(a))", "dB"), ("ph(V(a))", "\u00b0"), ("d(V(a))", "V/s"), ("integ(I(R1))", "C"),
        ("integ(V(a)*I(R1))", "J"), ("V(a)^2", "V\u00b2"), ("sqrt(V(a)^2)", "V"), ("V(a)/V(b)", ""),
        ("V(a)>1", ""), ("rms(V(a))", "V"), ("time", "s"), ("V(a)^V(b)", ""), ("db(V(a))-3", "dB"),
    ],
)  # fmt: skip
def test_expression_units(waves: Dataset, text: str, unit: str) -> None:
    assert parse_expression(text).unit(waves) == unit


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "empty"), ("V(a", "')' is missing"), ("(V(a)", "')' is missing"), ("V(a) V(b)", "unexpected 'V(b)'"),
        ("foo(1)", "no function foo()"), ("sin(1,2)", "takes 1 argument"), ("1+", "incomplete"), ("V()", "not a signal"),
        ("I(a,b)", "not a signal"), ("*3", "unexpected '*'"), ("$", "unexpected '$'"), ("(1 2)", "expected ')'"),
    ],
)  # fmt: skip
def test_expression_errors(text: str, message: str) -> None:
    with pytest.raises(ExpressionError) as caught:
        parse_expression(text)
    assert message in str(caught.value)


def test_unknown_signal(waves: Dataset) -> None:
    with pytest.raises(ExpressionError, match=r"no signal V\(nope\)"):
        value("V(nope)", waves)


def test_complex_expressions() -> None:
    data = dataset({"frequency": np.array([1.0, 10.0]), "a": np.array([1 + 1j, 3 + 4j])}, ".ac dec 1 1 10")
    assert value("mag(V(a))", data, 1) == 5
    assert value("db(V(a))", data, 1).real == pytest.approx(20 * math.log10(5))
    assert value("phase(V(a))", data, 0).real == pytest.approx(45)
    assert value("re(V(a))+im(V(a))", data, 1) == 7
    assert value("V(a)*conj(V(a))", data, 1) == 25
    assert parse_expression("freq").unit(data) == "Hz"


def test_locality(waves: Dataset) -> None:
    assert parse_expression("V(a)*sin(time)").is_local
    assert not parse_expression("1+integ(V(a))").is_local
    assert parse_expression("V(a)*I(R1)+V(a)").names == ("V(a)", "I(R1)")


# -- changing the circuit ------------------------------------------------------------ #


def test_deck_is_sorted() -> None:
    body = ["R1 a 0", "+ 1k", ".tran 1u", "+ 1m", ".step param x 1 2 1", ".meas tran m max V(a)", ".four 1k V(a)",
            "* note", ".save all", ".control", "run", ".endc", ".mc 10", ".model d d"]  # fmt: skip
    deck = parse_deck(body)
    assert deck.circuit == ["R1 a 0 1k", ".model d d"] and deck.analyses == [".tran 1u 1m"]
    assert deck.steps and deck.measures and deck.fouriers and deck.monte_carlo == ".mc 10" and len(deck.warnings) == 1
    with pytest.raises(AnalysisError):
        parse_deck([".mc 10", ".wc"])


def test_values_are_changed_in_the_right_place() -> None:
    lines = [".param rx=1k ry={2*rx}", ".subckt s a", ".param rx=5", ".ends", "R1 a 0 {rx} tc1=1", "C1 a 0 1u",
             "V1 a 0 DC 5 AC 1", "V2 b 0 SIN(0 1 1k)", "V3 c 0 5", ".model m1 d(is=1e-14 rs=1)", ".temp 27"]  # fmt: skip
    changed = set_parameter(lines, "RX", 2200)
    assert changed[0] == ".param RX=2200 ry={2*rx}" and changed[2] == ".param rx=5"
    assert set_parameter(lines, "new", 1.5)[0] == ".param new=1.5"
    assert set_element(lines, "r1", 47.0)[4] == "R1 a 0 47.0 tc1=1"
    assert set_element(lines, "V1", 3.0)[6] == "V1 a 0 DC 3.0 AC 1"
    assert set_element(lines, "V2", 3.0)[7] == "V2 b 0 DC 3.0 SIN(0 1 1k)"
    assert set_element(lines, "V3", 3.0)[8] == "V3 c 0 3.0"
    assert scale_element(lines, "C1", 2)[5] == "C1 a 0 2e-06"
    assert scale_element(lines, "R1", 1.1)[4] == "R1 a 0 {(rx)*1.1} tc1=1"
    assert set_temperature(lines, 85.0)[-1] == ".temp 85.0" and len(set_temperature(lines, 85.0)) == len(lines)
    assert set_model_parameter(lines, "M1", "IS", 1e-12)[9].endswith("rs=1 IS=1e-12)")
    for action in (lambda: scale_element(lines, "V2", 2), lambda: set_element(lines, "R9", 1),
                   lambda: set_model_parameter(lines, "zz", "is", 1)):  # fmt: skip
        with pytest.raises(AnalysisError):
            action()


@pytest.mark.parametrize(
    ("line", "name", "values"),
    [
        (".step param R 1k 3k 1k", "R", (1000, 2000, 3000)),
        (".step param R list 1 5 2", "R", (1, 5, 2)),
        (".step dec param C 1n 100n 1", "C", (1e-9, 1e-8, 1e-7)),
        (".step oct param C 1 8 1", "C", (1, 2, 4, 8)),
        (".step temp 0 50 25", "temp", (0, 25, 50)),
        (".step V1 0.1 0.3 0.1", "V1", (0.1, 0.2, 0.3)),
        (".step V1 3 1 -1", "V1", (3, 2, 1)),
        (".step NPN BC547(BF) 100 200 100", "BC547(BF)", (100, 200)),
    ],
)
def test_step_directives(line: str, name: str, values: tuple[float, ...]) -> None:
    target, found = parse_step(line)
    assert target.name == name and found == pytest.approx(values)


@pytest.mark.parametrize("line", [".step", ".step param R", ".step param R 1 2", ".step dec param R 0 1 5",
                                  ".step param R 0 1 1n", ".step param R list"])  # fmt: skip
def test_bad_step_directives(line: str) -> None:
    with pytest.raises(AnalysisError):
        parse_step(line)


def plan_of(*directives: str, tolerances: Mapping[str, float] | None = None) -> AnalysisPlan:
    return AnalysisPlan(Netlist("t", ["V1 a 0 5", "R1 a b {r}", "R2 b 0 1k", ".param r=1k", *directives]), (), tolerances)


def test_plan_combines_steps_and_analyses() -> None:
    plan = plan_of(".op", ".tran 1u 1m", ".step param r 1 2 1", ".step temp list 0 50")
    jobs = list(plan.runs())
    assert len(jobs) == plan.count == 8
    assert [dict(job.step) for job in jobs[:3]] == [{"temp": 0, "r": 1}, {"temp": 0, "r": 2}, {"temp": 50, "r": 1}]
    assert all(sum(line.startswith((".op", ".tran")) for line in job.lines) == 1 for job in jobs)
    assert plan_of().analyses == (".op",) and plan_of().is_default
    with pytest.raises(AnalysisError, match="limit"):
        plan_of(".step param r 1 10000 1", ".step temp 0 10 1")
    with pytest.raises(AnalysisError, match="no element"):
        plan_of(".step R7 1 2 1")


def test_monte_carlo_is_reproducible_and_within_tolerance() -> None:
    def factors(directive: str) -> list[float]:
        jobs = list(plan_of(directive, tolerances={"R2": 0.1}).runs())
        assert jobs[0].nominal and not jobs[1].nominal
        return [float(next(line for line in job.lines if line.startswith("R2")).split()[3].replace("1k", "1000")) / 1000
                for job in jobs]  # fmt: skip

    gauss = factors(".mc 500")
    assert gauss == factors(".mc 500") != factors(".mc 500 seed=2")
    assert gauss[0] == 1 and max(abs(x - 1) for x in gauss) <= 0.1
    assert np.std(gauss) == pytest.approx(0.1 / 3, rel=0.15)
    assert np.std(factors(".mc 500 uniform")) == pytest.approx(0.1 / math.sqrt(3), rel=0.1)
    with pytest.raises(AnalysisError, match="tolerance"):
        plan_of(".mc 10")
    with pytest.raises(AnalysisError, match="expected .mc"):
        plan_of(".mc ten", tolerances={"R2": 0.1})


def test_worst_case_corners() -> None:
    plan = plan_of(".wc", tolerances={"R1": 0.1, "R2": 0.1})
    assert plan.count == 5 == len(list(plan.runs()))
    with pytest.raises(AnalysisError, match=r"\.wc V\(out\)"):
        plan_of(".wc", tolerances={f"R{i}": 0.1 for i in range(9)})


def test_tolerance_texts() -> None:
    assert parse_tolerance("5%") == parse_tolerance("0.05") == parse_tolerance(" \u00b15 %") == pytest.approx(0.05)
    for text in ("x", "-1%", "200%"):
        with pytest.raises(ValueError):
            parse_tolerance(text)
    assert "2 runs" in statistics([1, 2, math.nan]) and statistics([1]) == ""


def test_ammeters() -> None:
    lines = ["R1 a b 1k", "Q1 c b 0 qm", "M1 d g 0 0 pm", ".subckt x a", "R1 a 0 1", ".ends", ".model pm PMOS(vto=1)"]
    changed, found = add_ammeters(lines, ["@r1[i]", "@q1[ib]", "@m1[id]", "l1#branch"])
    assert changed[:2] == ["vi:r1:1 a r1:1 0", "R1 r1:1 b 1k"]
    assert "Q1 c q1:2 0 qm" in changed and "R1 a 0 1" in changed
    assert found == {"@r1[i]": ("vi:r1:1#branch", 1), "@q1[ib]": ("vi:q1:2#branch", 1), "@m1[id]": ("vi:m1:1#branch", -1)}


# -- datasets ----------------------------------------------------------------------------- #


def test_curve_keeps_every_peak() -> None:
    t = np.arange(100_000) / 1e5
    y = np.zeros(len(t))
    y[54_321] = 9
    y[77_777] = -7
    data = dataset({"time": t, "a": y})
    expression = parse_expression("V(a)")
    x, values = curve(data, expression, buckets=500)
    assert len(x) < 1200 and values.max() == 9 and values.min() == -7
    assert x[values.argmax()] == pytest.approx(0.54321, abs=3e-3) and x[-1] == t[-1]
    x, values = curve(data, expression, 0.5432, 0.5433, buckets=500)
    assert len(x) < 20 and values.max() == 9
    assert len(curve(data, parse_expression("integ(V(a))"), 0.9, 1.0)[0]) > 10


def test_curve_of_data_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.analysis.dataset as module

    monkeypatch.setattr(module, "_CHUNK", 6400)
    t = np.arange(150_000) / 1e5
    data = dataset({"time": t, "a": np.sin(200 * t)}, ram_limit=1 << 20)
    assert data.plot.buffer.on_disk  # type: ignore[attr-defined]
    expression = parse_expression("2*V(a)")
    x, y = curve(data, expression, buckets=300)
    assert len(x) < 1500 and y.max() == pytest.approx(2, abs=1e-3) and np.all(np.diff(x) >= 0)
    assert x[0] == 0 and x[-1] == t[-1]
    # A peak in later rows is found, so the envelope follows a running simulation.
    for row in ((1.5, 9.0), *((1.5 + k * 1e-5, 0.0) for k in range(1, 200))):
        data.plot.buffer.slot()[:] = row
        data.plot.buffer.commit()
    x, y = curve(data, expression, 0.1003, 2, buckets=300)
    assert y.max() == 18 and x[y.argmax()] == pytest.approx(1.5, abs=0.01) and x[0] <= 0.1003 < x[2]
    x, y = curve(data, parse_expression("V(a)"), 0.7, 0.70005)
    assert x[0] <= 0.7 and x[-1] >= 0.70005 and len(x) < 12
    data.close()


def test_digital_signals_and_names() -> None:
    data = dataset({"time": np.array([0.0, 1, 2, 3]), "a": np.zeros(4), "auto_dac1#branch_1_0": np.zeros(4)},
                   names=SignalNames({"a": "A", "q": "Q"}))  # fmt: skip
    data.plot.digital = {"q": DigitalEvents(np.array([0.0, 1.5, 2.5]), ("0s", "1s", "Us"))}
    assert data.read("dig(Q)").tolist() == data.read("V(q)").tolist() == [0, 0, 1, 0.5]
    assert data.names() == ["V(A)", "dig(Q)"]
    with pytest.raises(KeyError):
        data.read("dig(a)")


def test_tables_and_nested_sweeps() -> None:
    table = TableDataset(".op", "R", [3, 1, 2], {"V(out)": [30, 10, 20]})
    assert table.x(0, 3).tolist() == [1, 2, 3] and table.read("v( out )").tolist() == [10, 20, 30]
    assert table.names() == ["V(out)"] and is_monotonic(table)
    assert not is_monotonic(dataset({"v-sweep": [0, 1, 0, 1], "a": [0, 1, 2, 3]}, ".dc"))


# -- measurements ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (".meas tran m max V(a)", 3), (".meas m min V(b)", 0), (".meas tran m avg V(a) from=0.5 to=1", 2.25),
        (".meas tran m pp V(a)", 3), (".meas tran m rms V(a)", math.sqrt(3)), (".meas tran m integ V(a) to=0.5", 0.375),
        (".meas tran m find V(a) at=0.25", 0.75), (".meas tran m find V(a) when V(b)=0.4", 1.8),
        (".meas tran m when V(a)=V(b)", 0.25), (".meas tran m trig V(a)=0.3 rise=1 targ V(a)=2.7 rise=1", 0.8),
        (".meas tran m trig V(a) val=0.3 rise=1 targ V(a) val=2.7 rise=last", 0.8),
        (".meas tran m trig at=0.1 targ V(b)=0.5 fall=1", 0.4), (".meas m param 2*early", 14),
    ],
)  # fmt: skip
def test_measurements(waves: Dataset, line: str, expected: float) -> None:
    measurement = parse_measurement(line)
    assert measurement.name == "m" and measurement.applies_to(waves)
    assert measurement.evaluate(waves, {"early": 7}) == pytest.approx(expected, rel=1e-3)


@pytest.mark.parametrize(
    "line", [".meas", ".meas tran x", ".meas tran x foo V(a)", ".meas x find V(a)", ".meas x trig V(a)=1", ".meas x max V("]
)
def test_malformed_measurements(line: str) -> None:
    with pytest.raises(AnalysisError):
        parse_measurement(line)


@pytest.mark.parametrize(
    "line",
    [".meas x when V(a)=9", ".meas x find V(a) at=5", ".meas x max V(zz)", ".meas x max V(a) from=4 to=5", ".meas x param no"],
)
def test_impossible_measurements(waves: Dataset, line: str) -> None:
    with pytest.raises(AnalysisError):
        parse_measurement(line).evaluate(waves, {})


def test_crossings() -> None:
    x = np.linspace(0, 2, 2001)
    y = np.sin(2 * np.pi * x - 0.1)
    assert crossings(x, y, "rise") == pytest.approx([0.1 / (2 * np.pi), 1 + 0.1 / (2 * np.pi)], abs=1e-6)
    assert len(crossings(x, y, "fall")) == 2 and len(crossings(x, y)) == 4


# -- spectra ------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("window", WINDOWS)
def test_spectrum_amplitudes(window: str) -> None:
    rng = np.random.default_rng(1)
    t = np.sort(np.concatenate(([0, 1], rng.uniform(0, 1, 60_000))))
    y = 0.5 + 2 * np.sin(2 * np.pi * 50 * t) + 0.1 * np.cos(2 * np.pi * 400 * t)
    f, a = spectrum(t, y, window)
    assert a[0] == pytest.approx(0.5, rel=0.01)
    assert a[np.argmin(abs(f - 50))] == pytest.approx(2, rel=0.01)
    assert a[np.argmin(abs(f - 400))] == pytest.approx(0.1, rel=0.02)
    assert a[(f > 100) & (f < 300)].max() < 2e-3
    with pytest.raises(AnalysisError):
        spectrum(t[:2], y[:2])


def test_fourier_of_a_square_wave() -> None:
    t = np.linspace(0, 3e-3, 300_001)
    y = np.where((t * 1e3) % 1 < 0.5, 1.0, -1.0)
    result = fourier(t, y, 1e3, 9)
    ideal = [4 / math.pi / n if n % 2 else 0 for n in range(1, 10)]
    assert result.amplitudes == pytest.approx(ideal, abs=1e-3)
    assert result.phases[0] == pytest.approx(0, abs=0.2)
    assert result.distortion == pytest.approx(math.sqrt(sum(1 / n**2 for n in (3, 5, 7, 9))), rel=2e-3)
    assert "THD 42.8" in describe_fourier("V(a)", result)
    with pytest.raises(AnalysisError, match="shorter"):
        fourier(t, y, 100)


def test_four_directive(waves: Dataset) -> None:
    request = parse_fourier(".four 1 3 V(a) V(b)")
    (name, result), _ = request.evaluate(waves)
    assert name == "V(a)" and len(result.amplitudes) == 3 and result.mean == pytest.approx(1.5, rel=2e-3)
    for line in (".four", ".four 1k", ".four x V(a)"):
        with pytest.raises(AnalysisError):
            parse_fourier(line)


# -- with ngspice ----------------------------------------------------------------------------------- #

Simulate = Callable[..., list[Dataset]]


@pytest.fixture
def simulate() -> Iterator[Simulate]:
    """Run everything a sheet asks for, and return the datasets."""
    try:
        session = NgspiceSession()
    except NgspiceError as exc:
        pytest.skip(str(exc))

    def run(sheet: Schematic, tolerances: Mapping[str, float] | None = None) -> list[Dataset]:
        netlist = NetlistGenerator(sheet).generate()
        probe = ProbeMap(sheet, netlist)
        plan = AnalysisPlan(netlist, probe.saved_vectors, tolerances)
        currents, labels = probe.current_names()
        names = SignalNames({net.casefold(): net for net in netlist.pin_nets.values()}, currents, labels)
        runs, found = plan.runs(), []
        job = next(runs)
        while True:
            session.load(job.lines)
            session.run(RunOptions(save=job.save))
            assert session.wait(20) is SimulationState.FINISHED, session.errors
            for plot in session.plots:
                plot.is_kept = True
                found.append(Dataset(plot, job.analysis, job.step, names, job.replacements, job.nominal))
            try:
                job = runs.send(found[-1])
            except StopIteration:
                return found

    yield run
    session.close()


def low_pass() -> Schematic:
    """1 kohm and 1 uF: the corner is at 159.15 Hz."""
    sheet = Schematic("low pass")
    sheet.place(S["voltage"], P(0, 0), value="DC 1 AC 1")
    sheet.place(S["resistor"], P(50, -30), value="1k", orientation=Orientation(Rotation.R270))
    sheet.place(S["capacitor"], P(80, 0), value="1u")
    sheet.add_wire(P(0, -30), P(20, -30))
    sheet.add_wire_path([P(0, 30), P(0, 60), P(80, 60), P(80, 30)])
    sheet.place(S["ground"], P(0, 60))
    sheet.add_label("in", P(0, -30))
    sheet.add_label("out", P(80, -30))
    return sheet


@pytest.mark.ngspice
def test_ac_analysis_with_currents(simulate: Simulate) -> None:
    sheet = low_pass()
    sheet.add_text(".ac dec 20 1 100k")
    (data,) = simulate(sheet)
    f = data.x(0, len(data))
    expected = 1 / (1 + 2j * np.pi * f * 1e-3)
    assert data.read("V(out)") == pytest.approx(expected, rel=1e-6)
    assert data.read("I(C1)") == pytest.approx(expected * 2j * np.pi * f * 1e-6, rel=1e-6)
    assert data.read("I(R1)") == pytest.approx(data.read("I(C1)"), rel=1e-6)
    assert data.names() == ["V(in)", "V(out)", "I(C1)", "I(R1)", "I(V1)"]


@pytest.mark.ngspice
def test_step_of_a_component(simulate: Simulate) -> None:
    sheet = divider()
    sheet.add_text(".step R2 1k 3k 1k\n.dc V1 0 10 5")
    results = simulate(sheet)
    assert [data.step for data in results] == [{"R2": 1000}, {"R2": 2000}, {"R2": 3000}]
    assert [float(data.read("V(out)")[-1]) for data in results] == pytest.approx([5, 20 / 3, 7.5])
    assert float(results[2].read("I(R2)")[-1]) == pytest.approx(2.5e-3)
    assert results[0].x_unit == "V" and results[0].label == "R2=1000"


@pytest.mark.ngspice
def test_step_of_model_and_temperature(simulate: Simulate) -> None:
    sheet = divider()
    r2 = sheet.find_component("R2")
    assert r2 is not None
    position = r2.position
    sheet.remove(r2.id)
    sheet.place(S["diode"], position, value="DX")
    sheet.add_text(".model DX D(IS=1e-14)\n.step D DX(IS) list 1e-14 1e-12\n.step temp list 27 77")
    cold, leaky, hot, _ = (float(data.read("V(out)")[-1]) for data in simulate(sheet))
    assert cold - leaky == pytest.approx(0.02585 * math.log(100), rel=0.01)
    assert hot < cold - 0.05


@pytest.mark.ngspice
def test_worst_case_finds_the_extremes(simulate: Simulate) -> None:
    sheet = divider()
    sheet.add_text(".wc V(out)")
    levels = [float(data.read("V(out)")[0]) for data in simulate(sheet, {"R1": 0.1, "R2": 0.1})]
    assert levels[0] == pytest.approx(5)
    assert levels[-2:] == pytest.approx([10 * 0.9 / 2, 10 * 1.1 / 2])


@pytest.mark.ngspice
def test_noise(simulate: Simulate) -> None:
    sheet = low_pass()
    sheet.add_text(".noise V(out) V1 dec 10 1 100k")
    spectrum_data, total = simulate(sheet)
    k_t = 1.380649e-23 * 300.15
    assert float(spectrum_data.read("onoise_spectrum")[0]) == pytest.approx(math.sqrt(4 * k_t * 1000), rel=1e-3)
    assert float(total.read("onoise_total")[0]) == pytest.approx(math.sqrt(k_t / 1e-6), rel=0.02)
    assert "onoise_spectrum" in spectrum_data.names() and "V(out)" not in spectrum_data.names()


@pytest.mark.ngspice
def test_mixed_signal_with_automatic_bridges(simulate: Simulate) -> None:
    """A flip-flop that divides an analog clock by two, and drives a resistor."""
    sheet = Schematic("mixed")
    clock = sheet.place(S["voltage"], P(0, 0), value="PULSE(0 5 0.5u 1n 1n 0.5u 1u)")
    sheet.add_label("clk", clock.pin_position(1))
    sheet.add_label("0", clock.pin_position(2))
    flip_flop = sheet.place(S["dff"], P(200, 0))
    for net, number in (("qn", 1), ("clk", 2), ("q", 3), ("qn", 4)):
        sheet.add_label(net, flip_flop.pin_position(number))
    load = sheet.place(S["resistor"], P(400, 0))
    sheet.add_label("q", load.pin_position(1))
    sheet.add_label("0", load.pin_position(2))
    sheet.add_text(".tran 10n 10u")
    (data,) = simulate(sheet)
    events = data.plot.digital["q"]
    rising = [t for t, v in zip(events.times, events.values) if v.startswith("1")]
    assert np.diff(rising) == pytest.approx(2e-6, rel=1e-3)
    assert float(data.read("V(q)").max()) > 3
    assert set(data.read("dig(qn)")) == {0, 1}


@pytest.mark.ngspice
@pytest.mark.parametrize(
    ("name", "table"),
    [("and", "0001"), ("nand", "1110"), ("or", "0111"), ("nor", "1000"), ("xor", "0110"), ("xnor", "1001"),
     ("buffer", "01"), ("inverter", "10")],
)  # fmt: skip
def test_gates(simulate: Simulate, name: str, table: str) -> None:
    sheet = Schematic(name)
    inputs = len(S[name].pins) - 1
    for index in range(len(table)):
        gate = sheet.place(S[name], P(300 * index, 200))
        for pin in range(inputs):
            source = sheet.place(S["voltage"], P(300 * index + 100 * pin, 0), value=f"DC {5 * (index >> pin & 1)}")
            for number, net in ((1, f"i{index}{pin}"), (2, "0")):
                sheet.add_label(net, source.pin_position(number))
            sheet.add_label(f"i{index}{pin}", gate.pin_position(pin + 1))
        sheet.add_label(f"y{index}", gate.pin_position(inputs + 1))
    sheet.add_text(".tran 1n 100n")
    (data,) = simulate(sheet)
    assert "".join(str(int(data.read(f"dig(y{index})")[-1])) for index in range(len(table))) == table


@pytest.mark.ngspice
def test_bridges_and_set_reset(simulate: Simulate) -> None:
    sheet = Schematic("bridges")
    levels = {"d": "0", "clk": "0", "s": "PULSE(0 5 1u 1n 1n 1u 1)", "r": "PULSE(0 5 5u 1n 1n 1u 1)"}
    for index, (net, level) in enumerate(levels.items()):
        source = sheet.place(S["voltage"], P(200 * index, 0), value=level)
        bridge = sheet.place(S["adc_bridge"], P(200 * index, 150))
        for part, number, name in ((source, 1, net), (source, 2, "0"), (bridge, 1, net), (bridge, 2, f"{net}_d")):
            sheet.add_label(name, part.pin_position(number))
    flip_flop, output = sheet.place(S["dff_sr"], P(0, 400)), sheet.place(S["dac_bridge"], P(300, 400))
    load = sheet.place(S["resistor"], P(500, 400))
    for number, name in enumerate(("d_d", "clk_d", "q", "qn", "s_d", "r_d"), start=1):
        sheet.add_label(name, flip_flop.pin_position(number))
    for part, number, name in ((output, 1, "q"), (output, 2, "out"), (load, 1, "out"), (load, 2, "0")):
        sheet.add_label(name, part.pin_position(number))
    sheet.add_text(".tran 10n 8u")
    (data,) = simulate(sheet)
    found = [parse_measurement(f".meas x find V(out) at={at}").evaluate(data, {}) for at in ("0.5u", "4u", "7u")]
    assert found == pytest.approx([0, 5, 0], abs=1e-3)


@pytest.mark.ngspice
def test_measurement_and_fourier_of_a_run(simulate: Simulate) -> None:
    sheet = divider()
    source = sheet.find_component("V1")
    assert source is not None
    source.value = "SIN(1 4 1k)"
    sheet.add_text(".tran 1u 5m 0 1u")
    (data,) = simulate(sheet)
    assert parse_measurement(".meas tran p max V(out)").evaluate(data, {}) == pytest.approx(2.5, rel=1e-4)
    _, result = parse_fourier(".four 1k V(out)").evaluate(data)[0]
    assert result.amplitudes[0] == pytest.approx(2, rel=1e-3) and result.distortion < 1e-3


@pytest.mark.parametrize(
    ("line", "words"),
    [
        (".ac 20 10 100k", "expected .ac dec"),
        (".ac dec 20 10", "expected .ac dec"),
        (".ac dec 20 ten 100k", "expected .ac dec"),
        (".ac dec 20 10 1M", "write Meg"),
        (".ac dec 20 0 100k", "above 0 Hz"),
    ],
)
def test_mistakes_in_an_ac_directive_are_explained(line: str, words: str) -> None:
    with pytest.raises(AnalysisError, match=words):
        AnalysisPlan(Netlist("t", ["V1 a 0 AC 1", "R1 a 0 1k", line]))


@pytest.mark.parametrize("line", [".ac lin 11 0 1k", ".AC OCT 5 1 1Meg", ".ac dec {n} 10 {top}", ".ac dec 20 10 100kHz"])
def test_good_ac_directives_are_accepted(line: str) -> None:
    assert AnalysisPlan(Netlist("t", ["V1 a 0 AC 1", "R1 a 0 1k", line])).analyses == (line,)
