"""Takes the tracks off KiCad's demo boards and routes them again. --write updates ROUTING.md.
Usage: python benchmark/routing.py [--write] [--seconds 180] DEMO_FOLDER"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from copperio.kicad import Project, run
from copperio.router import route

BOARDS = ["ecc83/ecc83-pp", "pic_programmer/pic_programmer", "complex_hierarchy/complex_hierarchy",
          "flat_hierarchy/flat_hierarchy", "interf_u/interf_u", "sonde xilinx/sonde xilinx",
          "test_xil_95108/carte_test", "multichannel/multichannel_mixer", "stickhub/StickHub"]
HEAD = """# Routing benchmark

KiCad's demo boards with every track and via removed, then routed by CopperIO with a limit of {} seconds a board.
Errors are counted by KiCad's own DRC under each board's own rules. "Before" is the board as its author drew it.

| Board | Layers | Pads | Open after | Errors before | Errors after | Seconds |
|---|---|---|---|---|---|---|
"""


def drc(home):
    report = home.dir / "drc.json"
    run("pcb", "drc", "--severity-error", "--format", "json", "-o", report, home.pcb)
    found = json.loads(report.read_text(encoding="utf-8"))
    return len(found["violations"]), len(found["unconnected_items"])


def one(source, seconds):
    with tempfile.TemporaryDirectory() as folder:
        shutil.copytree(source.parent, folder, dirs_exist_ok=True)
        home = Project(Path(folder) / source.name)
        before, board = drc(home)[0], home.load()
        size = board.GetCopperLayerCount(), len(board.GetPads())
        spent = route(str(home.pro), fresh=True, seconds=seconds)["seconds"]
        after, still_open = drc(home)
    return f"| {source.stem} | {size[0]} | {size[1]} | {still_open} | {before} | {after} | {spent:.0f} |"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("demos", type=Path)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--one", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.one:
        return print(one(options.demos, options.seconds))
    command = [sys.executable, __file__, "--one", "--seconds", str(options.seconds)]
    with ThreadPoolExecutor(3) as pool:
        rows = pool.map(lambda b: subprocess.run([*command, options.demos / f"{b}.kicad_pro"], capture_output=True,
                                                 text=True, check=True).stdout.splitlines()[-1], BOARDS)
        table = HEAD.format(round(options.seconds)) + "\n".join(rows) + "\n"
    print(table)
    if options.write:
        (Path(__file__).parent / "ROUTING.md").write_text(table, encoding="utf-8")


if __name__ == "__main__":
    main()
