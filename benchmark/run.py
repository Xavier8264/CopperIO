"""Measure what the checks catch, miss and wrongly report: python benchmark/run.py [--write]"""
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

from faults import ANY, FAULTS
from heldback import HELD
from unseen import UNSEEN

from copperio.checks import check
from copperio.kicad import Project

HERE = Path(__file__).parent
CHECKS = ["erc", "drc", "fab", "circuit", "layout"]
SETS = {"board": FAULTS, "sensor": HELD, "charger": UNSEEN}
TEXT = """# Fault benchmark

| Set | Caught |
|---|---|
| Second held-back set, first run | **7 of 31** (KiCad alone 6) |
| First held-back set, first run | **13 of 25** (KiCad alone 8) |
| Second held-back set, now | {unseen} |
| First held-back set, now | {held} |
| Known faults | {known} |

Only the two first runs say anything about a new mistake, and they say that most get past these checks. Each set was \
written for a board the checks had not seen, from published lists of common mistakes, and run before the checks were \
changed for it: at commit 4c054a6 for the first set and 7d5d42b for the second. Nine rules written for the misses of the \
first set caught nothing more in the second. The other lines are regression tests, because the checks were then \
improved with those very faults. CopperIO's authors chose all three sets. What rules miss is why a design also needs \
its datasheet rules (`chips` in the spec), the simulations and an independent review; none of those is scored here.

Each fault is put alone into a copy of a clean board, and counts as caught only when a new finding names a part or net \
at fault. Known faults also need the right code. One surge protection fault is in the clean board too, so there the \
finding itself counts. The clean boards give: {clean}. False alarms on published boards are \
in [REAL_BOARDS.md](REAL_BOARDS.md). Run this yourself with `python benchmark/run.py`.

## Second held-back set

{unseen_table}

## First held-back set

{held_table}

## Known faults

{known_table}
"""


def examine(job):
    """Findings as (code, message, names, basis, severity) on a copy of a clean board, after one change to it."""
    folder_name, change = job
    with tempfile.TemporaryDirectory() as folder:
        shutil.copytree(HERE / folder_name, folder, dirs_exist_ok=True)
        project = Project(folder)
        if change == "schematic":
            project.pcb.unlink()
        elif change != "layout":
            SETS[folder_name][change]["make"](project)
        found = check(folder, only=CHECKS, limit=10**6)["findings"]
        return [(f["code"], f["message"], {*f.get("refs", ()), *f.get("nets", ())}, f["basis"], f["severity"])
                for f in found]


def score(faults, clean, results):
    """(fault, codes that caught it, whether KiCad alone did)."""
    for fault, found in zip(faults, results, strict=True):
        before = set() if fault.get("standing") else {f[:2] for f in clean[fault["stage"]]}
        hits = [f for f in found if f[:2] not in before and (not fault["touches"] or f[2] & fault["touches"])
                and (f[0] in fault["codes"] or ANY in fault["codes"] and f[4] != "info")]
        yield fault, sorted({f[0] for f in hits}), any(f[3] == "kicad" for f in hits)


def table(rows):
    return ["| Fault | Stage | CopperIO | KiCad alone |", "|---|---|---|---|", *(
        f"| {fault['name']} | {fault['stage']} | {'caught: ' + ', '.join(codes) if codes else '**missed**'} | "
        f"{'yes' if kicad else 'no'} |" for fault, codes, kicad in rows)]


def main():
    jobs = [(name, change) for name, faults in SETS.items() for change in ("layout", "schematic", *range(len(faults)))]
    with ProcessPoolExecutor(4, get_context("spawn"), max_tasks_per_child=9) as pool:
        found = dict(zip(jobs, pool.map(examine, jobs), strict=True))
    rows = {name: list(score(faults, {s: found[name, s] for s in ("layout", "schematic")},
                             [found[name, i] for i in range(len(faults))])) for name, faults in SETS.items()}
    score_of = {name: (sum(bool(r[1]) for r in rows[name]), len(rows[name]), sum(r[2] for r in rows[name]))
                for name in SETS}
    clean = {name: [f[4] for f in found[name, "layout"]] for name in SETS}
    errors = sum(levels.count("error") for levels in clean.values())
    text = TEXT.format(
        known="**{} of {}** (KiCad alone {})".format(*score_of["board"]),
        held="**{} of {}** (KiCad alone {})".format(*score_of["sensor"]),
        unseen="**{} of {}** (KiCad alone {})".format(*score_of["charger"]),
        clean="; ".join(f"`{name}/` {levels.count('error')} errors, {levels.count('warning')} warnings"
                        for name, levels in clean.items()),
        known_table="\n".join(table(rows["board"])), held_table="\n".join(table(rows["sensor"])),
        unseen_table="\n".join(table(rows["charger"])))
    if "--write" in sys.argv:
        (HERE / "RESULTS.md").write_text(text, encoding="utf-8")
    print(text)
    return errors or any(not codes and fault["codes"] - {ANY} for fault, codes, _ in rows["board"])


if __name__ == "__main__":
    sys.exit(main())
