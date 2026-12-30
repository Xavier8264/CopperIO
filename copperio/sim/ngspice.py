"""Runs a netlist in the ngspice library that ships with KiCad. It runs in a child process: ngspice exits on errors."""
import ctypes
import re
import subprocess
import sys
import tempfile
from itertools import product
from pathlib import Path

import numpy as np

from ..engine import cli
from ..kicad import number

SETTLED = "tran 0.1m 200m"
LOOSER = [".options cshunt=10p abstol=1u vntol=100u", ".options cshunt=10p abstol=1u vntol=100u reltol=0.01"]


def library():
    beside = Path(cli()).resolve().parent
    bundled = [*beside.glob("*ngspice*.dll"), *beside.parent.glob("Frameworks/libngspice*.dylib")]
    return str(bundled[0]) if bundled else "libngspice.so.0"


def run(lines, analyses, timeout=120):
    """One dict of vectors per analysis; the sweep variable is under 'x'. What does not solve is tried again with
    looser tolerances, and an operating point then also as the end of a slow start."""
    results, output = attempt(lines, analyses, timeout)
    for i, analysis in enumerate(analyses):
        for options, again in product(LOOSER, [analysis, *([SETTLED] if analysis == "op" else [])]):
            if results[i] is None:
                (results[i],), output = attempt([*lines, options], [again], timeout)
    if None in results:
        faults = [line for line in output.splitlines() if "error" in line.lower() or "singular" in line]
        raise RuntimeError("The circuit did not solve: " + ("; ".join(faults[:6]) or output[-600:]))
    return results


def attempt(lines, analyses, timeout):
    with tempfile.TemporaryDirectory() as folder:
        deck = Path(folder) / "deck.cir"
        deck.write_text("\n".join(["CopperIO", *lines, ".end"]), encoding="utf-8")
        done = subprocess.run([sys.executable, "-m", __name__, library(), deck, *map(str.lower, analyses)],
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        results = [finished(analysis, read(deck.with_suffix(f".{i}"))) for i, analysis in enumerate(analyses)]
        return results, done.stdout + done.stderr


def finished(analysis, vectors):
    """None for a transient that ngspice gave up on halfway: it writes that out like any other."""
    if vectors and analysis.startswith("tran") and vectors["x"][-1] < 0.99 * number(analysis.split()[2]):
        return None
    return vectors


def read(path):
    if not path.exists():
        return None
    head, _, data = path.read_bytes().partition(b"Binary:\n")
    lines = head.decode().splitlines()
    names = [line.split()[1].lower() for line in lines[lines.index("Variables:") + 1:]]
    if "boltz" in names:
        return None
    values = np.frombuffer(data, complex if "Flags: complex" in lines else float).reshape(-1, len(names)).T
    return dict(zip(["x", *names[1:]] if len(values[0]) > 1 else names, values))


def child(library, deck, analyses):
    spice = ctypes.CDLL(library)
    text = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)(
        lambda message, *_: print(message.decode(errors="replace"), flush=True) or 0)
    leave = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int,
                             ctypes.c_void_p)(lambda *_: 0)
    spice.ngSpice_Init(text, None, leave, None, None, None, None)
    # An operating point that does not converge is where 20 ms of time ends, as ngspice's own 10 us is too short.
    # That method holds a ramped supply at 0 V, so only a transient keeps the ramps.
    for command in ["set ngbehavior=psa", "optran 1 1 1 10u 20m 0"]:
        spice.ngSpice_Command(command.encode())
    steady = Path(deck).with_suffix(".steady")
    steady.write_text(re.sub(r" pwl\(.*?\)", "", Path(deck).read_text(encoding="utf-8")), encoding="utf-8")
    for i, analysis in enumerate(analyses):
        spice.ngSpice_Command(f"source {deck if analysis.startswith('tran') else steady}".encode())
        spice.ngSpice_Command(analysis.encode())
        kept = "allv" if analysis.startswith("ac") else ""
        spice.ngSpice_Command(f"write {Path(deck).with_suffix(f'.{i}')} {kept}".encode())
        spice.ngSpice_Command(b"destroy all")


if __name__ == "__main__":
    child(*sys.argv[1:3], sys.argv[3:])
