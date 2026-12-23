"""Starts OpenSimEDA: ``python main.py [project.osim]``.

``python main.py -b circuit.cir`` simulates without a window; see :mod:`core.cli`.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from types import TracebackType

if __name__ == "__main__" and sys.argv[1:2] in (["-b"], ["--batch"]):
    # Before anything that needs a screen, or takes time to load.
    from core.cli import main as run_batch

    sys.exit(run_batch(sys.argv[2:]))

from PySide6.QtCore import QCoreApplication, QSettings, Qt
from PySide6.QtWidgets import QApplication

from core.engine.resources import clean_up
from core.library import portable_folder, user_folder
from core.models import ModelError, Severity
from ui.crash_log import CrashLog
from ui.main_window import MainWindow
from ui.remote import serve


def _report_exception(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    """Log errors that escape a slot, instead of losing them."""
    logging.getLogger("opensimeda").critical("unexpected error: %s", error, exc_info=(kind, error, trace))


def main(arguments: list[str] | None = None) -> int:
    """Run the application and return its exit code."""
    parser = argparse.ArgumentParser(prog="OpenSimEDA", description="Schematic capture and circuit simulation.")
    parser.add_argument("project", nargs="?", type=Path, help="project or circuit file to open")
    parser.add_argument("--serve", action="store_true", help="simulate for another program, without a window; see core/client.py")
    parser.add_argument("--allow-code", action="store_true", help="with --serve: let program code in the circuit run")
    parser.add_argument("--with-parent", action="store_true", help="with --serve: stop when the standard input ends")
    parser.epilog = "Use -b to simulate a circuit and stop; -b --help tells more."
    options = parser.parse_args(arguments)
    if options.serve:
        if options.project is None:
            parser.error("--serve needs a circuit")
        try:
            return serve(options.project, options.allow_code, options.with_parent)
        except (OSError, ModelError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sys.excepthook = _report_exception
    # Lets the canvas keep its OpenGL resources when its tab or dock moves.
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    application = QApplication(sys.argv[:1])
    application.setApplicationName("OpenSimEDA")
    application.setOrganizationName("OpenSimEDA")
    crashes = CrashLog(user_folder() / "crash.log")

    def report(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
        crashes.record(kind, error, trace)
        _report_exception(kind, error, trace)

    sys.excepthook = report
    clean_up()  # what is left of a program that crashed
    portable = portable_folder()
    # Nothing is left on a computer that the program is only a guest on.
    settings = QSettings() if portable is None else QSettings(str(portable / "settings.ini"), QSettings.Format.IniFormat)
    if str(settings.value("graphics", "true")) != "true":
        os.environ["OPENSIMEDA_OPENGL"] = "0"
    window = MainWindow(settings)
    window.show()
    if crashes.ended_badly:
        window.log.add(f"The program did not end normally last time. What happened is in {crashes.path}", Severity.WARNING)
    if not window.offer_backups() and options.project is not None:
        window.load(options.project)
    code = application.exec()
    crashes.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
