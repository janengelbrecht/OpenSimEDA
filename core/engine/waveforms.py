"""Changes the frequency of a source without a jump in its phase."""

from __future__ import annotations

Numbers = tuple[float, ...]

_SINE_LENGTH = 6  # offset, amplitude, frequency, delay, damping, phase
_PULSE_LENGTH = 7  # low, high, delay, rise, fall, width, period


def continued(shape: str, drawn: Numbers, present: Numbers, new: Numbers, time: float) -> Numbers:
    """Return the parameters that make a waveform go on from where it is.

    ngspice computes waveforms from the absolute time. A new frequency alone
    would therefore make the signal jump. The jump is taken out with the phase
    of a sine and the delay of a pulse.

    Args:
        shape: ``sin`` or ``pulse``; other shapes are returned unchanged.
        drawn: The parameters on the drawing before the change.
        present: The parameters in the simulator, which may differ from
            ``drawn`` because of earlier changes.
        new: The parameters on the drawing now.
        time: The simulated time of the change.
    """
    if shape == "sin" and len(drawn) == len(present) == len(new) == _SINE_LENGTH:
        if (new[2] == present[2] and present == drawn) or time <= present[3]:
            return new
        phase = 360 * present[2] * (time - present[3]) + present[5] + new[5] - drawn[5]
        return (*new[:5], (phase - 360 * new[2] * (time - new[3])) % 360)
    if shape == "pulse" and len(drawn) == len(present) == len(new) == _PULSE_LENGTH:
        if (new[6] == present[6] and present == drawn) or time <= present[2] or not present[6] > 0:
            return new
        elapsed = (time - present[2]) / present[6] % 1
        return (*new[:2], time - elapsed * new[6] + new[2] - drawn[2], *new[3:])
    return new
