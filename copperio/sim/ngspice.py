"""Runs a netlist in the ngspice library that ships with KiCad. It runs in a child process: ngspice exits on errors."""
import ctypes
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pcbnew


def library():
    base = Path(pcbnew.__file__).resolve()
    bundled = [*Path(sys.base_prefix).glob("*ngspice*.dll"), *(p for up in base.parents if up.name == "Contents"
               for p in up.glob("PlugIns/sim/libngspice*.dylib"))]
    return str(bundled[0]) if bundled else "libngspice.so.0"


def run(lines, analyses, timeout=120):
    """One dict of vectors per analysis; the sweep variable is under 'x'."""
    with tempfile.TemporaryDirectory() as folder:
        deck = Path(folder) / "deck.cir"
        deck.write_text("\n".join(["CopperIO", *lines, ".end"]), encoding="utf-8")
        done = subprocess.run([sys.executable, __file__, deck, *map(str.lower, analyses)], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
        results = [read(deck.with_suffix(f".{i}")) for i in range(len(analyses))]
        if None in results:
            faults = [line for line in done.stdout.splitlines() if "error" in line.lower() or "singular" in line]
            raise RuntimeError("The circuit did not solve: " + ("; ".join(faults[:6]) or (done.stdout + done.stderr)[-600:]))
        return results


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


def child(deck, analyses):
    spice = ctypes.CDLL(library())
    text = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)(
        lambda message, *_: print(message.decode(errors="replace"), flush=True) or 0)
    leave = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int,
                             ctypes.c_void_p)(lambda *_: 0)
    spice.ngSpice_Init(text, None, leave, None, None, None, None)
    for command in ["set ngbehavior=psa", f"source {deck}"]:
        spice.ngSpice_Command(command.encode())
    for i, analysis in enumerate(analyses):
        spice.ngSpice_Command(analysis.encode())
        kept = "allv" if analysis.startswith("ac") else ""
        spice.ngSpice_Command(f"write {Path(deck).with_suffix(f'.{i}')} {kept}".encode())
        spice.ngSpice_Command(b"destroy all")


if __name__ == "__main__":
    child(sys.argv[1], sys.argv[2:])
