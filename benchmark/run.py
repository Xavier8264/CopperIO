"""Measure what the checks catch, miss and wrongly report: python benchmark/run.py [--write]"""
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from faults import FAULTS

from copperio.checks import check
from copperio.kicad import Project

HERE = Path(__file__).parent
CHECKS = ["erc", "drc", "fab", "circuit", "layout"]
SCHEMATIC_ONLY = -1


def examine(index):
    """Findings as (code, message, names, basis) on a copy of the clean board, with one fault put in."""
    with tempfile.TemporaryDirectory() as folder:
        shutil.copytree(HERE / "board", folder, dirs_exist_ok=True)
        project = Project(folder)
        if index == SCHEMATIC_ONLY:
            project.pcb.unlink()
        elif index is not None:
            FAULTS[index]["make"](project)
        found = check(folder, only=CHECKS, limit=10**6)["findings"]
        return [(f["code"], f["message"], {*f.get("refs", ()), *f.get("nets", ())}, f["basis"], f["severity"])
                for f in found]


def main():
    with ProcessPoolExecutor(4) as pool:
        layout, drawing, *results = pool.map(examine, [None, SCHEMATIC_ONLY, *range(len(FAULTS))])
    clean = {"layout": {f[:2] for f in layout}, "schematic": {f[:2] for f in drawing}}
    rows, caught, by_kicad, claimed = [], 0, 0, 0
    for fault, found in zip(FAULTS, results):
        hits = [f for f in found if f[:2] not in clean[fault["stage"]] and f[0] in fault["codes"]
                and (not fault["touches"] or f[2] & fault["touches"])]
        kicad = any(f[3] == "kicad" for f in hits)
        caught, by_kicad, claimed = caught + bool(hits), by_kicad + kicad, claimed + bool(fault["codes"])
        result = f"caught: {', '.join(sorted({f[0] for f in hits}))}" if hits else "**missed**"
        rows.append(f"| {fault['name']} | {fault['stage']} | {result} | {'yes' if kicad else 'no'} |")
    errors = sum(f[4] == "error" for f in layout)
    warnings = sum(f[4] == "warning" for f in layout)
    text = "\n".join([
        "# Fault benchmark", "",
        f"CopperIO catches **{caught} of {len(FAULTS)}** known faults. KiCad's ERC and DRC with the same project "
        f"settings catch {by_kicad}. The clean board gives {errors} errors and {warnings} warnings.", "",
        "Each fault is put alone into a copy of `board/`. It counts as caught only when a new finding has the right "
        "code and names a part or net at fault. The faults were chosen by CopperIO's authors, so read this as a "
        "regression test with its gaps shown, not as an independent rating. Run it yourself with "
        "`python benchmark/run.py`.", "",
        "| Fault | Stage | CopperIO | KiCad alone |", "|---|---|---|---|", *rows, ""])
    if "--write" in sys.argv:
        (HERE / "RESULTS.md").write_text(text, encoding="utf-8")
    print(text)
    return caught < claimed or errors > 0


if __name__ == "__main__":
    sys.exit(main())
