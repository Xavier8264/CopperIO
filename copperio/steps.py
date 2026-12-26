"""The order of work: each step waits until the one before passes its checks and the user approves it."""
import hashlib
import json

from .checks import check, sign_off, signed
from .kicad import Project, pcbnew
from .spec import RESERVED, record

STEPS = ("spec", "schematic", "placement", "routing", "release")
NEEDS = {"schematic": "spec", "place": "schematic", "improve": "schematic", "route": "placement"}


def contents(home, step):
    """A fingerprint of what the user saw when approving a step."""
    if step == "spec":
        seen = {k: v for k, v in home.spec.items() if k not in RESERVED | {"chips"}}
    elif step == "schematic":
        rules = json.dumps(home.spec["chips"], sort_keys=True) if "chips" in home.spec else ""
        seen = home.sch.read_text(encoding="utf-8") + rules if home.sch.exists() else None
    elif not home.pcb.exists():
        seen = None
    else:
        board = home.load()
        spot = lambda v: (v.x, v.y)
        if step == "placement":
            seen = [sorted((f.GetReference(), spot(f.GetPosition()), f.GetOrientationDegrees(), f.IsFlipped())
                           for f in board.GetFootprints()),
                    sorted((spot(d.GetStart()), spot(d.GetEnd())) for d in board.GetDrawings()
                           if d.GetLayer() == pcbnew.Edge_Cuts)]
        else:
            seen = sorted((spot(t.GetStart()), spot(t.GetEnd()), t.GetWidth(), t.GetLayer(), t.GetNetname())
                          for t in board.GetTracks() if t.Type() != pcbnew.PCB_VIA_T)
    return seen and hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()[:16]


def standing(home, step):
    """'approved', 'changed since approval', 'waiting for approval' or 'not started'."""
    if step == "release":
        return "approved" if signed(home.pro) else "waiting for approval"
    now, then = contents(home, step), home.spec.get("approved", {}).get(step, {}).get("contents")
    return "not started" if not now else "approved" if now == then else (
        "changed since approval" if then else "waiting for approval")


def allow(tool, project):
    """Raise unless the step this tool builds on is approved. Imported designs start with theirs approved."""
    needed = NEEDS.get(tool)
    home = needed and Project(project)
    if not needed or home.spec.get("imported") or standing(home, needed) == "approved":
        return
    if home.spec.get("autopilot"):
        problems = approve(project, needed, by="autopilot").get("findings")
        if problems:
            raise PermissionError(f"{tool} waits: {needed} has errors. " + "; ".join(p["message"] for p in problems))
        return
    raise PermissionError(f"{tool} waits for the {needed} step, which is {standing(home, needed)}. "
                          "Show it to the user, then approve")


def status(project: str) -> dict:
    """Where the board stands: each step's state, and what to do next."""
    home = Project(project)
    states = {step: standing(home, step) for step in STEPS}
    following = next((step for step, state in states.items() if state != "approved"), None)
    return {"steps": states, "autopilot": bool(home.spec.get("autopilot")), "next": following}


def approve(project: str, step: str, without_review: bool = False, by: str = "command line") -> dict:
    """Approve a finished step: spec, schematic, placement, routing or release. Show the user the result and its
    findings first; the server asks the user to confirm. Refused while an error stands. release signs the board off
    and needs an independent review unless without_review. step "autopilot" lets later steps approve themselves when
    their checks pass, up to routing; "manual" ends that."""
    home = Project(project)
    if step in ("autopilot", "manual"):
        record(project, {"autopilot": True if step == "autopilot" else None})
        return status(project)
    if step not in STEPS:
        raise ValueError(f"No step {step}; use one of {', '.join(STEPS)}")
    if step == "release":
        waiting = [s for s in STEPS[:-1] if standing(home, s) != "approved" and not home.spec.get("imported")]
        if waiting:
            raise ValueError(f"Approve {', '.join(waiting)} first")
        return sign_off(project, without_review) | {"by": by}
    now = contents(home, step)
    if not now:
        raise ValueError(f"There is no {step} to approve yet")
    if step != "spec":
        result = check(project, only=[step])
        errors = [f for f in result["findings"] if f["severity"] == "error"]
        if errors:
            return {"approved": False, "findings": errors}
    record(project, {"approved": home.spec.get("approved", {}) | {step: {"contents": now, "by": by}}})
    return {"approved": True, "by": by} | status(project)


TOOLS = [status, approve]
