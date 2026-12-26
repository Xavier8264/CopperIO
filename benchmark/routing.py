"""Takes the tracks off KiCad's demo boards, routes them again and improves them. --write updates ROUTING.md.
Usage: python benchmark/routing.py [--write] [--seconds 180] [--minutes 5] [--together 1] DEMO_FOLDER"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from copperio.improve import cost, improve
from copperio.kicad import Project, run
from copperio.router import route

BOARDS = ["ecc83/ecc83-pp", "pic_programmer/pic_programmer", "complex_hierarchy/complex_hierarchy",
          "flat_hierarchy/flat_hierarchy", "interf_u/interf_u", "sonde xilinx/sonde xilinx",
          "test_xil_95108/carte_test", "multichannel/multichannel_mixer", "stickhub/StickHub"]
HEAD = """# Routing benchmark

KiCad's demo boards with every track and via removed, then routed by `route` with a limit of {} seconds a board, then
worked on by `improve` for up to {:g} minutes. `improve` may move resistors, capacitors, diodes and transistors that are
not locked. "Fixed parts" is the same with nothing allowed to move. Errors are counted by KiCad's own DRC under each
board's own rules. Copper is track length in mm plus 3 mm for each via.

| Board | Layers | Pads | Open: route | Open: improve, fixed parts | Open: improve | Errors: author | Errors: improve \
| Copper: route | Copper: improve | Parts moved |
|---|---|---|---|---|---|---|---|---|---|---|
"""


def drc(home):
    report = home.dir / "drc.json"
    run("pcb", "drc", "--severity-error", "--format", "json", "-o", report, home.pcb)
    found = json.loads(report.read_text(encoding="utf-8"))
    return len(found["violations"]), len(found["unconnected_items"])


def one(source, seconds, minutes):
    with tempfile.TemporaryDirectory() as folder:
        shutil.copytree(source.parent, folder, dirs_exist_ok=True)
        home = Project(Path(folder) / source.name)
        before, board = drc(home)[0], home.load()
        size = board.GetCopperLayerCount(), len(board.GetPads())
        route(str(home.pro), fresh=True, seconds=seconds)
        routed, copper = home.pcb.read_bytes(), cost(home.load())
        left = [drc(home)[1]]
        for keep in ([f.GetReference() for f in board.GetFootprints()], None):
            home.pcb.write_bytes(routed)
            done = improve(str(home.pro), minutes, keep)
            after, still_open = drc(home)
            left.append(still_open)
    cells = [source.stem, *size, *left, before, after, round(copper), round(done["improved"]["copper_mm"]),
             len(done["moved"])]
    return f"| {' | '.join(map(str, cells))} |"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("demos", type=Path)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--minutes", type=float, default=5)
    parser.add_argument("--together", type=int, default=1, help="boards worked on at the same time")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--one", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.one:
        return print(one(options.demos, options.seconds, options.minutes))
    command = [sys.executable, __file__, "--one", "--seconds", str(options.seconds), "--minutes", str(options.minutes)]
    with ThreadPoolExecutor(options.together) as pool:
        rows = pool.map(lambda b: subprocess.run([*command, options.demos / f"{b}.kicad_pro"], capture_output=True,
                                                 text=True, check=True).stdout.splitlines()[-1], BOARDS)
        table = HEAD.format(round(options.seconds), options.minutes) + "\n".join(rows) + "\n"
    print(table)
    if options.write:
        (Path(__file__).parent / "ROUTING.md").write_text(table, encoding="utf-8")


if __name__ == "__main__":
    main()
