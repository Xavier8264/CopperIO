"""Check boards in continuous integration: python -m copperio.ci [--fab NAME] [--only CHECKS] PROJECT..."""
import argparse
import os
import sys

from .checks import check

MARK = {"error": "error", "warning": "warning", "info": "notice"}


def report(project, result):
    rows = ["| | Finding | Parts and nets | Basis |", "|---|---|---|---|"]
    for f in result["findings"]:
        names = ", ".join([*f.get("refs", ()), *f.get("nets", ())])
        cells = (f["severity"], f["message"], names, f["basis"])
        rows.append("| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |")
    counts = ", ".join(f"{n} {level}" for level, n in result["counts"].items())
    unsure = [f"- {line}" for line in result["unverified"]]
    return "\n".join([f"## {'Passed' if result['ok'] else 'Failed'}: {project}", "", f"{counts}, against "
                      f"{result['fab']}'s limits.", "", *(rows if len(rows) > 2 else []), "",
                      *(["**Could not be verified**", "", *unsure] if unsure else []), ""])


def main():
    parser = argparse.ArgumentParser(prog="copperio.ci")
    parser.add_argument("projects", nargs="+")
    parser.add_argument("--fab", default="")
    parser.add_argument("--only", default="")
    options = parser.parse_args()
    results = {p: check(p, options.fab, options.only.split() or None) for p in options.projects}
    for project, result in results.items():
        for f in result["findings"]:
            message = f["message"].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::{MARK[f['severity']]} title={f['code']}::{message}")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(report(project, result))
    sys.exit(not all(result["ok"] for result in results.values()))


if __name__ == "__main__":
    main()
