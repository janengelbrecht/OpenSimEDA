"""Blocks to start from, by language and title."""

from __future__ import annotations

_PYTHON_PID = '''\
# A PID controller. Each time step gives one call of step().
# "sample" among the parameters sets a fixed sample time.
OUTPUTS = ["drive"]
PARAMETERS = {"kp": 2.0, "ki": 5000.0, "kd": 0.0, "limit": 10.0}

total = 0.0
last_time = 0.0
last_error = 0.0


def step(time, wanted, actual):
    global total, last_time, last_error
    dt = time - last_time
    error = wanted - actual
    slope = (error - last_error) / dt if dt > 0 else 0.0
    trial = total + ki * error * dt
    drive = kp * error + trial + kd * slope
    if abs(drive) <= limit:
        total = trial  # the sum does not grow while the output is limited
    last_time, last_error = time, error
    return max(-limit, min(limit, drive))
'''

_PYTHON_FILTER = '''\
# A digital low-pass filter. Set "sample" to the sample time, such as 10u.
OUTPUTS = ["y"]
PARAMETERS = {"corner": 1000.0}

state = 0.0
last_time = 0.0


def step(time, u):
    global state, last_time
    dt = time - last_time
    last_time = time
    state += (u - state) * (1 - math.exp(-2 * math.pi * corner * dt))
    return state
'''

_C_PID = '''\
// A PID controller. "sample" among the parameters sets a fixed sample time.
PARAM(kp, 2.0)
PARAM(ki, 5000.0)
PARAM(limit, 10.0)

static double total, last_time;

void step(double time, double wanted, double actual, double *drive)
{
    double error = wanted - actual;
    double trial = total + ki * error * (time - last_time);
    double sum = kp * error + trial;
    if (fabs(sum) <= limit)
        total = trial;  // the sum does not grow while the output is limited
    last_time = time;
    *drive = fmax(-limit, fmin(limit, sum));
}
'''

_C_PWM = '''\
// Pulse-width modulation: a control voltage from 0 to 1 V sets the duty cycle.
PARAM(frequency, 20e3)

static double start, duty;

void step(double time, double control, bool *gate)
{
    double period = 1 / frequency;
    if (time == 0 || time >= start + period * (1 - 1e-9)) {
        if (time > 0)
            start += period;
        duty = fmax(0.0, fmin(1.0, control));
    }
    double edge = start + duty * period;
    bool is_on = time < edge * (1 - 1e-12);
    *gate = is_on;
    max_step((is_on ? edge : start + period) - time);  // so that the next edge is met
}
'''

_CPP_AVERAGE = '''\
// The mean of the last samples. Set "sample" to the sample time, such as 10u.
PARAM(count, 8)

class Average {
public:
    double add(double value, int size)
    {
        sum += value - values[place];
        values[place] = value;
        place = (place + 1) % size;
        return sum / size;
    }

private:
    double values[256] = {}, sum = 0;
    int place = 0;
};

static Average average;

void step(double time, double u, double *y)
{
    int size = count < 1 ? 1 : count > 256 ? 256 : (int)count;
    *y = average.add(u, size);
}
'''

_VERILOG_COUNTER = '''\
`timescale 1ns/1ps
// Counts rising edges of the clock.
module counter #(parameter LAST = 9) (
    input clk,
    input reset,
    output reg [3:0] q,
    output carry
);
    assign carry = (q == LAST);

    initial q = 0;

    always @(posedge clk or posedge reset)
        if (reset)
            q <= 0;
        else if (carry)
            q <= 0;
        else
            q <= q + 1;
endmodule
'''

_VERILOG_PWM = '''\
`timescale 1us/1ns
// Makes its own clock, and a pulse whose width follows a 4-bit number.
module pwm #(parameter TICK = 1) (
    input [3:0] duty,
    output reg gate
);
    reg [3:0] count;

    initial begin
        count = 0;
        gate = 0;
    end

    always begin
        #TICK;
        count = count + 1;
        gate = (count < duty);
    end
endmodule
'''

_VERILOG_A_DIODE = '''\
`include "disciplines.vams"
// A diode with series resistance.
module softdiode(anode, cathode);
    inout anode, cathode;
    electrical anode, cathode, inner;
    parameter real isat = 1e-14 from (0:inf);
    parameter real n = 1.0 from (0:10);
    parameter real rs = 1.0 from (0:inf);

    analog begin
        I(anode, inner) <+ V(anode, inner) / rs;
        I(inner, cathode) <+ isat * (limexp(V(inner, cathode) / (n * $vt)) - 1);
    end
endmodule
'''

_VERILOG_A_RESISTOR = '''\
`include "disciplines.vams"
// A resistor whose value depends on the voltage across it.
module varresistor(p, n);
    inout p, n;
    electrical p, n;
    parameter real r = 1000.0 from (0:inf);
    parameter real slope = 0.1;

    analog I(p, n) <+ V(p, n) / (r * (1 + slope * abs(V(p, n))));
endmodule
'''

TEMPLATES: dict[str, dict[str, str]] = {
    "python": {"PID controller": _PYTHON_PID, "Digital low-pass filter": _PYTHON_FILTER},
    "c": {"PID controller": _C_PID, "Pulse-width modulator": _C_PWM},
    "cpp": {"Moving average": _CPP_AVERAGE},
    "verilog": {"Counter": _VERILOG_COUNTER, "Pulse-width modulator": _VERILOG_PWM},
    "veriloga": {"Diode": _VERILOG_A_DIODE, "Voltage-dependent resistor": _VERILOG_A_RESISTOR},
}
