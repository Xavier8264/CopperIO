"""The loop between placement and routing: nudge small parts, route again, and keep only what comes out better."""
import json
import random
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from os import cpu_count
from pathlib import Path

from .boardrules import RULES, Layout, fiducials
from .circuit import Circuit
from .kicad import FABS, MM, Project, board_netlist, distance, is_ground, origin, pcbnew
from .layout import arrange, courtyard, lift_copper, overlaps, tidy_labels
from .router import drc, finish, is_pad, is_via, lay, open_nets, pitch_for, prune, route
from .steps import standing

VIA_MM = 3  # a via counts as much as this many mm of track
REACH = (1.5, 3, 5, 8)
LEASH = (0.5, 1, 2)
SLICE = 60  # seconds each worker searches before all go on from the best result


def small_parts(board, design, keep):
    """The parts the loop may move: small, not locked, not a light, a plug or on a differential pair."""
    found = {}
    for shape in board.GetFootprints():
        ref, box, pads = shape.GetReference(), courtyard(shape), list(shape.Pads())
        if (ref in design.parts and design.kind(ref) in "RCLDQ" and len(pads) <= 3 and ref not in keep
                and not shape.IsLocked() and box.GetWidth() / MM * box.GetHeight() / MM < 40
                and "LED" not in ref + shape.GetFPIDAsString() + shape.GetValue()
                and not any(coupled(board, p.GetNetCode()) for p in pads)):
            found[ref] = shape
    return found


def coupled(board, code):
    return code > 0 and board.DpCoupledNet(board.FindNet(code)) is not None


def cost(board):
    """Track length in mm, each via counted as VIA_MM."""
    return round(sum(VIA_MM if is_via(t) else t.GetLength() / MM for t in board.GetTracks()), 1)


def score(home, board, design):
    """What makes a board better, most important first: DRC errors, open connections, layout warnings, copper."""
    report, layout = drc(home, board), Layout(design, board)
    return [sum(v["severity"] == "error" for v in report["violations"]), len(report["unconnected_items"]),
            sum(1 for rule in RULES if rule is not fiducials for _ in rule(layout)), cost(board)]


def trouble(board, router, missing, dice):
    """A spot to work on and its net: usually an open connection, else a net with more copper than its pads need."""
    if missing and dice.random() < 0.8:
        code = dice.choice(sorted(missing))
        ends = [m for m in dice.choice(router.nets[code].terminals) if is_pad(m) or is_via(m)]
    else:
        copper, pads = {}, {}
        for track in board.GetTracks():
            copper[track.GetNetCode()] = copper.get(track.GetNetCode(), 0) + (
                VIA_MM if is_via(track) else track.GetLength() / MM)
        for pad in board.GetPads():
            pads.setdefault(pad.GetNetCode(), []).append(pad)
        waste = {}
        for code in copper.keys() & pads.keys():
            xs, ys = zip(*((p.GetPosition().x, p.GetPosition().y) for p in pads[code]))
            waste[code] = max(0.1, copper[code] - (max(xs) - min(xs) + max(ys) - min(ys)) / MM)
        code = dice.choices(sorted(waste), [waste[c] for c in sorted(waste)])[0]
        ends = pads[code] + [t for t in board.GetTracks() if is_via(t) and t.GetNetCode() == code]
    return dice.choice(ends).GetPosition() if ends else None, code


def from_chip(board, shape, design):
    """A part's distance to the nearest chip pin on its nets, ground aside, and that pin."""
    chips = [(f.GetReference(), p) for f in board.GetFootprints() if design.kind(f.GetReference()) == "U"
             for p in f.Pads()]
    return min(((distance(p.GetPosition(), c.GetPosition()), f"{ref}.{c.GetNumber()}") for p in shape.Pads()
                for ref, c in chips if p.GetNetCode() == c.GetNetCode() and not is_ground(p.GetNetname())),
               default=(0, ""))


def anchor(board, design):
    """Tie each capacitor close to a chip pin to that pin, unless the design already says which it serves."""
    for shape in board.GetFootprints():
        ref = shape.GetReference()
        if ref in design.parts and design.kind(ref) == "C" and not design.parts[ref]["fields"].get("Near"):
            gap, pin = from_chip(board, shape, design)
            design.parts[ref]["fields"]["Near"] = pin if gap < 5 else ""


def attempt(home, dice, keep, design, seconds):
    """Nudge parts near one spot, lift the copper round it and route that again. Returns the board, its open
    connections and the copper to leave alone, or None when the parts do not fit."""
    board, fab = home.load(), FABS[home.spec.get("fab", "jlcpcb")]
    codes = set(range(1, board.GetNetCount()))
    router, missing = open_nets(board, fab, codes)
    spot, worst = trouble(board, router, missing, dice)
    if not spot:
        return None
    reach = dice.choice(REACH)
    near = {ref: shape for ref, shape in small_parts(board, design, keep).items()
            if min(distance(p.GetPosition(), spot) for p in shape.Pads()) < reach}
    near = {ref: near[ref] for ref in dice.sample(sorted(near), dice.randint(0, len(near)))}
    clashes, gaps = len(overlaps(board)), {ref: from_chip(board, shape, design)[0] for ref, shape in near.items()
                                             if design.kind(ref) == "C"}
    if near:
        arrange(board, design.parts, dict.fromkeys(near, 3), dice.uniform(0.1, 0.6), 0.2, dice.choice(LEASH),
                [dice.randrange(1 << 30)])
        if len(overlaps(board)) > clashes or any(from_chip(board, near[ref], design)[0] > max(2, gap)
                                                 for ref, gap in gaps.items()):
            return None
        lift_copper(board, near, [])
    fixed = {t.m_Uuid.AsString() for t in board.GetTracks() if t.IsLocked() or coupled(board, t.GetNetCode())
             or is_via(t) and any(p.GetNetCode() == t.GetNetCode() and p.HitTest(t.GetPosition()) for p in router.fixed
                                  if is_pad(p))}
    close = [t for t in board.GetTracks() if t.HitTest(spot, int(reach * MM))]
    crowd = {t.GetNetCode() for t in close if not router.nets[t.GetNetCode()].poured} | {worst}
    around = {t.m_Uuid.AsString() for t in close}
    for track in list(board.GetTracks()):
        name, code = track.m_Uuid.AsString(), track.GetNetCode()
        if name not in fixed and (name in around or code in crowd and not router.nets[code].poured):
            board.Delete(track)
    deadline = time.time() + seconds
    lay(board, fab, pitch_for(router), set(open_nets(board, fab, codes)[1]), deadline, {})
    router, missing = open_nets(board, fab, codes)
    prune(board, router.loose, fixed)
    tidy_labels(board, near)
    return board, sum(missing.values()), fixed


def climb(folder, seed, seconds, keep):
    """One worker: attempts from the board in folder, each kept when it scores better. Prints the final score."""
    best, trial = Project(folder / "best.kicad_pro"), Project(folder / "trial.kicad_pro")
    dice, until = random.Random(seed), time.time() + seconds
    board = best.load()
    design = Circuit(board_netlist(board), best.spec)
    anchor(board, design)
    top = score(trial, board, design)
    fewest = sum(open_nets(board, FABS[best.spec.get("fab", "jlcpcb")], set(range(1, board.GetNetCount())))[1].values())
    while (left := until - time.time()) > 0:
        made = attempt(best, dice, keep, design, min(left, 25))
        if made and (made[1], cost(made[0])) < (fewest, top[-1]):
            finish(trial, made[0], made[2])
            result = score(trial, made[0], design)
            if result < top:
                top, fewest = result, made[1]
                shutil.copy(trial.pcb, best.pcb)
    print(json.dumps(top))


def search(home, seeds, seconds, keep):
    """Run one worker per seed on copies of the board. Returns the best score and puts its board in place."""
    with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(len(seeds)) as pool:
        def work(seed):
            folder = Path(root) / str(seed)
            folder.mkdir()
            for suffix in ("kicad_pro", "kicad_dru", "kicad_pcb"):
                source = home.pro.with_suffix(f".{suffix}")
                for name in ("best", "trial") if source.exists() else ():
                    shutil.copy(source, folder / f"{name}.{suffix}")
            if home.spec_file.exists():
                shutil.copy(home.spec_file, folder)
            done = subprocess.run([sys.executable, "-m", __name__, folder, str(seed), str(seconds), *keep],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if done.returncode:
                raise RuntimeError(done.stderr.strip()[-2000:])
            return json.loads(done.stdout.splitlines()[-1]), folder / "best.kicad_pcb"

        top, board = min(pool.map(work, seeds))
        shutil.copy(board, home.pcb)
    return top


def places(board):
    left, top = origin(board)
    return {f.GetReference(): [round((f.GetPosition().x - left) / MM, 2), round((f.GetPosition().y - top) / MM, 2),
                               round(f.GetOrientationDegrees()) % 360] for f in board.GetFootprints()}


def improve(project: str, minutes: float = 10, keep: list[str] | None = None) -> dict:
    """Place and route in a loop, before the user approves the placement: route what is open, then nudge small parts
    (resistors, capacitors, diodes, transistors) where tracks are stuck or take detours, route there again, and keep
    only what scores better in KiCad's DRC, open connections, layout warnings and copper, in that order. Plugs, chips,
    lights, locked parts and those named in keep stay put; once the placement is approved every part does, and only
    tracks change. Stops after `minutes`, or when several rounds find nothing better; call it again to go on."""
    home, started = Project(project), time.time()
    before = places(home.load())
    if standing(home, "placement") == "approved":
        keep = list(before)
    if open_nets(board := home.load(), FABS[home.spec.get("fab", "jlcpcb")], set(range(1, board.GetNetCount())))[1]:
        route(project, seconds=min(180, minutes * 20))
    board = home.load()
    first = top = score(home, board, Circuit(board_netlist(board), home.spec))
    workers, turn, idle = max(1, min(8, cpu_count() - 1)), 0, 0
    while idle < 4 and (left := started + minutes * 60 - time.time()) > 5:
        found = search(home, range(turn, turn + workers), min(SLICE, left), keep or [])
        idle, top, turn = 0 if found < top else idle + 1, found, turn + workers
    after = places(home.load())
    label = lambda s: dict(zip(("drc_errors", "open", "layout_warnings", "copper_mm"), s))
    moved = {ref: {"from": before[ref], "to": after[ref]} for ref in after if after[ref] != before[ref]}
    return {"routed": label(first), "improved": label(top), "moved": moved, "seconds": round(time.time() - started)}


TOOLS = [improve]

if __name__ == "__main__":
    climb(Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), sys.argv[4:])
