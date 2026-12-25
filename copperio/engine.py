"""The KiCad found on this computer, and its command line."""
import os
import shutil
import subprocess
import sys
from pathlib import Path


def cli():
    windows = Path(os.environ.get("ProgramFiles", "")).glob("KiCad/*/bin/kicad-cli.exe") if os.name == "nt" else ()
    places = [Path(sys.base_prefix) / "kicad-cli.exe", *sorted(windows, reverse=True),
              Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")]
    found = os.environ.get("KICAD_CLI") or shutil.which("kicad-cli") or next((str(p) for p in places if p.exists()), None)
    if not found:
        raise RuntimeError("kicad-cli not found; install KiCad 9 or newer, or set KICAD_CLI")
    return found


def run(*args, timeout=300):
    done = subprocess.run([cli(), *map(str, args)], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)
    if done.returncode:
        raise RuntimeError(f"kicad-cli {' '.join(map(str, args[:3]))}: {(done.stderr or done.stdout).strip()}")
    return done.stdout
