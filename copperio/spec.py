"""What the board must do, and the numbers its files cannot state."""
import json

from .kicad import Project


def spec(project: str, changes: dict | None = None) -> dict:
    """Read the board's spec (copperio.json), or merge changes into it; a null value removes a key. Keys:
    brief, requirements: [text], assumptions: [text], fab: jlcpcb|pcbway,
    sources: {"J1.VBUS": volts or {"volts", "amps": its limit, "ohms", "full", "empty": battery volts}}, battery_mah,
    loads: {"U2.VDD": amps or {"typical", "full"}}, rails: {"+3V3": [min, max]} where 5% is not the plan,
    regulators: {"U1": {"input": pin, "output": pin, "volts", "dropout", "max": amps, "vref", "efficiency"?: 0-1 for a
    switcher} or a list of them, one per output}, pins: {"U2.PB5": "high", "low" or volts}, closed: ["SW1"],
    values: {"R1": "330"}, parts: {ref or value: datasheet numbers such as vf, rds_on, vgs, vth, theta_jb, ohms},
    air: {"c", "flow_m_s", "case_mm": [w, d, h]}, evidence: {"loads.U2.VDD": "datasheet URL, page"}."""
    home = Project(project)
    merged = {k: v for k, v in (home.spec | (changes or {})).items() if v is not None}
    if changes:
        home.dir.mkdir(parents=True, exist_ok=True)
        home.spec_file.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding="utf-8")
    return merged


TOOLS = [spec]
