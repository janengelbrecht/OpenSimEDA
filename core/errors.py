"""Errors that several packages share."""

from __future__ import annotations


class NgspiceError(Exception):
    """ngspice is unavailable, rejected its input or failed during a run."""
