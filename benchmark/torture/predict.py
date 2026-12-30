"""What CopperIO expects the finished board to read in each state of its self-test, before anything is measured.
Usage: python predict.py BOARD_FOLDER OUT_FOLDER"""
import json
import sys
from pathlib import Path

import numpy as np

from copperio.sim.copper import routed
from copperio.sim.electrical import flow, last
from copperio.sim.heat import contacts, temperatures

STATES = {"Heaters off": (), "Heater 1 on": (1,), "Heater 2 on": (2,), "Both heaters on": (1, 2)}
GPIO = {1: ("U1.GPIO6", "U1.GPIO16"), 2: ("U1.GPIO7", "U1.GPIO17")}
RAILS = {"+12V": "RS1", "+5V": "RS2", "+3V3": "RS3"}
NETS = ["VREF", "AMP_OUT", "DAC_OUT", "VSYS", "5V_RAW"]
SPOTS = {"by_heater_1": "U9", "by_heater_2": "TH1", "by_converter": "TH2", "far_corner": "U10", "air_sensor": "U11"}
AIR = 25


def predict(board_folder, on):
    pins = {"U1.GPIO8": 1.65} | {pin: "high" for heater in on for pin in GPIO[heater]}
    circuit, op, board, layers, nets = routed(board_folder, "typical", {"pins": pins})
    supplies, spots = {ref for ref, _ in circuit.sources}, contacts(board, layers)
    heat = [np.vstack([spots[r][:3], spots[r][3] * w[-1]]) for r, w in op.watts.items()
            if r in spots and r not in supplies and w[-1] > 1e-6]
    sources = np.concatenate([*heat, *(net.heat() for net in nets.values())], 1)
    cells, maps = temperatures(board, layers, sources, AIR)
    under = lambda ref: float(np.nanmean(maps[(spots[ref][0].astype(int), *cells.at(*spots[ref][1:3]))])) + AIR
    amps = {rail: abs(float(op.amps[shunt, rail][-1])) for rail, shunt in RAILS.items()}
    found = {"volts": {n: last(op, n) for n in [*RAILS, *NETS]}, "amps": amps,
             "input_amps": -flow(op, "J2", "12V_IN"), "watts_on_board": float(sources[3].sum()),
             "board_c": {name: under(ref) for name, ref in SPOTS.items()},
             "hottest_c": float(np.nanmax(maps)) + AIR, "trace_mv": 0.0, "trace_amps": 0.0}
    if 2 in on:
        trace = nets["TRACE"]
        ends = [np.mean(trace.volts[[node for ref, _, node in trace.pads if ref == pad]]) for pad in ("TP3", "TP4")]
        found |= {"trace_mv": 1e3 * abs(ends[0] - ends[1]), "trace_amps": abs(float(op.amps["RZ1", "TRACE"][-1]))}
    return json.loads(json.dumps(found), parse_float=lambda v: float(f"{float(v):.4g}"))


def header(states):
    listed = lambda values, digits=3: ", ".join(f"{v:.{digits}f}f" for v in values)
    rows = []
    for name, state in states.items():
        volts, warm = state["volts"], state["board_c"]
        rise = [warm[k] - warm["air_sensor"] for k in list(SPOTS)[:4]]
        rows.append(f'    {{"{name}", {{{listed(volts[r] for r in RAILS)}}}, {{{listed(state["amps"].values())}}}, '
                    f'{listed(volts[n] for n in NETS[:3])}, {{{listed(rise, 1)}}}}},')
    return "\n".join(["// Written by predict.py. Temperatures are above what U11 reads, after 20 minutes in still air.",
                      "#pragma once",
                      "struct Predicted { const char *state; float volts[3], amps[3], reference, amplifier, filter, rise[4]; };",
                      "static const Predicted PREDICTED[] = {", *rows, "};", ""])


if __name__ == "__main__":
    folder, out = sys.argv[1], Path(sys.argv[2])
    states = {name: predict(folder, on) for name, on in STATES.items()}
    (out / "predictions.json").write_text(json.dumps(states, indent=1) + "\n")
    (out / "predicted.h").write_text(header(states))
    print(json.dumps(states))
