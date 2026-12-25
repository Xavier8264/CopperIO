"""What the board must do, and the numbers its files cannot state."""
import json

from .kicad import Project


def spec(project: str, changes: dict | None = None) -> dict:
    """Read the board's spec (copperio.json), or merge changes into it; a null value removes a key. Keys:
    brief, requirements: [text], assumptions: [text], fab: jlcpcb|pcbway,
    sources: {"J1.VBUS": volts}, loads: {"U2.VDD": amps}, battery_mah,
    regulators: {"U1": {"input": pin, "output": pin, "volts", "dropout", "efficiency"?: 0-1 for a switcher}}."""
    home = Project(project)
    merged = {k: v for k, v in (home.spec | (changes or {})).items() if v is not None}
    if changes:
        home.dir.mkdir(parents=True, exist_ok=True)
        home.spec_file.write_text(json.dumps(merged, indent=1, ensure_ascii=False), encoding="utf-8")
    return merged


TOOLS = [spec]
