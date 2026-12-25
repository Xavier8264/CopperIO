"""What the board must do, and the numbers its files cannot state."""
import json

from .evidence import quoted
from .kicad import Project


RESERVED = {"approved", "autopilot", "signed", "review", "dismissed", "imported"}


def record(project, changes):
    """Merge changes into copperio.json; None removes a key."""
    home = Project(project)
    merged = {k: v for k, v in (home.spec | changes).items() if v is not None}
    home.dir.mkdir(parents=True, exist_ok=True)
    home.spec_file.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding="utf-8")
    return merged


def spec(project: str, changes: dict | None = None) -> dict:
    """Read the board's spec (copperio.json), or merge changes into it; null removes a key. Keys:
    brief, requirements: [text], assumptions: [text], fab: jlcpcb|pcbway,
    sources: {"J1.VBUS": volts or {"volts", "amps": its limit, "ohms", "full", "empty": battery volts}}, battery_mah,
    loads: {"U2.VDD": amps or {"typical", "full"}}, rails: {"+3V3": [min, max]} where 5% is not the plan,
    regulators: {"U1": {"input": pin, "output": pin, "volts", "dropout", "max": amps, "vref", "efficiency"?: 0-1 for a
    switcher} or a list of them, one per output}, pins: {"U2.PB5": "high", "low" or volts}, closed: ["SW1"],
    values: {"R1": "330"}, parts: {ref or value: datasheet numbers such as vf, rds_on, vgs, vth, theta_jb, ohms},
    air: {"c", "flow_m_s", "case_mm": [w, d, h]},
    evidence: {"loads.U2.VDD": "the user" or {source: datasheet URL or file, page, quote: its exact words}}. The quote
    is looked up; what is not found stays unverified."""
    if RESERVED & (changes or {}).keys():
        raise ValueError(f"{', '.join(sorted(RESERVED))} are set by their own tools")
    home = Project(project)
    if not changes:
        return home.spec
    for claim in (changes.get("evidence") or {}).values():
        if isinstance(claim, dict):
            claim["found"] = quoted(home, claim.get("source"), claim.get("page"), claim.get("quote"))
    joined = {key: {k: v for k, v in (home.spec[key] | new).items() if v is not None}
              for key, new in changes.items() if isinstance(new, dict) and isinstance(home.spec.get(key), dict)}
    return record(project, changes | joined)


TOOLS = [spec]
