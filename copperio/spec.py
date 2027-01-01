"""The numbers and choices that the board's files cannot state."""
import json

from .circuit import NEEDS
from .evidence import quoted
from .kicad import Project


RESERVED = {"plan", "approved", "autopilot", "signed", "review", "dismissed", "imported"}


def record(project, changes):
    """Merge changes into copperio.json; None removes a key."""
    home = Project(project)
    merged = {k: v for k, v in (home.spec | changes).items() if v is not None}
    home.dir.mkdir(parents=True, exist_ok=True)
    home.spec_file.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding="utf-8")
    return merged


def spec(project: str, changes: dict | None = None) -> dict:
    """Read the board's spec (copperio.json), or merge changes into it; null removes a key. Keys:
    requirements: [text], assumptions: [text] for what an engineer should know beyond the plan, fab: jlcpcb|pcbway,
    sources: {"J1.VBUS": volts or {"volts", "amps": its limit, "ohms", "full", "empty": battery volts}}, battery_mah,
    loads: {"U2.VDD": amps or {"typical", "full"}}, rails: {"+3V3": [min, max]} where 5% is not the plan,
    regulators: {"U1": {"input": pin, "output": pin, "volts", "dropout", "max": amps, "vref", "efficiency"?: 0-1 for a
    switcher} or a list of them, one per output}, pins: {"U2.PB5": "high", "low" or volts}, closed: ["SW1"],
    values: {"R1": "330"}, parts: {ref or value: datasheet numbers such as vf, rds_on, vgs, vth, theta_jb, ohms},
    chips: {"U2": [{"pin": its name or number, "need", "why", "severity": "error" or "warning", source, page, quote}]},
    what each chip's datasheet asks for, checked by code. need is ground, driven, open, pullup, pulldown, capacitor
    (to ground, "least": farads), resistor ("ohms": [low, high]) or volts ("range": [low, high]). "role" in its place,
    such as "SCK", names a function that only that pin has,
    air: {"c", "flow_m_s", "case_mm": [w, d, h]},
    edges: {"J1": {"pad", "mm"}}: how far the maker's drawing puts the board edge from the centre of a connector's pad,
    or of its locating holes with pad "",
    evidence: {"loads.U2.VDD": "the user" or {source: datasheet URL or file, page, quote: its exact words}}. The quote
    is looked up and must hold the number; otherwise it stays unverified."""
    if RESERVED & (changes or {}).keys():
        raise ValueError(f"{', '.join(sorted(RESERVED))} are set by their own tools")
    home = Project(project)
    if not changes:
        return home.spec
    for claim in (changes.get("evidence") or {}).values():
        if isinstance(claim, dict):
            claim["found"] = quoted(home, claim.get("source"), claim.get("page"), claim.get("quote"))
    for ref, rules in (changes.get("chips") or {}).items():
        for rule in rules or ():
            wanted = {"pin", "why", "severity", "source"} if "need" in rule else {"pin", "role"}
            if absent := wanted - rule.keys():
                raise ValueError(f"A rule for {ref} lacks {', '.join(sorted(absent))}")
            if "need" in rule and (rule["need"] not in NEEDS or NEEDS[rule["need"]] not in (None, *rule)):
                raise ValueError(f"{ref}.{rule['pin']}: need is one of " + ", ".join(
                    f"{need} with {extra}" if extra else need for need, extra in NEEDS.items()))
            rule["found"] = quoted(home, rule.get("source"), rule.get("page"), rule.get("quote"))
    for ref, edge in (changes.get("edges") or {}).items():
        if edge and edge.keys() != {"pad", "mm"}:
            raise ValueError(f"edges: {ref} needs pad and mm")
    joined = {key: {k: v for k, v in (home.spec[key] | new).items() if v is not None}
              for key, new in changes.items() if isinstance(new, dict) and isinstance(home.spec.get(key), dict)}
    return record(project, changes | joined)


TOOLS = [spec]
