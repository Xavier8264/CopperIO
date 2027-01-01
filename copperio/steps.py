"""The order of work: each step waits until the one before passes its checks and the user approves it."""
import hashlib
import json

from .checks import check, sign_off, signed
from .kicad import Project, pcbnew
from .plan import changed, gaps, guesses, lines
from .spec import record

STEPS = ("plan", "schematic", "placement", "routing", "release")
NEEDS = {"schematic": "plan", "place": "schematic", "improve": "schematic", "route": "placement"}
FACTS = ("chips", "sources", "loads", "rails", "regulators", "pins", "closed", "values")
ASK = {"plan": "Is this what the board should do?", "schematic": "Go on with these parts at this cost?",
       "placement": "Go on with this size, and with the plugs and buttons where they are?",
       "routing": "Go on to the last checks?", "release": "Sign it off, knowing what is still unproven?",
       "autopilot": "Let the steps up to routing approve themselves when their checks pass?",
       "manual": "Ask you again before each step?"}


def contents(home, step):
    """A fingerprint of what the user saw when approving a step."""
    if step == "plan":
        seen = home.spec.get("plan")
    elif step == "schematic":
        facts = json.dumps({k: home.spec[k] for k in FACTS if k in home.spec}, sort_keys=True)
        seen = home.sch.read_text(encoding="utf-8") + facts if home.sch.exists() else None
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
    if home.spec.get("autopilot") and needed != "plan":
        problems = approve(project, needed, by="autopilot").get("findings")
        if problems:
            raise PermissionError(f"{tool} waits: {needed} has errors. " + "; ".join(p["message"] for p in problems))
        return
    raise PermissionError(f"{tool} waits for the {needed} step, which is {standing(home, needed)}. "
                          "Show it to the user, then approve")


def question(project, step):
    """What the user is asked. Whether the board is correct is for the checks, not for the user."""
    home = Project(project)
    told = [*changed(home), *(f"Our guess: {g}" for g in guesses(home.spec.get("plan", {})))] if step == "plan" else []
    return "\n".join([f"{home.name}: {ASK.get(step, step)}", *told])


def status(project: str) -> dict:
    """Where the board stands: each step's state, and what to do next."""
    home = Project(project)
    states = {step: standing(home, step) for step in STEPS}
    following = next((step for step, state in states.items() if state != "approved"), None)
    return {"steps": states, "autopilot": bool(home.spec.get("autopilot")), "next": following}


def approve(project: str, step: str, without_review: bool = False, by: str = "command line") -> dict:
    """Approve a finished step: plan, schematic, placement, routing or release. Show the user the result first, in
    plain words: what it does, what it costs, what is unproven. Never ask whether it looks right; that is for the
    checks. The server asks the user to confirm. Refused while an error stands or the plan has open questions.
    release signs the board off and needs an independent review unless without_review. step "autopilot" lets later steps approve themselves when
    their checks pass, from schematic up to routing; "manual" ends that."""
    home = Project(project)
    if step in ("autopilot", "manual"):
        record(project, {"autopilot": True if step == "autopilot" else None})
        return status(project)
    if step not in STEPS:
        raise ValueError(f"No step {step}; use one of {', '.join(STEPS)}")
    waiting = [s for s in STEPS[:STEPS.index(step)]
               if standing(home, s) != "approved" and not home.spec.get("imported")]
    if waiting:
        raise ValueError(f"Approve {', '.join(waiting)} first")
    if step == "release":
        return sign_off(project, without_review) | {"by": by}
    now = contents(home, step)
    if not now:
        raise ValueError(f"There is no {step} to approve yet")
    if step == "plan" and (unsettled := gaps(home.spec["plan"])):
        raise ValueError("The plan is not finished. " + "; ".join(unsettled))
    if step != "plan":
        result = check(project, only=[step])
        errors = [f for f in result["findings"] if f["severity"] == "error"]
        if errors:
            return {"approved": False, "findings": errors}
    record(project, {"approved": home.spec.get("approved", {}) | {step: {"contents": now, "by": by} | (
        {"was": lines(home.spec["plan"])} if step == "plan" else {})}})
    return {"approved": True, "by": by} | status(project)


TOOLS = [status, approve]
