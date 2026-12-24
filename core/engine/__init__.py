"""ngspice shared-library engine (ctypes bindings, worker thread, data buffers).

``core.engine.engine.SimulationEngine`` is the Qt front end. It is not imported
here, so that scripts can use the rest without Qt.
"""

from core.engine.bindings import NgspiceError, NgspiceLibrary, load_library
from core.engine.buffers import RingBuffer, SampleStore
from core.engine.session import (
    Alteration,
    DigitalEvents,
    NgspiceSession,
    PlotData,
    RunOptions,
    SessionListener,
    SimulationState,
    realtime_deck,
)

__all__ = [
    "Alteration",
    "DigitalEvents",
    "NgspiceError",
    "NgspiceLibrary",
    "NgspiceSession",
    "PlotData",
    "RingBuffer",
    "RunOptions",
    "SampleStore",
    "SessionListener",
    "SimulationState",
    "load_library",
    "realtime_deck",
]
