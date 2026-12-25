"""The main window: sheets in tabs, docked panels, menus and toolbars."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QByteArray, QLocale, QPoint, QPointF, QSettings, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QCursor, QKeySequence, QPageLayout
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QTabWidget,
    QToolBar,
    QWidget,
)

from core.advisor import TOPICS
from core.code.blocks import is_code
from core.completion import Names
from core.analysis.csv_export import DECIMAL_COMMA, PLAIN, Block, CsvStyle, write_curves, write_measurements
from core.analysis.dataset import Dataset, TableDataset
from core.analysis.deck import AnalysisError, without_commands
from core.analysis.expression import ExpressionError
from core.analysis.raw_file import RESULT_SUFFIXES, read_raw, write_raw
from core.api import table
from core.engine.engine import SimulationEngine
from core.engine.resources import set_processors
from core.engine.session import SimulationState
from core.fixes import apply_fix
from core.error_report import anonymous, packed, system_text
from core.library import Library, LibraryError, Part, definitions, part_from, part_of, suggest_symbol, user_folder
from core.locked import LockError, is_locked, lock, unlock
from core.manual import page_of_part, page_of_text, pages
from core.model_index import IndexEntry, ModelIndex, read_entry
from core.models import (
    Component,
    Diagnostic,
    Fix,
    ModelError,
    PortDirection,
    Project,
    Schematic,
    Severity,
    SymbolDef,
    SymbolKind,
    TextKind,
    parse_spice_value,
)
from core.probing import format_quantity
from core.production import Assembly, BoardFormat, parts_csv, parts_list, parts_xlsx
from core.spice_text import decode_text
from core.symbols import BUILTIN_SYMBOLS, make_box_symbol
from core.test_circuits import TestCircuit, circuit_for
from core.texts import choices, show, shown
from io_parsers.formats import FORMATS, FileFormat, export_file, import_file
from io_parsers.plt import read_plt, write_plt
from ui.autosave import Autosave, RecoveryDialog, forget, left_backups
from ui.code_blocks import CodeDialog, CodeGuard, update_block, wait_for_checks
from ui.console import ConsolePanel
from ui.dialogs import AnalysisDialog, ErrorReportDialog, LabelDialog, LockDialog, NetlistDialog, TextDialog, write_directive
from ui.document import FILE_SUFFIX, Document
from ui.help import ManualWindow, example_of
from ui.instruments.manager import InstrumentManager
from ui.instruments.widgets import TextLine
from ui.interaction import LiveDisplay
from ui.items import symbol_icon
from ui.model_dialogs import ImportModelDialog, IndexWorker, MakeModelDialog
from ui.online_dialog import OnlineDialog
from ui.operating_point import OperatingPointFollower
from ui.optimize_dialog import OptimizeDialog
from ui.panels import LibraryPanel, LogBridge, LogPanel, ProjectPanel, PropertiesPanel
from ui.production import ProductionDialog
from ui.remote import RemoteControl
from ui.report import PICTURE_SUFFIXES, Picture, ReportDialog, ReportError, graph_picture, make_report, sheet_picture
from ui.scene import SchematicScene
from ui.shortcuts import ShortcutDialog, Shortcuts
from ui.simulation import SimulationController
from ui.symbol_editor import SymbolEditor, can_edit
from ui.theme import DARK, THEMES, Theme, apply_theme
from ui.view import SchematicView
from ui.waveform import WaveformPanel, group_name

_FILE_FILTER = f"OpenSimEDA projects (*{FILE_SUFFIX})"
_ALL_FILES = " ".join(dict.fromkeys(f"*{suffix}" for item in FORMATS for suffix in item.suffixes))
_OPEN_FILTER = ";;".join([
    f"All circuits (*{FILE_SUFFIX} {_ALL_FILES})", _FILE_FILTER, *(item.file_filter for item in FORMATS)
])  # fmt: skip
_QUICK_PARTS = (("ground", "G"), ("resistor", "R"), ("capacitor", "C"), ("inductor", "L"), ("diode", "D"), ("npn", "Q"),
                ("nmos", ""), ("voltage", "V"), ("current", "I"))  # fmt: skip
_STATE_VERSION = 3
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
EXAMPLE_NAMES = {
    "kicad": "KiCad", "ltspice": "LTspice", "micro-cap": "Micro-Cap", "multisim": "Multisim netlists", "opensimeda": "OpenSimEDA",
    "qspice": "QSPICE", "qucs-s": "Qucs-S", "spice": "SPICE netlists",
}  # fmt: skip
_MODEL_FILTER = "Model files (*.lib *.mod *.sub *.cir *.sp *.spice *.txt *.inc *.ckt);;All files (*)"

_STATE_TEXTS = {
    SimulationState.IDLE: "Ready",
    SimulationState.READY: "Starting",
    SimulationState.RUNNING: "Running",
    SimulationState.PAUSED: "Paused",
    SimulationState.FINISHED: "Finished",
    SimulationState.FAILED: "Failed",
}


def _writer(data: bytes) -> Callable[[Path], None]:
    """Return what writes a file with these contents."""

    def write(path: Path) -> None:
        try:
            path.write_bytes(data)
        except OSError as exc:
            raise ReportError(f"Cannot write {path}: {exc.strerror}. Is it open in another program?") from exc

    return write


def can_open(path: Path) -> bool:
    """Tell whether the program can open a file, judged by its name."""
    return path.suffix.lower() in (FILE_SUFFIX, *RESULT_SUFFIXES) or any(path.suffix.lower() in item.suffixes for item in FORMATS)


class MainWindow(QMainWindow):
    """The application window.

    Args:
        settings: Where layout and theme are remembered.
        engine: A simulation engine; one with the default library if omitted.
            The window shuts it down when it closes.
    """

    def __init__(
        self, settings: QSettings, engine: SimulationEngine | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self.shortcuts = Shortcuts(settings)
        self.document = Document(self)
        self.engine = engine or SimulationEngine(parent=self)
        self.simulation = SimulationController(self.document, self.engine, self)
        if limit := int(str(settings.value("processors", 0))):
            set_processors(limit)
        self.theme = THEMES.get(str(settings.value("theme", DARK.name)), DARK)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setMovable(True)
        self.setCentralWidget(self.tabs)
        self.parts = Library()
        self.model_index = ModelIndex(user_folder() / "index.sqlite")
        self._index_worker: IndexWorker | None = None
        self.library = LibraryPanel(self.theme, self.parts, self.model_index)
        self.project_tree = ProjectPanel(self.document)
        self.properties = PropertiesPanel(self.parts)
        self.log = LogPanel(self.theme)
        self.waveforms = WaveformPanel(self.theme)
        self.console = ConsolePanel(self.document, settings, self.theme)
        self.guard = CodeGuard(settings, self)
        self.simulation.may_run = self.guard.may_run
        self._script_results: dict[str, TableDataset] = {}  # what scripts have plotted, by title
        self._opened_results: list[Dataset] = []  # from files
        self.remote = RemoteControl(self.document, self.simulation, self)
        self.instruments = InstrumentManager(self, self.document, self.simulation, self.theme, self.simulation.restart, self._export_instrument)
        self.steady = OperatingPointFollower(self.document, self.simulation, self.instruments.background, self)
        self.live_display = LiveDisplay(
            self.document, self.simulation, lambda: [view.schematic for view in self.views()], self
        )
        self._docks = [
            self._add_dock("Library", self.library, Qt.DockWidgetArea.LeftDockWidgetArea),
            self._add_dock("Project", self.project_tree, Qt.DockWidgetArea.LeftDockWidgetArea),
            self._add_dock("Properties", self.properties, Qt.DockWidgetArea.RightDockWidgetArea),
            self._add_dock("Simulation Log", self.log, Qt.DockWidgetArea.BottomDockWidgetArea),
            self._add_dock("Waveforms", self.waveforms, Qt.DockWidgetArea.BottomDockWidgetArea),
            self._add_dock("Python", self.console, Qt.DockWidgetArea.BottomDockWidgetArea),
        ]
        self.tabifyDockWidget(self._docks[3], self._docks[4])
        self.tabifyDockWidget(self._docks[4], self._docks[5])
        self._docks[3].raise_()
        self._part_actions: list[tuple[QAction, str]] = []
        self._create_actions()
        self._create_status_bar()
        self._log_bridge = LogBridge(self)
        self._log_bridge.record_logged.connect(self.log.add)
        logging.getLogger().addHandler(self._log_bridge.handler)

        self._connect()
        self.resize(1360, 860)
        self.resizeDocks(self._docks[:3], [250, 250, 270], Qt.Orientation.Horizontal)
        self.resizeDocks([self._docks[3]], [260], Qt.Orientation.Vertical)
        self._default_state = self.saveState(_STATE_VERSION)
        self._restore_layout()
        self.manual: ManualWindow | None = None
        self.set_theme(self.theme)
        self._rebuild_tabs()
        self._update_title()
        self._on_state(self.simulation.state)
        self.backup_folder = user_folder() / "backup"
        self.autosave = Autosave(self.document, self.backup_folder, self.console.store, self)
        for problem in self.parts.errors:
            self.log.add(f"Library: {problem}", Severity.WARNING)

    # -- construction -------------------------------------------------------------- #

    def _add_dock(self, title: str, content: QWidget, area: Qt.DockWidgetArea) -> QDockWidget:
        dock = QDockWidget(title, self)
        dock.setObjectName(title)
        dock.setWidget(content)
        self.addDockWidget(area, dock)
        return dock

    def _action(
        self, text: str, slot: Callable[[], object], shortcut: QKeySequence | QKeySequence.StandardKey | str = "",
        tip: str = "", on_canvas: bool = False, on_graph: bool = False,
    ) -> QAction:  # fmt: skip
        action = QAction(text, self)
        action.triggered.connect(lambda _checked=False: slot())
        if shortcut:
            action.setShortcut(shortcut)
        if on_canvas or on_graph:
            # So that, for example, Ctrl+C still copies from the log, and C means one thing here and another there.
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.setProperty("place", "sheet" if on_canvas else "graph")
            (self.tabs if on_canvas else self.waveforms).addAction(action)
        self.shortcuts.add(action, tip)
        return action

    def _on_scene(self, operation: Callable[[SchematicScene], object]) -> Callable[[], None]:
        def run() -> None:
            if (view := self.current_view) is not None:
                operation(view.schematic)
                view.setFocus()

        return run

    def _create_actions(self) -> None:
        keys = QKeySequence.StandardKey
        act, on = self._action, self._on_scene
        self.new_action = act("&New", self.new_project, keys.New)
        self.open_action = act("&Open\u2026", self.open_project, keys.Open)
        self.save_action = act("&Save", self.save, keys.Save)
        self.save_as_action = act("Save &As\u2026", self.save_as, "Ctrl+Shift+S")
        self.undo_action = self.document.undo_stack.createUndoAction(self, "&Undo")
        self.undo_action.setShortcut(keys.Undo)
        self.undo_action.setText("&Undo")
        self.shortcuts.add(self.undo_action, "Undo")
        self.redo_action = self.document.undo_stack.createRedoAction(self, "&Redo")
        self.redo_action.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        self.redo_action.setText("&Redo")
        self.shortcuts.add(self.redo_action, "Redo")
        self.select_action = act("&Select", on(lambda scene: scene.set_tool()), "", "Select and move")
        self.wire_action = act("&Wire", on(lambda scene: scene.start_wire()), "W", "Draw a wire", on_canvas=True)
        self.bus_action = act("&Bus", on(lambda scene: scene.start_bus()), "B", "Draw a bus, which stands for many nets", on_canvas=True)
        self.label_action = act("&Label\u2026", self.place_label, "N", "Name a net or a bus, or place a port", on_canvas=True)
        self.text_action = act("&Text\u2026", self.place_text, "T", "Place a SPICE directive or a comment", on_canvas=True)
        for tool_action in (self.select_action, self.wire_action, self.bus_action):
            tool_action.setCheckable(True)
        self.run_action = act("\u25b6 &Run", self.run, "F5", "Run the analyses on the sheet")
        self.realtime_action = act("\u25b6 Real &time", self.run_realtime, "F6", "Simulate continuously")
        self.pause_action = act("&Pause", self.simulation.toggle_pause, "F7", "Pause or continue")
        self.stop_action = act("S&top", self.simulation.stop, "Shift+F5", "Stop the simulation")
        self.setup_action = act("Set &Up Analysis\u2026", self.set_up_analysis, "F4", "Choose what to simulate")
        self.probe_action = act("Pro&be", self.start_probe, "P", "Click wires and components to plot them", on_canvas=True)
        self.probe_action.setCheckable(True)
        self.op_action = act("Show &Operating Point", self._show_operating_point, "O",
                             "Write voltages and currents on the sheet", on_canvas=True)  # fmt: skip
        self.op_action.setCheckable(True)
        self.check_action = act("&Check Circuit", self.check_circuit, "F8", "Look for mistakes in the circuit")
        self.doctor_action = act("Convergence &Doctor", self._apply_doctor, "",
                                 "Try other settings when a simulation does not converge")  # fmt: skip
        self.doctor_action.setCheckable(True)
        self.doctor_action.setChecked(str(self._settings.value("doctor", "true")) == "true")
        self._apply_doctor()
        self.fit_action = act("&Fit", self._fit, "F", "Show the whole sheet", on_canvas=True)
        self.zoom_area_action = act("Zoom &Area", self._zoom_area, "Z", "Drag a box around the part of the sheet to see", on_canvas=True)
        graph = self.waveforms
        self.graph_actions = [
            act("Graph: Cursors", graph.cursor_box.toggle, "C", "Show or hide the cursors", on_graph=True),
            act("Graph: Fit", graph.fit, "F", "Show all data", on_graph=True),
            act("Graph: Zoom Area", graph.zoom_button.toggle, "Z", "Drag a box around the part of the graph to see", on_graph=True),
        ]

        menus = self.menuBar()
        file_menu = menus.addMenu("&File")
        file_menu.addActions([self.new_action, self.open_action, self.save_action, self.save_as_action])
        self.examples_menu = file_menu.addMenu("Open E&xample")
        self.examples_menu.aboutToShow.connect(self._fill_examples_menu)
        file_menu.addSeparator()
        self.open_results_action = act("Open Resul&ts\u2026", self.open_results, "", "Show the results in a .raw or .qraw file")
        self.save_results_action = act("Save Res&ults\u2026", self.save_results, "", "Save all signals of the last simulation as a .raw file")
        self.close_results_action = act("&Close Opened Results", self.close_results, "", "Let go of the result files that are open")
        self.close_results_action.setEnabled(False)
        file_menu.addActions([self.open_results_action, self.save_results_action, self.close_results_action])
        file_menu.addSeparator()
        file_menu.addActions([
            act("Open Plot Settin&gs\u2026", self.open_plot_settings, "", "Show the curves that a .plt file from LTspice names"),
            act("Save Plot Setti&ngs\u2026", self.save_plot_settings, "", "Save the graph on display as a .plt file for LTspice"),
        ])
        file_menu.addSeparator()
        self.export_menu = file_menu.addMenu("&Export")
        for item in (item for item in FORMATS if item.export is not None):
            self.export_menu.addAction(act(f"{item.name}\u2026", lambda item=item: self.export(item)))  # type: ignore[misc]
        self.export_menu.addSeparator()
        self.export_menu.addAction(act("Picture of &Sheet\u2026", self.export_sheet, "", "Save the sheet as SVG, PDF, PNG or BMP"))
        self.export_menu.addAction(act("Picture of &Graph\u2026", self.export_graph, "", "Save the graph as PNG, BMP, SVG or PDF"))
        self.export_menu.addAction(act("Graph &Data (CSV)\u2026", self.export_data, "", "Save the computed curves as numbers"))
        self.export_menu.addAction(act("&Measurements (CSV)\u2026", self.export_measurements, "", "Save the figures of .meas for each run"))
        self.report_action = act("&Report\u2026", self.export_report, "", "Save drawing, graph and measurements as PDF or HTML")
        self.production_action = act("Parts and &Board\u2026", self.show_production, "", "List what to buy, and save a netlist for a circuit board")
        self.print_action = act("&Print\u2026", self.print_picture, keys.Print, "Print the sheet, or the graph if that was used last")
        file_menu.addActions([self.report_action, self.production_action, self.print_action])
        file_menu.addSeparator()
        file_menu.addAction(act("E&xit", self.close, keys.Quit))

        self.edit_menu = menus.addMenu("&Edit")
        self.edit_menu.addActions([self.undo_action, self.redo_action])
        self.edit_menu.addSeparator()
        self.edit_menu.addActions([
            act("Cu&t", on(lambda scene: scene.cut_selection()), keys.Cut, on_canvas=True),
            act("&Copy", on(lambda scene: scene.copy_selection()), keys.Copy, on_canvas=True),
            act("&Paste", self._paste, keys.Paste, on_canvas=True),
            act("D&uplicate", on(lambda scene: scene.duplicate_selection()), "Ctrl+D", on_canvas=True),
            act("&Delete", on(lambda scene: scene.delete_selection()), keys.Delete, on_canvas=True),
            act("Select &All", on(lambda scene: scene.select_all()), keys.SelectAll, on_canvas=True),
        ])  # fmt: skip
        self.edit_menu.addSeparator()
        self.rotate_action = act("&Rotate", on(lambda scene: scene.rotate()), "Ctrl+R", on_canvas=True)
        self.mirror_action = act("&Mirror", on(lambda scene: scene.flip()), "E", on_canvas=True)
        self.move_action = act("Mo&ve Without Wires", on(lambda scene: scene.start_move()), "M",
                               "Tear the selection off its wires. Holding Alt while dragging does the same", on_canvas=True)  # fmt: skip
        self.edit_value_action = act("Edit &Value", self.edit_value, "F2", "Change the main text of the selected item on the sheet",
                                     on_canvas=True)  # fmt: skip
        self.edit_menu.addActions([self.rotate_action, self.mirror_action, self.move_action, self.edit_value_action])
        self.highlight_action = act("&Highlight Net", self.highlight_net, "H",
                                    "Mark the net under the mouse on the whole sheet, or unmark it", on_canvas=True)  # fmt: skip
        self.pins_to_bus_action = act("&Open Pins to Bus\u2026", self.connect_to_bus, "",
                                      "Name the open pins of the selected parts after the nets of a bus")  # fmt: skip
        self.edit_menu.addSeparator()
        self.edit_menu.addAction(self.highlight_action)
        copy_menu = self.edit_menu.addMenu("Copy P&icture")
        copy_menu.addAction(act("Copy Picture of &Sheet", self.copy_sheet, "", "Put the sheet on the clipboard, as vectors and as dots"))
        copy_menu.addAction(act("Copy Picture of &Graph", self.copy_graph, "", "Put the graph on the clipboard, as vectors and as dots"))
        self.edit_menu.addAction(act("&Keyboard Shortcuts\u2026", self.edit_shortcuts))

        place_menu = menus.addMenu("&Place")
        place_menu.addActions([self.wire_action, self.bus_action, self.label_action, self.text_action, self.pins_to_bus_action])
        place_menu.addSeparator()
        for name, key in _QUICK_PARTS:
            title = BUILTIN_SYMBOLS[name].description or name
            action = act(title, lambda name=name: self.place_symbol(name), key, on_canvas=True)  # type: ignore[misc]
            self._part_actions.append((action, name))
            place_menu.addAction(action)
        place_menu.addSeparator()
        self.block_menu = place_menu.addMenu("Sheet &Block")
        self.block_menu.aboutToShow.connect(self._fill_block_menu)
        self.code_action = act("&Code Block\u2026", self.new_code_block, "", "Write a block in Python, C, C++, Verilog or Verilog-A")
        self.edit_code_action = act("&Edit Code\u2026", self.edit_code, "", "Change the code of the selected block")
        place_menu.addAction(self.code_action)

        models_menu = menus.addMenu("&Models")
        self.import_model_action = act("&Import Model\u2026", self.import_model, "", "Use a model from a SPICE file")
        self.online_action = act("&Online Library\u2026", self.open_online_library, "", "Fetch a collection of models from GitHub")
        self.make_model_action = act("&Make Model\u2026", self.make_model, "", "Make a model from data-sheet figures")
        self.index_action = act("Inde&x Model Folder\u2026", self.index_folder, "", "Make a folder of model files searchable")
        models_menu.addActions([self.import_model_action, self.online_action, self.make_model_action, self.index_action])
        models_menu.addSeparator()
        self.new_symbol_action = act("New &Symbol\u2026", self.new_symbol, "", "Draw a symbol of your own")
        self.edit_symbol_action = act("&Edit Symbol\u2026", self.edit_symbol, "", "Change the drawing of the selected part")
        models_menu.addActions([self.new_symbol_action, self.edit_symbol_action])

        sheet_menu = menus.addMenu("&Sheet")
        sheet_menu.addAction(act("&New Sheet\u2026", self.add_sheet))
        sheet_menu.addAction(act("&Remove Sheet", self.remove_sheet))
        sheet_menu.addSeparator()
        sheet_menu.addAction(act("&Lock Block\u2026", self.lock_block, "", "Hide what is inside the selected block behind a password"))
        sheet_menu.addAction(act("&Unlock Block\u2026", self.unlock_block, "", "Show what is inside the selected block again"))

        simulate_menu = menus.addMenu("Si&mulate")
        simulate_menu.addAction(self.setup_action)
        simulate_menu.addActions([self.run_action, self.realtime_action, self.pause_action, self.stop_action])
        simulate_menu.addSeparator()
        simulate_menu.addActions([self.probe_action, self.op_action])
        simulate_menu.addSeparator()
        simulate_menu.addActions([self.check_action, self.doctor_action])
        self.optimize_action = act("&Find Component Values\u2026", self.optimize, "", "Search for values that meet your goals")
        simulate_menu.addAction(self.optimize_action)
        self.processors_action = act("Pr&ocessor Use\u2026", self.set_processor_use, "", "Choose how many processor cores to use")
        self.remote_action = act("Allow Pro&grams to Connect", self._apply_remote, "",
                                 "Let other programs on this computer change values, simulate and read results")  # fmt: skip
        self.remote_action.setCheckable(True)
        simulate_menu.addActions([self.processors_action, self.remote_action])
        simulate_menu.addSeparator()
        simulate_menu.addAction(act("Show &Netlist", self.show_netlist))
        simulate_menu.addAction(act("&Clear Log", self.log.clear_log))

        view_menu = menus.addMenu("&View")
        view_menu.addActions([self.fit_action, self.zoom_area_action])
        zoom_in = act("Zoom &In", lambda: self._zoom(1.25), keys.ZoomIn)
        zoom_in.setShortcuts([QKeySequence("Ctrl++"), QKeySequence("Ctrl+=")])  # one of them needs no Shift on every keyboard
        self.shortcuts.add(zoom_in)
        view_menu.addAction(zoom_in)
        view_menu.addAction(act("Zoom &Out", lambda: self._zoom(0.8), keys.ZoomOut))
        view_menu.addSeparator()
        self.snap_action = act("&Snap to Grid", self._apply_grid)
        self.snap_action.setCheckable(True)
        self.snap_action.setChecked(True)
        view_menu.addAction(self.snap_action)
        grid_menu = view_menu.addMenu("&Grid")
        self._grid_group = QActionGroup(self)
        for size in (5, 10, 20, 50):
            action = act(str(size), self._apply_grid)
            action.setCheckable(True)
            action.setChecked(size == 10)
            action.setData(size)
            self._grid_group.addAction(action)
            grid_menu.addAction(action)
        self.graphics_action = act("Use Graphics &Card", self._apply_graphics, "", "Turn it off if the drawing looks wrong")
        self.graphics_action.setCheckable(True)
        self.graphics_action.setChecked(str(self._settings.value("graphics", "true")) == "true")
        view_menu.addAction(self.graphics_action)
        view_menu.addSeparator()
        theme_group = QActionGroup(self)
        self.theme_actions: dict[str, QAction] = {}
        for theme in THEMES.values():
            action = act(f"{theme.name.title()} Mode", lambda theme=theme: self.set_theme(theme))  # type: ignore[misc]
            action.setCheckable(True)
            theme_group.addAction(action)
            view_menu.addAction(action)
            self.theme_actions[theme.name] = action
        view_menu.addSeparator()
        view_menu.addActions([dock.toggleViewAction() for dock in self._docks])
        view_menu.addAction(act("Reset &Layout", lambda: self.restoreState(self._default_state, _STATE_VERSION)))

        help_menu = menus.addMenu("&Help")
        self.help_action = act("&Help", self.show_help, "F1", "Read about what is under the mouse")
        self.help_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)  # also in the windows of the instruments
        self.test_action = act("Open &Test Circuit", self.open_test_circuit, "", "Open a small circuit that shows what the selected part does")
        help_menu.addActions([self.help_action, act("&Contents", lambda: self.explain("start")), self.test_action])
        help_menu.addSeparator()
        help_menu.addAction(act("Pack &Error Report\u2026", self.pack_error_report, "", "Save what is needed to find a mistake in the program"))
        help_menu.addAction(act("&About", self.show_about))

        main_bar = self._add_toolbar("Main")
        main_bar.addActions([self.new_action, self.open_action, self.save_action])
        main_bar.addSeparator()
        main_bar.addActions([self.undo_action, self.redo_action])
        main_bar.addSeparator()
        main_bar.addActions([self.select_action, self.wire_action, self.label_action, self.text_action])
        main_bar.addSeparator()
        main_bar.addActions([self.zoom_area_action, self.fit_action])
        parts_bar = self._add_toolbar("Parts")
        parts_bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        parts_bar.addActions([action for action, _ in self._part_actions])
        self.addToolBarBreak()
        run_bar = self._add_toolbar("Simulation")
        run_bar.addActions([self.setup_action, self.run_action])
        run_bar.addSeparator()
        run_bar.addActions([self.realtime_action, self.pause_action, self.stop_action])
        self.step_field = self._value_field("10u", "Largest time step in seconds; sets the resolution")
        self.speed_field = self._value_field("0.1", "Simulated seconds per real second")
        run_bar.addWidget(QLabel("Step"))
        run_bar.addWidget(self.step_field)
        run_bar.addWidget(QLabel("Speed"))
        run_bar.addWidget(self.speed_field)
        run_bar.addSeparator()
        run_bar.addActions([self.probe_action, self.op_action])

    def _add_toolbar(self, title: str) -> QToolBar:
        bar = QToolBar(title, self)
        bar.setObjectName(f"{title} toolbar")
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.addToolBar(bar)
        return bar

    @staticmethod
    def _value_field(text: str, tip: str) -> QLineEdit:
        field = QLineEdit(text)
        field.setToolTip(tip)
        field.setFixedWidth(64)
        return field

    def _create_status_bar(self) -> None:
        self._state_label, self._position_label, self._zoom_label = TextLine(), QLabel(), QLabel()
        for label in (self._state_label, self._position_label, self._zoom_label):
            self.statusBar().addPermanentWidget(label)

    def _connect(self) -> None:
        document, simulation = self.document, self.simulation
        document.replaced.connect(self._rebuild_tabs)
        document.sheets_changed.connect(self._sync_tabs)
        document.undo_stack.cleanChanged.connect(self._update_title)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.library.symbol_chosen.connect(self.place_symbol)
        self.library.entry_chosen.connect(self.place_entry)
        self.library.remove_requested.connect(self.remove_part)
        self.library.edit_requested.connect(self.edit_part)
        self.library.test_requested.connect(self.open_test_of)
        self.properties.keep_requested.connect(self.keep_component)
        self.project_tree.sheet_activated.connect(self.show_sheet)
        self.project_tree.component_activated.connect(self.show_component)
        self.log.finding_requested.connect(self.show_finding)
        self.log.fix_requested.connect(self.apply_fix)
        self.log.help_requested.connect(lambda topic: self.explain(f"topic:{topic}"))
        simulation.findings_changed.connect(self._show_marks)
        simulation.log.connect(self.log.add)
        simulation.diagnostic.connect(self.log.add_diagnostic)
        simulation.state_changed.connect(self._on_state)
        simulation.planned.connect(self.waveforms.expect)
        simulation.results_changed.connect(self._on_results)
        simulation.progress.connect(self._on_progress)
        self.steady.changed.connect(self._update_probe)
        self.waveforms.picture_requested.connect(self.export_graph)
        self.waveforms.data_requested.connect(self.export_data)
        self.waveforms.message.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.instruments.message.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.live_display.message.connect(lambda text: self.log.add(text, Severity.WARNING))
        self.console.plotted.connect(self._show_script_plot)
        self.console.message.connect(lambda text: self.statusBar().showMessage(text, 8000))
        document.scripts_changed.connect(self._update_title)
        document.component_tuned.connect(self._update_title)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(200)
        self._status_timer.timeout.connect(self._show_time)

    # -- sheets ---------------------------------------------------------------------- #

    @property
    def current_view(self) -> SchematicView | None:
        """The canvas on display."""
        view = self.tabs.currentWidget()
        return view if isinstance(view, SchematicView) else None

    def views(self) -> list[SchematicView]:
        """All canvases."""
        widgets = (self.tabs.widget(index) for index in range(self.tabs.count()))
        return [widget for widget in widgets if isinstance(widget, SchematicView)]

    def _rebuild_tabs(self) -> None:
        self._script_results.clear()
        self._on_results()
        self._close_views(self.views())
        self._sync_tabs()
        self.tabs.setCurrentIndex(0)
        self._fit()
        self._update_title()
        if (view := self.current_view) is not None:
            view.setFocus()  # so that the keys for placing work at once

    def _close_views(self, views: Sequence[SchematicView]) -> None:
        # Quietly: the tab that comes to the front may be one whose sheet is gone too.
        with QSignalBlocker(self.tabs):
            for view in views:
                self.tabs.removeTab(self.tabs.indexOf(view))
                self.document.sheet_changed.disconnect(view.schematic._on_sheet_changed)
                view.release_graphics()
                view.schematic.deleteLater()
                view.deleteLater()

    def _sync_tabs(self) -> None:
        """Have one tab per sheet, the top level first."""
        sheets = self.document.project.sheets
        if stale := [view for view in self.views() if view.schematic.sheet_name not in sheets]:
            self._close_views(stale)
            self._on_tab_changed(self.tabs.currentIndex())
        present = {view.schematic.sheet_name for view in self.views()}
        root = self.document.project.root
        for name in sorted(sheets, key=lambda name: name != root):
            if name not in present:
                scene = SchematicScene(self.document, name, self.theme, self)
                view = SchematicView(scene)
                view.probe = self.simulation.probe
                view.annotate = self._annotations
                view.probe_dropped.connect(self._attach_probe)
                view.files_dropped.connect(self._take_files)
                view.find_symbol = self._library_symbol
                scene.probed.connect(self.plot_at)
                scene.message.connect(self.statusBar().showMessage)
                scene.tool_changed.connect(self._on_tool_changed)
                scene.activated.connect(self._activate_item)
                view.cursor_moved.connect(lambda x, y: self._position_label.setText(f"{x}, {y}"))
                view.zoom_changed.connect(lambda zoom: self._zoom_label.setText(f"{zoom:.0%}"))
                view.menu_requested.connect(self._show_context_menu)
                self.tabs.addTab(view, name)
        self._apply_grid()
        self._show_marks()

    def _annotations(self, scene: SchematicScene) -> list[tuple[QPointF, str]]:
        return [*self.simulation.annotations(scene), *self.instruments.probe_marks(scene)]

    def _attach_probe(self, payload: bytes, position: QPointF) -> None:
        if (view := self.current_view) is not None:
            self.instruments.attach_probe(view.schematic, payload, position)
            view.update_probe()

    def _on_tab_changed(self, _index: int) -> None:
        view = self.current_view
        self.properties.set_scene(view.schematic if view is not None else None)
        if view is not None:
            self._zoom_label.setText(f"{view.zoom:.0%}")
            self._on_tool_changed(view.schematic.tool.name)
        self._set_live()

    def show_sheet(self, name: str) -> SchematicView | None:
        """Bring a sheet to the front."""
        for view in self.views():
            if view.schematic.sheet_name == name:
                self.tabs.setCurrentWidget(view)
                return view
        return None

    def show_component(self, sheet: str, component_id: str) -> None:
        """Select a component and bring it into view."""
        view = self.show_sheet(sheet)
        if view is not None and (component := view.schematic.sheet.components.get(component_id)):
            view.schematic.select([component_id])
            view.show_position(component.position.x, component.position.y)

    def _sheet_of(self, component_id: str) -> str:
        """Return the sheet a component is on; the top level if it is gone."""
        project = self.document.project
        return next((name for name, sheet in project.sheets.items() if component_id in sheet.components), project.root)

    def show_finding(self, item: Diagnostic) -> None:
        """Bring the place of a mistake into view."""
        sheet = item.sheet or self._sheet_of(item.component_id or "")
        if item.component_id is not None:
            self.show_component(sheet, item.component_id)
        if (view := self.show_sheet(sheet)) is None:
            return
        if item.position is not None:
            view.show_position(item.position.x, item.position.y)
        elif item.component_id is None and item.nets and (net := view.schematic.connectivity.net_named(item.nets[0])) and net.pins:
            key, number = net.pins[0]
            at = view.schematic.sheet.components[key].pin_position(number)
            view.show_position(at.x, at.y)

    def apply_fix(self, fix: Fix) -> None:
        """Carry out a proposed correction. It can be undone."""
        name = fix.sheet or self._sheet_of(fix.component_id)
        try:
            with self.document.edit(name, fix.title) as sheet:
                apply_fix(sheet, fix)
        except (KeyError, ModelError) as exc:
            self.log.add(f"The correction could not be made: {exc}", Severity.WARNING)
            return
        self.statusBar().showMessage(f"Done: {fix.title}. Undo with Ctrl+Z.", 8000)

    # -- help ------------------------------------------------------------------------------ #

    def explain(self, key: str) -> None:
        """Show a page of the manual, such as what a mistake means and what to do about it."""
        if self.manual is None:
            self.manual = ManualWindow(self)
            self.manual.example_requested.connect(self.open_example_of)
        self.manual.open(key)
        self.manual.show()
        self.manual.raise_()
        self.manual.activateWindow()

    def show_help(self) -> None:
        """Show the page about what is under the mouse."""
        self.explain(self.help_key(QCursor.pos()))

    def help_key(self, position: QPoint) -> str:
        """Return the page about what is at a place on the screen."""
        widget = QApplication.widgetAt(position)
        if widget is None:
            return "start"
        if owner := self.instruments.owner_of(widget):
            return self._page_of(self.document.project.root_sheet.components[owner])
        view = self.current_view
        if view is not None and view.isAncestorOf(widget):
            place = view.mapToScene(view.viewport().mapFromGlobal(position))
            if (marks := [item.topic for item in view.marks_at(place) if item.topic]) and marks[0] is not None:
                return f"topic:{marks[0]}"
            item = view.schematic.item_at(place)
            sheet = view.schematic.sheet
            if item is not None and (part := sheet.components.get(item.item_id)) is not None:
                return self._page_of(part)
            if item is not None and (text := sheet.texts.get(item.item_id)) is not None and text.kind is TextKind.DIRECTIVE:
                return page_of_text(text.text)
            return "drawing"
        for dock, page in zip(self._docks, ("models", "blocks", "values", "start", "graph", "scripts"), strict=True):
            if dock.isAncestorOf(widget):
                key = self.library.key_at(position) if dock is self._docks[0] else ""
                symbol = self._library_symbol(key) if key else None
                return page if symbol is None else self._page_of(Component.create(symbol, "X1"))
        return "start"

    def _page_of(self, part: Component) -> str:
        return page_of_part(part, self._family(part)[1])

    def _family(self, part: Component) -> tuple[str, str]:
        """Return the category and the basic symbol of a part from the library."""
        known = self.parts[part.symbol.name] if part.symbol.name in self.parts else None
        return (known.category, known.symbol) if known is not None else ("", "")

    def open_example_of(self, key: str) -> None:
        """Open the circuit that goes with a page of the manual."""
        if (made := example_of(pages()[key])) is not None:
            self._open_test(made, key.removeprefix("part:").lstrip("."))

    def open_test_of(self, key: str) -> None:
        """Open a test circuit for a symbol or part of the library."""
        if (symbol := self._library_symbol(key)) is not None:
            self._test(Component.create(symbol, "X1"))

    def open_test_circuit(self) -> None:
        """Open a test circuit for the selected part."""
        if (part := self._selected_part()) is None:
            self.statusBar().showMessage("Select one part first.", 8000)
        else:
            self._test(part)

    def _test(self, part: Component) -> None:
        made = circuit_for(part, *self._family(part))
        if made is None:
            self.statusBar().showMessage(f"There is no test circuit for {part.value or part.symbol.name}.", 8000)
        else:
            self._open_test(made, f"Test of {part.value or part.symbol.name}")

    def _open_test(self, made: TestCircuit, title: str) -> None:
        if not self._may_discard():
            return
        self.document.import_project(made.project, title, is_spare=True)
        self.waveforms.clear_traces()
        for trace in made.traces:
            self.waveforms.add_trace(trace)
        self.activateWindow()
        if made.traces or not any(self.instruments.is_instrument(part) for part in made.project.root_sheet.components.values()):
            self.run()
            if made.traces:
                self._docks[4].show()
                self._docks[4].raise_()

    def _selected_part(self) -> Component | None:
        view = self.current_view
        chosen = [view.schematic.sheet.components.get(key) for key in view.schematic.selected_ids] if view is not None else []
        parts = [part for part in chosen if part is not None]
        return parts[0] if len(parts) == 1 else None

    def pack_error_report(self) -> bool:
        """Show the anonymous crash log, and save it with the circuit if the user wants that."""
        try:
            log = (user_folder() / "crash.log").read_text("utf-8", errors="replace")[-40_000:]
        except OSError:
            log = "There is no crash log.\n"
        messages = self.log.toPlainText()[-10_000:]
        report = anonymous(f"{system_text()}\n=== Messages\n{messages}\n\n=== Crash log\n{log}")
        dialog = ErrorReportDialog(report, any(sheet.components for sheet in self.document.project.sheets.values()), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        self.console.store()
        circuit = json.dumps(self.document.project.to_dict(), indent=1) if dialog.circuit_box.isChecked() else ""
        path = self._ask_path("Save Error Report", "OpenSimEDA error report", "ZIP files (*.zip)", ".zip")
        return path is not None and self._write_document(_writer(packed(dialog.text_field.toPlainText(), circuit)), path)

    def show_about(self) -> None:
        """Tell what the program is and under which terms it comes."""
        QMessageBox.about(self, "About OpenSimEDA", (
            "<h3>OpenSimEDA</h3><p>Schematic capture and circuit simulation.</p>"
            "<p>Free software under the GNU Affero General Public License, version 3, without any warranty. See the file LICENSE.</p>"
            "<p>Simulates with ngspice. The window is made with Qt, PySide6 and PyQtGraph. Models of parts keep the "
            "terms of whoever made them.</p>"
        ))  # fmt: skip

    # -- backups ------------------------------------------------------------------------------ #

    def offer_backups(self) -> bool:
        """Offer unsaved work that a crash has left. Returns whether some was opened."""
        backups = left_backups(self.backup_folder)
        if not backups:
            return False
        dialog = RecoveryDialog(backups, self)
        backup = dialog.chosen if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        if backup is None:
            return False
        try:
            self.document.recover(backup.project(), backup.path, backup.title)
        except (OSError, ModelError) as exc:
            QMessageBox.critical(self, "Recover Unsaved Work", str(exc))
            return False
        self._update_title()
        self.autosave.run()
        if self.autosave.file.is_file():  # not before the new one is there
            forget(backup)
        self.log.add(f"Opened the backup of {backup.title} from {backup.when:%Y-%m-%d %H:%M}. Save it to keep it.", Severity.INFO)
        return True

    # -- locked blocks ---------------------------------------------------------------------------- #

    def lock_block(self) -> bool:
        """Lock the selected block, and all that stand for the same sheet."""
        part = self._selected_part()
        if part is None or part.symbol.kind is not SymbolKind.BLOCK:
            self.statusBar().showMessage("Select a sheet block first.", 8000)
            return False
        dialog = LockDialog(part.sheet, self)
        password = dialog.password_field.text() if dialog.exec() == QDialog.DialogCode.Accepted else ""
        dialog.deleteLater()
        if not password:
            return False
        return self._exchange("Lock Block", lambda: lock(self.document.project, part.sheet, password))

    def unlock_block(self) -> bool:
        """Turn the selected locked block into a sheet again."""
        part = self._selected_part()
        if part is None or not is_locked(part):
            self.statusBar().showMessage("Select a locked block first.", 8000)
            return False
        text, accepted = QInputDialog.getText(self, "Unlock Block", "Password", QLineEdit.EchoMode.Password)
        return accepted and self._exchange("Unlock Block", lambda: unlock(self.document.project, part, text))

    def _exchange(self, title: str, make: Callable[[], Project]) -> bool:
        try:
            project = make()
        except LockError as exc:
            QMessageBox.warning(self, title, f"{str(exc)[:1].upper()}{str(exc)[1:]}.")
            return False
        self.document.exchange(project, title)
        return True

    # -- parts and boards --------------------------------------------------------------------------- #

    def show_production(self) -> None:
        """Show what has to be bought, and save it."""
        dialog = ProductionDialog(self.document, self._save_parts_list, self._save_board, self)
        dialog.exec()
        dialog.deleteLater()

    def _save_parts_list(self, assembly: Assembly) -> bool:
        rows, style = parts_list(assembly), DECIMAL_COMMA if QLocale.system().decimalPoint() == "," else PLAIN
        path = self._ask_path("Save Parts List", f"{self.document.title} parts", "Excel (*.xlsx);;CSV (*.csv)", ".xlsx")
        if path is None:
            return False
        data = parts_csv(rows, style) if path.suffix.lower() == ".csv" else parts_xlsx(rows)
        return self._write_document(_writer(data), path)

    def _save_board(self, assembly: Assembly, item: BoardFormat) -> bool:
        path = self._ask_path(f"Save {item.name}", self.document.title, f"{item.name} (*{item.suffix})", item.suffix)
        return path is not None and self._write_document(_writer(item.write(assembly).encode("utf-8")), path)

    # -- marks ------------------------------------------------------------------------------------------ #

    def _show_marks(self) -> None:
        for view in self.views():
            if view.schematic.sheet_name in self.document.project.sheets:  # else its tab is about to close
                view.set_marks(self.simulation.findings)

    def check_circuit(self) -> None:
        """Look for mistakes and list them in the log."""
        self._docks[3].show()
        self._docks[3].raise_()
        self.simulation.check()

    def _apply_doctor(self) -> None:
        self.simulation.doctor_enabled = self.doctor_action.isChecked()
        self._settings.setValue("doctor", "true" if self.doctor_action.isChecked() else "false")

    def _activate_item(self, item_id: str) -> None:
        """Open what was double-clicked: a child sheet, an instrument, or the properties."""
        view = self.current_view
        component = view.schematic.sheet.components.get(item_id) if view is not None else None
        if component is not None and component.symbol.kind is SymbolKind.BLOCK and self.show_sheet(component.sheet):
            return
        if view is not None and component is not None and self.instruments.is_instrument(component):
            self.instruments.open(view.schematic.sheet_name, item_id)
            return
        if component is not None and is_code(component):
            self.edit_code(component)
            return
        if component is not None and is_locked(component):
            self.statusBar().showMessage(f"{component.reference} is locked. Sheet > Unlock Block opens it with the password.", 8000)
            return
        if view is not None and component is None and view.edit_text(item_id):
            return
        self._docks[2].show()
        self.properties.focus_main_field()

    def new_code_block(self) -> None:
        """Write a block of code, and place it."""
        dialog = CodeDialog(self.theme, parent=self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        made = dialog.component
        dialog.deleteLater()
        if accepted and made is not None and (view := self.current_view) is not None:
            view.schematic.start_copy(made)
            view.setFocus()

    def edit_code(self, component: Component | None = None) -> None:
        """Change the code of a block; of the selected one if none is given."""
        view = self.current_view
        if view is None:
            return
        if component is None:
            chosen = [view.schematic.sheet.components.get(key) for key in view.schematic.selected_ids]
            component = next((part for part in chosen if part is not None and is_code(part)), None)
        if component is None:
            self.statusBar().showMessage("Select a code block first.", 8000)
            return
        dialog = CodeDialog(self.theme, component, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        made = dialog.component
        dialog.deleteLater()
        if accepted and made is not None:
            view.schematic.update_item(component.id, "Edit code", lambda part: update_block(part, made))

    def edit_value(self) -> None:
        """Edit the main text of the selected item where it stands."""
        view = self.current_view
        ids = view.schematic.selected_ids if view is not None else []
        if view is None or len(ids) != 1 or not view.edit_text(ids[0], "value"):
            self.statusBar().showMessage("Select one part, label or text first.", 8000)

    def highlight_net(self) -> None:
        """Mark the net under the mouse, or unmark it if it is marked."""
        if (view := self.current_view) is None:
            return
        place = view.cursor_position()
        net = view.schematic.net_at(place) if place is not None else None
        view.highlight(None if net is None or net.name == view.highlighted else net)

    def connect_to_bus(self) -> None:
        """Ask for a bus, and name the open pins of the selected parts after its nets."""
        view = self.current_view
        if view is None or not view.schematic.selected_ids:
            self.statusBar().showMessage("Select the parts first.", 8000)
            return
        buses = [bus.name for bus in view.schematic.connectivity.buses if bus.name]
        text = "The open pins get the names of its nets, in order. DATA[7..0] counts down."
        name, accepted = QInputDialog.getText(self, "Open Pins to Bus", text, text=buses[0] if buses else "DATA[0..7]")
        if accepted:
            view.schematic.name_open_pins(name.strip())

    def edit_shortcuts(self) -> None:
        """Let the user change the keys."""
        ShortcutDialog(self.shortcuts, self).exec()

    def add_sheet(self) -> None:
        """Ask for a name and add an empty sheet."""
        name, accepted = QInputDialog.getText(self, "New Sheet", "Sheet name")
        if accepted and name.strip():
            try:
                self.document.add_sheet(name.strip())
            except ModelError as exc:
                QMessageBox.warning(self, "New Sheet", str(exc))
                return
            self.show_sheet(name.strip())

    def remove_sheet(self) -> None:
        """Remove the sheet on display. This can be undone."""
        if (view := self.current_view) is not None:
            try:
                self.document.remove_sheet(view.schematic.sheet_name)
            except ValueError as exc:
                self.statusBar().showMessage(f"{str(exc)[:1].upper()}{str(exc)[1:]}.")

    # -- editing ------------------------------------------------------------------------ #

    def place_symbol(self, name: str) -> None:
        """Start placing a symbol or part of the library, given its key there."""
        if (symbol := self._library_symbol(name)) is not None:
            self._on_scene(lambda scene: scene.start_component(symbol))()

    def _library_symbol(self, key: str) -> SymbolDef | None:
        try:
            return self.library.symbol(key)
        except LibraryError as exc:
            self.log.add(str(exc), Severity.ERROR)
            return None

    # -- models ------------------------------------------------------------------------- #

    def _take_files(self, paths: list[Path], place: QPointF) -> None:
        """Use files that were dropped on the sheet: models are placed, circuits opened."""
        path = paths[0]
        if len(paths) > 1:
            self.statusBar().showMessage(f"Only {path.name} was used. Drop one file at a time.", 8000)
        drawings = {FILE_SUFFIX, *(suffix for item in FORMATS for suffix in item.suffixes)} - {*FORMATS[0].suffixes}
        if path.suffix.lower() in drawings or self._is_circuit(path):
            if self._may_discard():
                self.load(path)
        else:
            self.import_model_file(path, place)

    @staticmethod
    def _is_circuit(path: Path) -> bool:
        """Tell if a netlist has parts of its own outside subcircuits."""
        if path.suffix.lower() not in FORMATS[0].suffixes:
            return False
        try:
            lines = decode_text(path.read_bytes()).splitlines()
        except OSError:
            return False
        depth = 0
        for line in lines[1:]:  # the first is the title
            card = (line.split(None, 1) or [""])[0].lower()
            depth += (card == ".subckt") - (card == ".ends")
            if depth == 0 and card[:1].isalpha():
                return True
        return False

    def import_model(self) -> None:
        """Ask for a file and use a model from it."""
        name, _ = QFileDialog.getOpenFileName(self, "Import Model", self._folder(), _MODEL_FILTER)
        if name:
            self.import_model_file(Path(name))

    def import_model_file(self, path: Path, place: QPointF | None = None) -> None:
        """Let the user choose from the models in a file, and place it."""
        try:
            text = decode_text(path.read_bytes())
            found = definitions(text, is_strict=False)
            if not found:
                definitions(text)  # tells what is wrong, if anything is
                raise LibraryError("there is no .model or .subckt in it")
        except (OSError, LibraryError) as exc:
            QMessageBox.warning(self, "Import Model", f"{path.name} cannot be used.\n\n{exc}")
            return
        try:
            definitions(text)
        except LibraryError as exc:
            self.log.add(f"{path.name}: {exc}. That model was left out.", Severity.WARNING)
        dialog = ImportModelDialog(found, text, path.name, self.theme, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._use_part(dialog.part, dialog.keeps, place)

    def new_symbol(self) -> None:
        """Draw a symbol, and place it."""
        editor = SymbolEditor(self.theme, self.parts, parent=self)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self._use_part(editor.part, editor.keeps)

    def edit_part(self, name: str) -> None:
        """Change the symbol of one of the user's own parts."""
        try:
            editor = SymbolEditor(self.theme, self.parts, part=self.parts[name], parent=self)
        except LibraryError as exc:
            QMessageBox.warning(self, "Symbol Editor", str(exc))
            return
        if editor.exec() == QDialog.DialogCode.Accepted:
            self._use_part(editor.part, editor.keeps)

    def _symbol_to_edit(self) -> Component | None:
        view = self.current_view
        chosen = [view.schematic.sheet.components.get(key) for key in view.schematic.selected_ids] if view is not None else []
        parts = [part for part in chosen if part is not None]
        return parts[0] if len(parts) == 1 and can_edit(parts[0].symbol) else None

    def edit_symbol(self) -> None:
        """Change the drawing of the selected part, and of all others like it."""
        component = self._symbol_to_edit()
        if component is None:
            self.statusBar().showMessage("Select one part first. Instruments, blocks and interactive parts cannot be redrawn.", 8000)
            return
        editor = SymbolEditor(self.theme, self.parts, component, parent=self)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        if editor.keeps:
            try:
                self.parts.save(editor.part)
            except LibraryError as exc:
                QMessageBox.warning(self, "Library", str(exc))
                return
            self.library.rebuild()
        self.replace_symbol(component.symbol, editor.symbol)

    def replace_symbol(self, old: SymbolDef, new: SymbolDef) -> None:
        """Give all parts that have a symbol another one, as one step to undo."""
        stack, count = self.document.undo_stack, 0
        stack.beginMacro("Edit symbol")
        for name, sheet in self.document.project.sheets.items():
            if not any(part.symbol == old for part in sheet.components.values()):
                continue
            with self.document.edit(name, "Edit symbol") as present:
                for part in present.components.values():
                    if part.symbol == old:
                        own = part.value.casefold() in (model.casefold() for model in old.models)
                        part.value = new.default_value if part.value == old.default_value or own and new.models != old.models else part.value
                        part.symbol = new
                        count += 1
        stack.endMacro()
        self.statusBar().showMessage(f"The symbol of {count} part{'s' if count != 1 else ''} was changed. Undo with Ctrl+Z.", 8000)

    def make_model(self) -> None:
        """Make a model from figures, and place it."""
        dialog = MakeModelDialog(self.theme, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._use_part(dialog.part, dialog.keeps)

    def open_online_library(self) -> None:
        """Fetch and search collections of models on the internet, and place one."""
        dialog = OnlineDialog(self.theme, self.model_index, self._settings, parent=self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        entry = dialog.entry
        dialog.deleteLater()
        self.library.filter_field.textChanged.emit(self.library.filter_field.text())  # there may be more to find now
        if accepted and entry is not None:
            self.place_entry(entry)

    def place_entry(self, entry: IndexEntry) -> None:
        """Place a model of the indexed folder. The pins are asked for if they are not certain."""
        try:
            item, text = read_entry(entry)
        except LibraryError as exc:
            self.log.add(str(exc), Severity.ERROR)
            return
        if not item.is_subcircuit and suggest_symbol(item):
            self._use_part(part_from(item, text, ""), False)
            return
        dialog = ImportModelDialog([item], text, entry.path.name, self.theme, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._use_part(dialog.part, dialog.keeps)

    def _use_part(self, part: Part, keeps: bool, place: QPointF | None = None) -> None:
        try:
            symbol = part.symbol_def()
            if keeps:
                self.parts.save(part)
                self.library.rebuild()
        except LibraryError as exc:
            QMessageBox.warning(self, "Library", str(exc))
            return
        if (view := self.current_view) is not None:
            view.schematic.start_component(symbol)
            if place is not None:
                view.schematic.tool.press(place)
                view.schematic.set_tool()
            view.setFocus()

    def keep_component(self, component_id: str) -> None:
        """Save a placed component with its model in the user's library."""
        view = self.current_view
        component = view.schematic.sheet.components.get(component_id) if view is not None else None
        if component is None:
            return
        name, accepted = QInputDialog.getText(self, "Save to My Library", "Name of the part", text=component.value)
        if accepted and name.strip():
            try:
                self.parts.save(part_of(component, name.strip(), "My parts"))
            except LibraryError as exc:
                QMessageBox.warning(self, "Save to My Library", str(exc))
                return
            self.library.rebuild()
            self.statusBar().showMessage(f"{name.strip()} is in the library, under My parts", 8000)

    def remove_part(self, name: str) -> None:
        """Remove one of the user's own parts from the library, after asking."""
        question = f"Remove {name} from your library? Circuits that use it keep their copy of the model."
        if QMessageBox.question(self, "Remove Part", question) == QMessageBox.StandardButton.Yes:
            try:
                self.parts.remove(self.parts[name])
            except LibraryError as exc:
                QMessageBox.warning(self, "Remove Part", str(exc))
            self.library.rebuild()

    def index_folder(self) -> None:
        """Ask for a folder and make its models searchable, in the background."""
        if self._index_worker is not None:
            self.statusBar().showMessage("A folder is being indexed already.", 8000)
            return
        name = QFileDialog.getExistingDirectory(self, "Index Model Folder", self._folder())
        if name:
            self.start_index(Path(name))

    def start_index(self, folder: Path) -> None:
        """Index a folder in the background."""
        self._index_worker = worker = IndexWorker(self.model_index, folder, self)
        worker.progressed.connect(lambda done, count: self.statusBar().showMessage(f"Indexing models: file {done} of {count}"))
        worker.ended.connect(self._on_indexed)
        worker.finished.connect(self._forget_worker)
        worker.start()

    def _on_indexed(self, message: str, went_well: bool) -> None:
        self.statusBar().showMessage(message, 8000)
        self.log.add(message, Severity.INFO if went_well else Severity.ERROR)

    def _forget_worker(self) -> None:
        if self._index_worker is not None:
            self._index_worker.deleteLater()
            self._index_worker = None

    def _fill_block_menu(self) -> None:
        self.block_menu.clear()
        view = self.current_view
        here = view.schematic.sheet_name if view is not None else ""
        for name in self.document.project.sheets:
            if name not in (here, self.document.project.root):
                self.block_menu.addAction(name, lambda name=name: self.place_block(name))  # type: ignore[misc]
        if self.block_menu.isEmpty():
            self.block_menu.addAction("Add another sheet first").setEnabled(False)

    def place_block(self, sheet_name: str) -> None:
        """Start placing a block that stands for another sheet."""
        ports = self.document.project.sheets[sheet_name].ports()
        if not ports:
            self.statusBar().showMessage(f"{sheet_name} has no ports. Add labels of a port type to it first.")
            return
        left = [port.name for port in ports if port.port is not PortDirection.OUTPUT]
        right = [port.name for port in ports if port.port is PortDirection.OUTPUT]
        try:
            symbol = make_box_symbol(sheet_name, left, right, kind=SymbolKind.BLOCK)
        except (ModelError, ValueError) as exc:
            self.statusBar().showMessage(str(exc))
            return
        self._on_scene(lambda scene: scene.start_component(symbol, sheet_name))()

    def place_label(self) -> None:
        """Ask for a net label and start placing it."""
        dialog = LabelDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            name, port = dialog.values
            self._on_scene(lambda scene: scene.start_label(name, port))()

    def place_text(self) -> None:
        """Ask for a directive or comment and start placing it."""
        view = self.current_view
        dialog = TextDialog(self, self.theme, Names.of(view.schematic.sheet) if view is not None else None)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            text, kind = dialog.values
            self._on_scene(lambda scene: scene.start_text(text, kind))()

    def _paste(self) -> None:
        if (view := self.current_view) is not None:
            view.schematic.paste(view.cursor_position())

    def _on_tool_changed(self, name: str) -> None:
        self.select_action.setChecked(name == "select")
        self.wire_action.setChecked(name == "wire")
        self.bus_action.setChecked(name == "bus")
        self.probe_action.setChecked(name == "probe")

    def _show_context_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        view = self.current_view
        place = view.mapToScene(view.mapFromGlobal(position)) if view is not None else None
        signal = self.simulation.signal_at(view.schematic, place) if view is not None and place is not None else ""
        if signal:
            menu.addAction(f"Plot {signal}", lambda: self.plot(signal))
            menu.addSeparator()
        for item in view.marks_at(place) if view is not None and place is not None else []:
            for fix in item.fixes:
                menu.addAction(fix.title, lambda fix=fix: self.apply_fix(fix))  # type: ignore[misc]
            if item.topic:
                menu.addAction(f"Explain: {TOPICS[item.topic].title}", lambda topic=item.topic: self.explain(f"topic:{topic}"))  # type: ignore[misc]
            menu.addSeparator()
        net = view.schematic.net_at(place) if view is not None and place is not None else None
        if view is not None and (net is not None or view.highlighted):
            is_marked = net is None or net.name == view.highlighted
            title = f"Unmark {view.highlighted}" if is_marked else f"Highlight {net.name if net else ''}"
            menu.addAction(title, lambda: view.highlight(None if is_marked else net))
            menu.addSeparator()
        menu.addActions(self.edit_menu.actions()[3:-4])
        if view is not None:
            self._add_text_choices(menu, view.schematic)
            if any(key in view.schematic.sheet.components for key in view.schematic.selected_ids):
                menu.addAction(self.pins_to_bus_action)
        if self._symbol_to_edit() is not None:
            menu.addAction(self.edit_symbol_action)
        if view is not None and any(is_code(part) for key in view.schematic.selected_ids if (part := view.schematic.sheet.components.get(key))):
            menu.addAction(self.edit_code_action)
        if self._selected_part() is not None:
            menu.addAction(self.test_action)
        menu.exec(position)
        menu.deleteLater()

    @staticmethod
    def _add_text_choices(menu: QMenu, scene: SchematicScene) -> None:
        """Let the user choose what is written next to the selected parts."""
        parts = [scene.sheet.components[key] for key in scene.selected_ids if key in scene.sheet.components]
        names = list(dict.fromkeys(name for part in parts for name in choices(part)))
        if not names:
            return
        shown_menu = menu.addMenu("Show on S&heet")
        for name in names:
            is_shown = all(name in shown(part) for part in parts if name in choices(part))
            ids = [part.id for part in parts if name in choices(part)]

            def change(_checked: bool = False, name: str = name, is_shown: bool = is_shown, ids: list[str] = ids) -> None:
                def apply(sheet: Schematic) -> None:
                    for key in ids:
                        show(sheet.components[key], name, not is_shown)

                scene.apply(f"{'Hide' if is_shown else 'Show'} {name}", apply)

            action = shown_menu.addAction(name.capitalize() if name in ("reference", "value") else name)
            action.setCheckable(True)
            action.setChecked(is_shown)
            action.triggered.connect(change)

    # -- view ------------------------------------------------------------------------------ #

    def _fit(self) -> None:
        if (view := self.current_view) is not None:
            view.fit()

    def _zoom_area(self) -> None:
        if (view := self.current_view) is not None:
            view.start_area_zoom()
            view.setFocus()
            self.statusBar().showMessage("Drag a box around what you want to see. Esc cancels.", 8000)

    def _zoom(self, factor: float) -> None:
        if (view := self.current_view) is not None:
            view.zoom_by(factor)

    def _apply_grid(self) -> None:
        action = self._grid_group.checkedAction()
        for view in self.views():
            view.schematic.snap_enabled = self.snap_action.isChecked()
            view.schematic.grid = int(action.data()) if action is not None else view.schematic.grid
            view.viewport().update()

    def _apply_graphics(self) -> None:
        self._settings.setValue("graphics", "true" if self.graphics_action.isChecked() else "false")
        self.statusBar().showMessage("This takes effect the next time the program starts.", 8000)

    def set_theme(self, theme: Theme) -> None:
        """Switch between dark and light."""
        self.theme = theme
        application = QApplication.instance()
        if isinstance(application, QApplication):
            apply_theme(application, theme)
        for view in self.views():
            view.schematic.set_theme(theme)
        self.library.set_theme(theme)
        self.log.set_theme(theme)
        self.waveforms.set_theme(theme)
        self.console.set_theme(theme)
        self.instruments.set_theme(theme)
        if self.manual is not None:
            self.manual.set_theme(theme)
        for action, name in self._part_actions:
            action.setIcon(symbol_icon(BUILTIN_SYMBOLS[name], theme))
        self.theme_actions[theme.name].setChecked(True)
        self._settings.setValue("theme", theme.name)

    # -- simulation --------------------------------------------------------------------------- #

    def run(self) -> None:
        """Run the analyses on the sheet."""
        self.simulation.run()

    def run_realtime(self) -> None:
        """Start a continuous simulation with the settings of the toolbar."""
        try:
            step, speed = parse_spice_value(self.step_field.text()), parse_spice_value(self.speed_field.text())
        except ValueError as exc:
            self.log.add(f"Real-time settings: {exc}", Severity.ERROR)
            return
        self.simulation.start_realtime(step, speed)

    def set_up_analysis(self) -> None:
        """Ask for an analysis, and write it on the top-level sheet."""
        view = self.show_sheet(self.document.project.root)
        if view is None:
            return
        scene = view.schematic
        dialog = AnalysisDialog(scene.sheet.directives(), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        directives = [text for text in scene.sheet.texts.values() if text.kind is TextKind.DIRECTIVE]
        written = write_directive([text.text for text in directives], dialog.card, dialog.directive, dialog.is_alone)
        if written is None:
            scene.start_text(dialog.directive, TextKind.DIRECTIVE)
            return
        with self.document.edit(self.document.project.root, "Set up analysis"):
            for text, new in zip(directives, written):
                text.text = new

    def optimize(self) -> None:
        """Search for component values."""
        netlist = self.simulation.netlist()
        if netlist is not None and not self.guard.may_run(without_commands(netlist.lines)):
            return
        view, root = self.current_view, self.document.project.root_sheet
        ids = view.schematic.selected_ids if view is not None else []
        chosen = {root.components[key].reference for key in ids if key in root.components}
        dialog = OptimizeDialog(self.document, chosen, parent=self)
        dialog.exec()
        dialog.deleteLater()

    def start_probe(self) -> None:
        """Let the user pick signals on the sheet, or stop doing so."""
        view = self.current_view
        if view is not None and view.schematic.tool.name == "probe":
            view.schematic.set_tool()
        else:
            self._on_scene(lambda scene: scene.start_probe())()

    def plot_at(self, position: QPointF) -> None:
        """Plot the voltage or current at a place on the present sheet."""
        if (view := self.current_view) is None:
            return
        if signal := self.simulation.signal_at(view.schematic, position):
            self.plot(signal)
        elif view.schematic.sheet_name != self.document.project.root:
            self.statusBar().showMessage("Only signals of the top-level sheet can be plotted this way.")

    def plot(self, expression: str) -> None:
        """Add a trace to the waveform viewer and show it."""
        self._docks[4].show()
        self._docks[4].raise_()
        self.waveforms.add_trace(expression)

    def _show_operating_point(self) -> None:
        self.simulation.shows_operating_point = self.op_action.isChecked()
        self.steady.update()
        self._update_probe()

    def _on_results(self) -> None:
        self.waveforms.set_results([*self.simulation.datasets, *self._script_results.values(), *self._opened_results])
        self._update_probe()

    def set_processor_use(self) -> None:
        """Ask how many processor cores to use."""
        most = os.cpu_count() or 1
        text = f"Processor cores to use for sweeps and large circuits, from 1 to {most}.\n0 leaves one of them for other programs."
        count, is_accepted = QInputDialog.getInt(self, "Processor Use", text, int(str(self._settings.value("processors", 0))), 0, most)
        if is_accepted:
            self._settings.setValue("processors", count)
            set_processors(count)

    def _apply_remote(self) -> None:
        """Let other programs connect, or not any more."""
        if not self.remote_action.isChecked():
            self.remote.close()
            return
        try:
            self.remote.open(user_folder() / "server.json")
        except OSError as exc:
            self.remote_action.setChecked(False)
            self.log.add(f"Other programs cannot connect: {exc}", Severity.ERROR)
            return
        self.log.add("Programs of yours on this computer can now connect, until the window is closed. See core/client.py.", Severity.INFO)

    def open_results(self) -> None:
        """Ask for a result file, and show it in the waveform viewer."""
        filters = "Simulation results (*.raw *.qraw);;All files (*)"
        if path := QFileDialog.getOpenFileName(self, "Open Results", self._folder(), filters)[0]:
            self.load_results(Path(path))

    def load_results(self, path: Path) -> bool:
        """Show a result file next to the results of the simulation."""
        try:
            results = read_raw(path)
        except (OSError, ModelError) as exc:
            QMessageBox.critical(self, "Open Results", f"{path.name} could not be opened.\n\n{exc}")
            return False
        for data in [data for data in self._opened_results if data.source == path.name]:  # opened again
            self._opened_results.remove(data)
            data.close()
        self._opened_results += results
        self.close_results_action.setEnabled(True)
        self._on_results()
        self.waveforms.show_group(group_name(results[0]))
        self._docks[4].show()
        self._docks[4].raise_()
        signals = results[0].names()
        self.log.add(f"Opened {path}: {', '.join(signals[:20])}{', \u2026' if len(signals) > 20 else ''}", Severity.INFO)
        return True

    def open_plot_settings(self) -> None:
        """Ask for plot settings from LTspice, and use them."""
        if path := QFileDialog.getOpenFileName(self, "Open Plot Settings", self._folder(), "Plot settings from LTspice (*.plt)")[0]:
            self.load_plot_settings(Path(path))

    def load_plot_settings(self, path: Path) -> bool:
        """Show the curves that a file of plot settings names."""
        try:
            pages = read_plt(path)
        except (OSError, ModelError) as exc:
            QMessageBox.critical(self, "Open Plot Settings", f"{path.name} could not be opened.\n\n{exc}")
            return False
        self.waveforms.use_pages(pages)
        self.log.add(f"Plot settings from {path}: {', '.join(trace for page in pages for trace in page.traces)[:200]}", Severity.INFO)
        return True

    def save_plot_settings(self) -> bool:
        """Save what the waveform viewer shows as plot settings for LTspice."""
        page = self.waveforms.page()
        if page is None:
            self.statusBar().showMessage("There is no graph that LTspice could show. Run a simulation and add a trace first.", 8000)
            return False
        path = self._ask_path("Save Plot Settings", self.document.title, "Plot settings for LTspice (*.plt)", ".plt")
        if path is None:
            return False
        try:
            others = [other for other in read_plt(path) if other.kind != page.kind] if path.is_file() else []
        except (OSError, ModelError):
            others = []  # not plot settings, and the user has agreed to replace it
        try:
            write_plt(path, [page, *others])
        except OSError as exc:
            QMessageBox.critical(self, "Save Plot Settings", f"Cannot write {path}: {exc.strerror}")
            return False
        self.log.add(f"Saved the plot settings in {path}", Severity.INFO)
        return True

    def close_results(self) -> None:
        """Let go of all opened result files."""
        closed, self._opened_results = self._opened_results, []
        self.close_results_action.setEnabled(False)
        self._on_results()
        self.waveforms.refresh()
        for data in closed:
            data.close()

    def save_results(self) -> bool:
        """Save the results of the simulation for later, or for another program."""
        results = self.simulation.datasets
        if self.simulation.is_active or not results:
            self.statusBar().showMessage("Wait until the simulation has finished." if results else "There are no results. Run a simulation first.", 8000)
            return False
        path = self._ask_path("Save Results", self.document.title, "Simulation results (*.raw)", ".raw")
        if path is None:
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            write_raw(path, results, self.document.title)
        except (OSError, ModelError) as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Save Results", f"Cannot write {path}: {exc}")
            return False
        QApplication.restoreOverrideCursor()
        self.log.add(f"Saved the results in {path}", Severity.INFO)
        return True

    def _show_script_plot(self, data: dict[str, Any]) -> None:
        """Show what a script has plotted, next to the results of the simulation."""
        columns = {name: re if im is None else [complex(a, b) for a, b in zip(re, im)] for name, (re, im) in data["columns"].items()}
        title = str(data["title"])
        self._script_results.pop(title, None)
        self._script_results[title] = table(title, str(data["x_name"]), data["x"], columns)
        self._on_results()
        self.waveforms.show_group(title)
        for name in columns:
            self.plot(name)

    def _on_progress(self, percent: float) -> None:
        if self.simulation.is_active and percent > 0:
            self._state_label.setText(f"{_STATE_TEXTS[self.simulation.state]}  {min(percent, 100):.0f} %")

    def show_netlist(self) -> None:
        """Show the netlist of the project."""
        if (netlist := self.simulation.netlist()) is not None:
            dialog = NetlistDialog(netlist.text, self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.show()

    def _on_state(self, state: SimulationState) -> None:
        active = self.simulation.is_active
        self.pause_action.setEnabled(active)
        self.pause_action.setText("Resume" if state is SimulationState.PAUSED else "&Pause")
        self.stop_action.setEnabled(active)
        if state is SimulationState.RUNNING:
            self._status_timer.start()
        else:
            self._status_timer.stop()
        self._show_time()
        self._set_live()
        self.waveforms.set_live(state is SimulationState.RUNNING)

    def _show_time(self) -> None:
        state = self.simulation.state
        text = _STATE_TEXTS[state]
        shows_time = state not in (SimulationState.IDLE, SimulationState.READY)
        if shows_time and (time := self.simulation.simulated_time) is not None:
            text += f"  t = {format_quantity(time, 's')}"
        self._state_label.setText(text)

    def _set_live(self) -> None:
        running = self.simulation.state is SimulationState.RUNNING
        for view in self.views():
            view.set_live(running and view is self.current_view)
            view.schematic.is_live = self.simulation.is_active

    def _update_probe(self) -> None:
        if (view := self.current_view) is not None:
            view.update_probe()

    # -- files ----------------------------------------------------------------------------------- #

    def _update_title(self, *_change: object) -> None:
        self.setWindowTitle(f"{self.document.title}[*] \u2013 OpenSimEDA")
        self.setWindowModified(self.document.is_modified)

    def new_project(self) -> None:
        """Start an empty project."""
        if self._may_discard():
            self.document.new()

    def open_project(self) -> None:
        """Ask for a project, or a circuit from another program, and open it."""
        if self._may_discard():
            path, _ = QFileDialog.getOpenFileName(self, "Open", self._folder(), _OPEN_FILTER)
            if path:
                self.load(Path(path))

    def _fill_examples_menu(self) -> None:
        self.examples_menu.clear()
        for folder in sorted(item for item in EXAMPLES.glob("*") if item.is_dir()):
            menu = self.examples_menu.addMenu(EXAMPLE_NAMES.get(folder.name, folder.name))
            for path in sorted(folder.glob("[0-9][0-9]_*")):
                if can_open(path) and not path.stem[-1].isdigit():  # not the parts that belong to another file
                    menu.addAction(path.stem.replace("_", " "), lambda path=path: self.open_example(path))  # type: ignore[misc]
        if self.examples_menu.isEmpty():
            self.examples_menu.addAction("The folder examples is missing").setEnabled(False)

    def open_example(self, path: Path) -> None:
        """Open one of the circuits that come with the program."""
        folder = self._folder()
        if self._may_discard():
            self.load(path)
            self._settings.setValue("folder", folder)  # the user's own files are not there

    def load(self, path: Path) -> bool:
        """Open a project or a file from another program, reporting errors to the user."""
        if path.suffix.lower() in RESULT_SUFFIXES:
            return self.load_results(path)
        try:
            if path.suffix.lower() == FILE_SUFFIX:
                self.document.open(path)
            else:
                result = import_file(path)
                self.document.import_project(result.project, path.stem)
                self.log.add(f"Imported {path}", Severity.INFO)
                for item in result.diagnostics:
                    self.log.add_diagnostic(item)
                if path.suffix.lower() == ".asc" and (settings := path.with_suffix(".plt")).is_file():
                    self.load_plot_settings(settings)
        except (OSError, ModelError) as exc:
            QMessageBox.critical(self, "Open", f"{path.name} could not be opened.\n\n{exc}")
            return False
        self._settings.setValue("folder", str(path.parent))
        return True

    def save(self) -> bool:
        """Save the project; returns False if that failed or was cancelled."""
        return self.save_as() if self.document.path is None else self._save_to(self.document.path)

    def save_as(self) -> bool:
        """Ask for a file name and save the project."""
        suggestion = Path(self._folder()) / f"{self.document.title}{FILE_SUFFIX}"
        name, _ = QFileDialog.getSaveFileName(self, "Save Project", str(suggestion), _FILE_FILTER)
        return bool(name) and self._save_to(Path(name))

    def export(self, item: FileFormat) -> bool:
        """Ask for a file name and write the project in another program's format."""
        suggestion = Path(self._folder()) / f"{self.document.title}{item.suffixes[0]}"
        name, _ = QFileDialog.getSaveFileName(self, f"Export {item.name}", str(suggestion), item.file_filter)
        if not name:
            return False
        path = Path(name)
        if path.suffix.lower() not in item.suffixes:
            path = path.with_name(path.name + item.suffixes[0])
        try:
            files, result = export_file(self.document.project, path, item)
        except (OSError, ModelError) as exc:
            QMessageBox.critical(self, "Export", f"The project could not be exported.\n\n{exc}")
            return False
        self.log.add(f"Exported {', '.join(file.name for file in files)} to {path.parent}", Severity.INFO)
        for finding in result.diagnostics:
            self.log.add_diagnostic(finding)
        self.statusBar().showMessage(f"Exported {path}", 5000)
        return True

    def export_sheet(self) -> bool:
        """Save the sheet on display as a picture."""
        return self._export_picture(self._sheet_picture(), self.document.title, "The sheet is empty.")

    def export_graph(self) -> bool:
        """Save the graph on display as a picture."""
        picture = graph_picture(self.waveforms)
        return self._export_picture(picture, f"{self.document.title} graph", "There is no graph. Add a trace in the waveform viewer first.")

    def _export_picture(self, picture: Picture | None, title: str, problem: str) -> bool:
        if picture is None:
            self.statusBar().showMessage(problem, 8000)
            return False
        path = self._ask_path("Export Picture", title, "PNG (*.png);;BMP (*.bmp);;SVG, vectors (*.svg);;PDF, vectors (*.pdf)", ".png")
        return path is not None and self._write_document(picture.save, path)

    def _sheet_picture(self) -> Picture | None:
        view = self.current_view
        return sheet_picture(self.document.project, view.schematic.sheet_name) if view is not None else None

    def copy_sheet(self) -> bool:
        """Put a picture of the sheet on the clipboard."""
        return self._copy_picture(self._sheet_picture(), "The sheet is empty.")

    def copy_graph(self) -> bool:
        """Put a picture of the graph on the clipboard."""
        return self._copy_picture(graph_picture(self.waveforms), "There are no curves. Add a trace in the waveform viewer first.")

    def _copy_picture(self, picture: Picture | None, problem: str) -> bool:
        if picture is None:
            self.statusBar().showMessage(problem, 8000)
            return False
        QApplication.clipboard().setMimeData(picture.for_clipboard())
        self.statusBar().showMessage("The picture is on the clipboard.", 5000)
        return True

    def print_picture(self) -> bool:
        """Print the graph if the keyboard is there, and else the sheet."""
        focus = QApplication.focusWidget()
        is_graph = focus is not None and self._docks[4].isAncestorOf(focus)
        picture = graph_picture(self.waveforms) if is_graph else self._sheet_picture()
        if picture is None:
            self.statusBar().showMessage("There is nothing to print.", 8000)
            return False
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(self.document.title)
        is_wide = picture.size.width() > picture.size.height()
        printer.setPageOrientation(QPageLayout.Orientation.Landscape if is_wide else QPageLayout.Orientation.Portrait)
        if QPrintDialog(printer, self).exec() != QDialog.DialogCode.Accepted:
            return False
        try:
            picture.print_on(printer)
        except ReportError as exc:
            QMessageBox.critical(self, "Print", str(exc))
            return False
        return True

    def export_data(self) -> bool:
        """Save the computed curves on display as CSV."""
        try:
            blocks = self.waveforms.curves()
        except (ExpressionError, AnalysisError) as exc:
            QMessageBox.warning(self, "Export", str(exc))
            return False
        problem = "" if blocks else "There are no curves. Add a trace in the waveform viewer first."
        return self._export_csv(f"{self.document.title} data", problem, lambda path, style: write_curves(path, blocks, style))

    def export_measurements(self) -> bool:
        """Save what .meas has found as CSV."""
        measured = self.simulation.measured
        problem = "" if measured else "There are no measurements. Add a .meas directive and run the simulation."
        return self._export_csv(f"{self.document.title} measurements", problem, lambda path, style: write_measurements(path, measured, style))

    def _export_instrument(self, reference: str, blocks: list[Block]) -> bool:
        return self._export_csv(f"{self.document.title} {reference}", "", lambda path, style: write_curves(path, blocks, style))

    def _export_csv(self, title: str, problem: str, write: Callable[[Path, CsvStyle], int]) -> bool:
        if problem:
            self.statusBar().showMessage(problem, 8000)
            return False
        # First what the spreadsheet of this computer expects.
        styles = {"CSV with decimal comma (*.csv)": DECIMAL_COMMA, "CSV with decimal point (*.csv)": PLAIN}
        filters = list(styles) if QLocale.system().decimalPoint() == "," else list(styles)[::-1]
        name = str(Path(self._folder()) / f"{title}.csv")
        text, chosen = QFileDialog.getSaveFileName(self, "Export CSV", name, ";;".join(filters))
        if not text:
            return False
        path = Path(text) if Path(text).suffix else Path(f"{text}.csv")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            rows = write(path, styles.get(chosen, styles[filters[0]]))
        except OSError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Export", f"Cannot write {path}: {exc.strerror}. Is it open in another program?")
            return False
        QApplication.restoreOverrideCursor()
        self.log.add(f"Exported {rows} rows to {path}", Severity.INFO)
        self.statusBar().showMessage(f"Exported {rows} rows to {path}", 5000)
        return True

    def export_report(self) -> bool:
        """Ask what to include, and save a report."""
        dialog = ReportDialog(self.document.title, bool(self.waveforms.legend() and self.waveforms.results), bool(self.simulation.measured), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        path = self._ask_path("Export Report", self.document.title, "PDF (*.pdf);;Web page (*.html)", ".pdf")
        if path is None:
            return False
        contents, netlist = dialog.contents, ""
        if contents.netlist and (found := self.simulation.netlist()) is not None:
            netlist = found.text
        is_current = self.simulation.has_valid_results
        report = make_report(contents, self.document.project, self.waveforms, self.simulation.measured, is_current, netlist)
        return self._write_document(report.save, path)

    def _ask_path(self, title: str, name: str, filters: str, suffix: str) -> Path | None:
        text, chosen = QFileDialog.getSaveFileName(self, title, str(Path(self._folder()) / f"{name}{suffix}"), filters)
        if not text:
            return None
        path = Path(text)
        if path.suffix.lower() not in (*PICTURE_SUFFIXES, ".html", ".htm", suffix):
            path = path.with_name(path.name + (chosen.partition("*")[2].rstrip(")") or suffix))
        return path

    def _write_document(self, save: Callable[[Path], None], path: Path) -> bool:
        try:
            save(path)
        except ReportError as exc:
            QMessageBox.critical(self, "Export", str(exc))
            return False
        self.log.add(f"Exported {path}", Severity.INFO)
        self.statusBar().showMessage(f"Exported {path}", 5000)
        return True

    def _save_to(self, path: Path) -> bool:
        self.console.store()
        try:
            self.document.save(path)
        except OSError as exc:
            QMessageBox.critical(self, "Save Project", f"The project could not be saved.\n\n{exc}")
            return False
        self._settings.setValue("folder", str(path.parent))
        self._update_title()
        self.statusBar().showMessage(f"Saved {path}", 5000)
        return True

    def _folder(self) -> str:
        return str(self._settings.value("folder", str(Path.home())))

    def _may_discard(self) -> bool:
        """Offer to save changes; returns False if the user cancels."""
        self.console.store()
        if not self.document.is_modified:
            return True
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self,
            "Unsaved Changes",
            f"Save the changes to {self.document.title}?",
            buttons.Save | buttons.Discard | buttons.Cancel,
            buttons.Save,
        )
        return self.save() if answer == buttons.Save else answer == buttons.Discard

    # -- closing ------------------------------------------------------------------------------------ #

    def _restore_layout(self) -> None:
        geometry, state = self._settings.value("geometry"), self._settings.value("state")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
        if isinstance(state, QByteArray):
            self.restoreState(state, _STATE_VERSION)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._may_discard():
            event.ignore()
            return
        self._settings.setValue("geometry", self.saveGeometry())
        self._settings.setValue("state", self.saveState(_STATE_VERSION))
        logging.getLogger().removeHandler(self._log_bridge.handler)
        self._status_timer.stop()
        self.autosave.close()
        if self.manual is not None:
            self.manual.close()
        if self._index_worker is not None:
            self._index_worker.requestInterruption()
            self._index_worker.wait()
        self.remote.close()
        self.close_results()
        self.live_display.close()
        self.console.process.close()
        self.instruments.shut_down()
        self.simulation.close()
        wait_for_checks()
        event.accept()
