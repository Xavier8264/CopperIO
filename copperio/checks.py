"""KiCad's ERC and DRC, the factory's published limits, the design review and the sign-off gate."""
import hashlib
import json
import re
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import boardrules, circuit, plan, sim
from .evidence import quoted
from .kicad import FABS, MAJOR, MM, Project, finding, is_ground, number, origin, outline, run
from .parts import bom
from .spec import record

RANK = {"error": 0, "warning": 1, "info": 2}
PRINT = {"silk_over_copper", "silk_overlap", "silk_edge_clearance", "text_height", "text_thickness", "line_width"}
LIBRARY = {"lib_symbol_issues", "lib_footprint_issues", "lib_footprint_mismatch", "footprint_link_issues",
           "lib_symbol_mismatch", "endpoint_off_grid"}
MISMATCH = {"missing_footprint", "net_conflict"}
MUST_FIX = {"unconnected_items", "missing_footprint", "plan_missing", "plan_extra", "plan_link", "plan_behavior",
            "plan_size"}
STAGES = {"schematic": {"erc", "circuit", "parts", "plan"}, "placement": {"drc", "fab", "layout", "plan"},
          "routing": {"drc", "fab", "layout"},
          "release": {"erc", "circuit", "parts", "plan", "drc", "layout", "fab", "simulation", "review"}}
ON_BOARD = {"layout", "simulation", "plan"}
PLACED = {"not_run", "courtyards_overlap", "malformed_courtyard", "pth_inside_courtyard", "npth_inside_courtyard",
          "invalid_outline", "copper_edge_clearance", "items_not_allowed", "missing_footprint", "duplicate_footprints",
          "extra_footprint", "net_conflict", "fab_size", "fab_layers", "decoupling_far", "crystal_far",
          "connector_inside", "connector_outside", "plan_size"}
# IPC-2221B table 6-1: (up to volts, mm) for inner layers (B1) and for uncoated pads on outer layers (A6).
SPACING = {"inner": [(100, 0.1), (300, 0.2), (500, 0.25)],
           "outer": [(50, 0.4), (100, 0.5), (300, 0.8), (500, 1.5)]}
FAB_RULE = r"(?:rule ')?\bfab (limit|spacing at \S+ V)'?"  # KiCad 9 leaves out rule '' for silkscreen near a pad
REVIEW = """Review this design as an engineer who did not draw it. Read each chip's datasheet and compare it with the \
pins and nets here: supply range and sequencing, decoupling values, enable, reset and strapping pins, pin functions \
and footprint pin order, logic levels, regulator feedback values, current and heat, connector pinouts and polarity, \
how far each edge connector sits from the board edge against its maker's drawing (check's unverified gives ours), \
and every requirement, answer and behavior in the plan. Open the datasheets; do not answer from memory. Each \
finding needs its proof: the datasheet's URL or file, the page and the exact words. CopperIO looks the words up, and marks a finding unverified \
when they are not there. Earlier findings that still stand must be sent again; the rest count as fixed or withdrawn. \
Then call review again with your findings: \
[{severity: error|warning|info, message, refs, nets, fix, source, page, quote}], or [] when there are none."""


def kicad_report(args, *files):
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "report.json"
        run(*args, "--format", "json", "--severity-error", "--severity-warning", "-o", target, *files)
        return json.loads(target.read_text(encoding="utf-8"))


def cut_short(violations):
    """KiCad lists 199 of most kinds and 499 of a few, so what lies beyond must not pass in silence.
    Library findings are only notes here (see from_kicad), however many there are."""
    for kind, count in Counter(v["type"] for v in violations).items():
        if count in (199, 499) and kind not in LIBRARY:
            worst = min((v["severity"] for v in violations if v["type"] == kind), key=RANK.get)
            yield finding(worst, "cut_short", f"KiCad stopped at {count} {kind} violations, so more may be "
                          "hidden", fix="Fix these and check again")


def owners(violation):
    """The footprint of each pad in a violation, None for anything else."""
    found = [re.search(r"ad .*?of (\S+)", item["description"]) for item in violation["items"]]
    return [match and match[1] for match in found]


def within_one_part(violation):
    """Holes and pads as the footprint's maker drew them, which is a warning at most."""
    names = set(owners(violation))
    return violation["type"] in ("hole_to_hole", "hole_clearance") and len(names) == 1 and None not in names


def from_kicad(violation, corner, where=""):
    items = [item["description"] for item in violation["items"]]
    text = " | ".join(items)
    refs = re.findall(r"(?:\bof|[Ff]ootprint|Symbol) ([A-Z]+[A-Z_]*\d+\w*)",
                      f"{violation['description']} {text}")
    spot = violation["items"][0]["pos"] if items and corner else None
    layer = re.search(r" on ([\w.]+)", text)
    severity = "info" if violation["type"] in LIBRARY else "error" if violation["type"] in MISMATCH else \
        "warning" if within_one_part(violation) else violation["severity"]
    return finding(severity, violation["type"], f"{where}{violation['description']}: {text}".rstrip(": "),
                   dict.fromkeys(refs), dict.fromkeys(re.findall(r"\[([^\]<]+)\]", text)) if corner else (),
                   spot and (spot["x"] - corner[0] / MM, spot["y"] - corner[1] / MM),
                   layer[1] if layer and corner else "")


def erc(home):
    if not home.sch.exists():
        return [finding("warning", "not_run", "ERC did not run: the project has no schematic")]
    report = kicad_report(("sch", "erc"), home.sch)
    return [from_kicad(v, None, f"Sheet {sheet['path']}: ") for sheet in report["sheets"] for v in sheet["violations"]]


def drc(home, corner):
    parity = ["--schematic-parity"] if home.sch.exists() else []
    report = kicad_report(("pcb", "drc", *parity), home.pcb)
    return [from_kicad(v, corner) for key in ("violations", "unconnected_items", "schematic_parity")
            for v in report.get(key, [])] + list(cut_short(report["violations"]))


def fab_rules(limits, layers, weight, voltages):
    """A KiCad rule file for one factory. Later rules win, so voltage spacing comes last."""
    side = layers > 2
    via, npth, pth = "A.Type == 'Via'", "A.Pad_Type == 'NPTH, mechanical'", "A.Pad_Type == 'Through-hole'"
    rows = [("track_width", limits["track"][weight][side]), ("clearance", limits["clearance"][weight][side]),
            ("edge_clearance", limits["edge"]), ("hole_to_hole", limits["via_to_via"]),
            ("hole_to_hole", limits["pad_to_pad_hole"], "A.Hole_Size_X > 0.4mm && B.Hole_Size_X > 0.4mm"),
            ("hole_size", limits["via_drill"]), ("hole_size", limits["npth"], npth),
            ("via_diameter", limits["via"]), ("annular_width", limits["via_annular"], via),
            ("annular_width", limits["pad_annular"][weight][side], pth),
            ("silk_clearance", limits["silk_to_pad"], "A.Type == 'Pad' || B.Type == 'Pad'"),
            *((kind, limits[key], f"A.Layer == '{layer}'") for layer in ("F.Silkscreen", "B.Silkscreen")
              for kind, key in (("text_height", "text_height"), ("text_thickness", "silk_width")))]
    text = ["(version 1)"]
    for kind, least, *condition in rows:
        when = f'(condition "{condition[0]}") ' if condition else ""
        text.append(f'(rule "fab limit" {when}(constraint {kind} (min {least}mm)))')
    for net, volts in voltages.items():
        others = " && ".join(f"B.NetName != '{n}'" for n in voltages)
        for layer, table in SPACING.items():
            least = max(next((mm for most, mm in table if volts <= most), table[-1][1] * volts / 500),
                        limits["clearance"][weight][side])
            text.append(f'(rule "fab spacing at {volts:g} V" (layer {layer}) '
                        f'(condition "A.NetName == \'{net}\' && {others}") '
                        f"(constraint clearance (min {least:.3g}mm)))")
    return "\n".join(text)


def concerns_fab(violation, items):
    if violation["type"] == "solder_mask_bridge":
        return all("ad " in text and "<no net>" not in text for text in items)
    return re.search(FAB_RULE, violation["description"]) and not any("on Margin" in text for text in items)


def tolerated(violation):
    """Below the factory's limit, yet made every day: print, mask webs, pads at the edge, holes within one part."""
    kind = violation["type"]
    return kind in PRINT or kind == "solder_mask_bridge" or within_one_part(violation) or (
        kind == "copper_edge_clearance" and (any(owners(violation)) or any(
            "<no net>" in item["description"] for item in violation["items"])))


def fab_drc(home, corner, fab, limits, layers, weight, voltages):
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "fab.kicad_pcb"
        text = home.pcb.read_text(encoding="utf-8")
        web = f"(solder_mask_min_width {limits['mask_web'][weight]})"
        text = re.sub(r"\(solder_mask_min_width [^)]*\)", "", text)
        target.write_text(re.sub(r"\(setup\b", f"(setup {web}", text, count=1), encoding="utf-8")
        target.with_suffix(".kicad_dru").write_text(fab_rules(limits, layers, weight, voltages), encoding="utf-8")
        target.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {
            key: 0 for key in ("min_clearance", "min_copper_edge_clearance", "min_hole_clearance", "min_hole_to_hole",
                               "min_through_hole_diameter", "min_track_width", "min_via_annular_width",
                               "min_via_diameter")}}}}), encoding="utf-8")
        report = kicad_report(("pcb", "drc"), target)
    judged = [v | {"severity": "warning" if tolerated(v) else "error"} for v in report["violations"]]
    kept = [v for v in judged if concerns_fab(v, [item["description"] for item in v["items"]])]
    return [from_kicad(v | {"description": re.sub(FAB_RULE, rf"{fab} \1", v["description"])}, corner)
            for v in kept] + list(cut_short(judged))


def fab_size(board, limits, layers):
    box = outline(board).BBox()
    size = sorted((box.GetWidth() / MM, box.GetHeight() / MM), reverse=True)
    most = limits["size"][layers > 2]
    if layers > limits["layers"]:
        yield finding("error", "fab_layers", f"{layers} layers; the factory makes up to {limits['layers']}")
    if size[0] > most[0] or size[1] > most[1] or size[1] < limits["min_size"]:
        yield finding("error", "fab_size", f"The board is {size[0]:.1f} x {size[1]:.1f} mm; the factory makes "
                      f"{limits['min_size']} mm to {most[0]} x {most[1]} mm")


def copper_weight(home):
    """Ounces of the heaviest copper layer in the stackup, as a key of the fab's limits."""
    found = re.findall(r'\(type "copper"\)\s*\(thickness ([\d.]+)', home.pcb.read_text(encoding="utf-8"))
    return "2" if max(map(float, found), default=0.035) > 0.05 else "1"


def supply_chain(home):
    """Stock problems, and order numbers that are not the part the design says."""
    found = bom(str(home.dir / f"{home.name}.kicad_pro"))
    for problem in found["problems"]:
        yield finding("warning", "part_supply", problem, problem.split(":")[0].split(", "))
    for line in (line for line in found["lines"] if line.get("mpn")):
        size = re.search(r"_(\d{4})_\d+Metric", line["footprint"])
        package = re.fullmatch(r"\D*(\d{4})", line["package"])
        if size and package and size[1] != package[1]:
            yield finding("error", "part_mismatch", f"{line['lcsc']} is a {line['package']} part on a {size[1]} "
                          "footprint", line["refs"])
        want = number(line["value"])
        offered = [number(word) for word in re.findall(r"\d[\d.]*\s?[pnuµμmkM]?(?=[FHΩ])", line.get("description", ""))]
        if want and offered and line["refs"][0][0] in "RCL" and not any(abs(o - want) <= 0.01 * want for o in offered):
            yield finding("error", "part_mismatch", f"{line['lcsc']} is \"{line['description']}\", not {line['value']}",
                          line["refs"])


def simulation(home, unsure):
    """Faults that show only under power. What the benches had to assume or could not know goes to unsure."""
    for bench in sim.TOOLS:
        result = bench(str(home.pro))
        unsure += [item["ask"] for item in result["missing"]] + result["unverified"]
        yield from result["findings"]


def judge(home, design, claim):
    """A reviewer's finding with its proof checked. Names the design does not have are refused."""
    unknown = [r for r in claim.get("refs", ()) if r not in design.parts]
    unknown += [n for n in claim.get("nets", ()) if n not in design.nets]
    if unknown:
        raise ValueError(f"The design has no {', '.join(unknown)}: {claim['message']}")
    source, page, quote = (claim.get(k, "") for k in ("source", "page", "quote"))
    proven = quoted(home, source, page, quote)
    return finding(claim["severity"], "review", claim["message"], claim.get("refs", ()), claim.get("nets", ()),
                   fix=claim.get("fix", "")) | {"basis": "datasheet" if proven else "unverified", "source": source,
                                                "page": page, "quote": quote}


def identify(found):
    place = "@{:.1f},{:.1f}".format(*found["at"]) if "at" in found else ""
    named = ",".join(found.get("refs") or found.get("nets") or
                     [hashlib.sha1(found["message"].encode()).hexdigest()[:6]])
    return {"id": f"{found['code']}:{named}{place}"} | found


def readable(home):
    for path in filter(Path.exists, (home.sch, home.pcb)):
        made = re.search(r'\(generator_version "(\d+)', path.read_text(encoding="utf-8")[:500])
        if made and int(made[1]) > int(MAJOR):
            raise ValueError(f"{path.name} was saved by KiCad {made[1]} and this computer has KiCad {MAJOR}; install "
                             f"KiCad {made[1]} to check it")


def examine(home, fab, only, unsure):
    """Every finding of the checks asked for; what they could not confirm is added to unsure."""
    readable(home)
    limits = FABS[fab]["limits"]
    design = circuit.Circuit(home.netlist(), home.spec)
    unsure += circuit.unverified(design, home.spec)
    drawn = {}
    jobs = {"erc": lambda: erc(home), "circuit": lambda: circuit.inspect(design, home, drawn),
            "parts": lambda: list(supply_chain(home)),
            "plan": lambda: list(plan.inspect(home, design, unsure))}
    if home.pcb.exists():
        board = home.load()
        drawn |= {(f.GetReference(), f.GetFPIDAsString()): {p.GetNumber() for p in f.Pads()}
                  for f in board.GetFootprints()}
        corner, layers, weight = origin(board), board.GetCopperLayerCount(), copper_weight(home)
        high = {net: volts for net in design.nets if (volts := abs(design.volts(net) or 0)) > 30}
        jobs |= {"drc": lambda: drc(home, corner), "layout": lambda: boardrules.inspect(
                     design, board, home.load(), home.spec.get("edges", {}), unsure),
                 "fab": lambda: [*fab_size(board, limits, layers),
                                 *fab_drc(home, corner, fab, limits, layers, weight, high)],
                 "simulation": lambda: list(simulation(home, unsure)),
                 "plan": lambda: [*plan.inspect(home, design, unsure), *plan.too_big(home, board)]}

    def attempt(name):
        try:
            return jobs[name]()
        except Exception as problem:
            return [finding("error", "not_run", f"The {name} checks did not run: {problem}")]

    asked = {only} if isinstance(only, str) else set(only or jobs.keys() - {"simulation"})
    if unknown := asked - STAGES["release"] - STAGES.keys():
        raise ValueError(f"No check is called {', '.join(sorted(unknown))}")
    named = asked.union(*(STAGES.get(name, ()) for name in asked))
    wanted = [name for name in jobs if name in named]
    with ThreadPoolExecutor() as pool:
        background = {name: pool.submit(attempt, name) for name in wanted if name not in ON_BOARD}
        results = {name: attempt(name) if name in ON_BOARD else None for name in wanted}
        results |= {name: job.result() for name, job in background.items()}
    basis = {"erc": "kicad", "drc": "kicad", "fab": limits["source"], "circuit": "netlist", "layout": "geometry",
             "parts": "supplier", "simulation": "simulation", "plan": "plan"}
    recorded = home.spec.get("review", {}).get("findings", []) if not only or "review" in named else []
    found = sorted([{"basis": basis[name]} | f for name in wanted for f in results[name]] + recorded,
                   key=lambda f: RANK[f["severity"]])
    unique = {}
    for item in map(identify, found):
        if asked == {"placement"} and item["code"] not in PLACED:
            continue
        unique.setdefault(item["id"], item)
    return list(unique.values())


def check(project: str, fab: str = "", only: list[str] | None = None, limit: int = 8) -> dict:
    """Verify a KiCad project: schematic rules (erc), board rules and match with the schematic (drc), the factory's
    published limits (fab), circuit mistakes (circuit), layout mistakes (layout), stock (parts), departures
    from the plan (plan) and the recorded AI review (review). simulation adds the circuit, power, copper and heat
    benches; release always runs it, other checks only when it is named. only picks some of these, or those of a stage: schematic, placement, routing or release. An
    error means the board will not work or cannot be made; a warning needs a look. limit caps the findings listed per
    code; counts are complete unless cut_short names a kind that KiCad stopped listing. Positions are in mm from the
    outline's top-left corner. basis says what a finding rests on. A check that could not run is reported as not_run,
    and unverified lists what no check could confirm; neither is a pass, so tell the user about both."""
    home = Project(project)
    fab = fab or home.spec.get("fab", "jlcpcb")
    dismissed = home.spec.get("dismissed", {})
    unsure = []
    found = examine(home, fab, only, unsure)
    standing = [f for f in found if f["id"] not in dismissed]
    listed, seen = [], {}
    for item in standing:
        seen[item["code"]] = seen.get(item["code"], 0) + 1
        if seen[item["code"]] <= limit:
            listed.append(item)
    return {"ok": not any(f["severity"] == "error" for f in standing), "fab": fab,
            "counts": {level: sum(f["severity"] == level for f in standing) for level in RANK},
            "by_code": seen, "dismissed": len(found) - len(standing), "findings": listed,
            "unverified": list(dict.fromkeys(unsure))}


def dismiss(project: str, finding_id: str, reason: str = "") -> dict:
    """Accept a finding as intended, with the reason. Without a reason, bring a dismissed finding back.
    Open connections, parts missing from the board and departures from the plan cannot be dismissed."""
    if finding_id.split(":")[0] in MUST_FIX:
        raise ValueError("This finding must be fixed; it cannot be dismissed")
    kept = {k: v for k, v in Project(project).spec.get("dismissed", {}).items() if k != finding_id}
    return record(project, {"dismissed": kept | ({finding_id: reason} if reason else {})})["dismissed"]


def design_hash(home):
    digest = hashlib.sha256()
    for path in sorted(p for kind in ("sch", "pcb", "dru") for p in home.dir.glob(f"**/*.kicad_{kind}")):
        digest.update(path.name.encode() + path.read_bytes())
    return digest.hexdigest()[:16]


def digest(home):
    design = circuit.Circuit(home.netlist(), home.spec)
    about = home.spec
    chips = {}
    for ref, part in design.parts.items():
        if design.kind(ref) in ("U", "Q", "J"):
            chips[ref] = {"value": part["value"], "footprint": part["footprint"],
                          "datasheet": part["fields"].get("Datasheet", ""),
                          "pins": [f"{n} {p['name']} = {p['net']}" for n, p in part["pins"].items()]}
    nets = {net: [design.describe(node) for node in nodes] for net, nodes in design.nets.items()
            if len(nodes) > 1 and not is_ground(net)}
    return {"instructions": REVIEW, **{k: about[k] for k in ("plan", "brief", "requirements", "assumptions") if k in about},
            "chips": chips, "nets": nets, "earlier_findings": about.get("review", {}).get("findings", [])}


def review(project: str, findings: list[dict] | None = None) -> dict:
    """Independent design review. Without findings, returns what a reviewer needs: every chip's pins, every net with
    the parts on it, the brief and the instructions. Give that to an AI that did not design the board, then call again
    with its findings to record them; they show up in check and hold sign_off until fixed or dismissed. A finding
    that names a part or net the design lacks is refused, and one whose quote is not in its datasheet is unverified."""
    home = Project(project)
    if findings is None:
        return digest(home)
    design = circuit.Circuit(home.netlist(), home.spec)
    kept = [judge(home, design, claim) for claim in findings]
    return record(project, {"review": {"design": design_hash(home), "findings": kept}})["review"]


def sign_off(project: str, without_review: bool = False) -> dict:
    """Run every check, simulation included, and sign the design when no error stands and an independent review covers
    this exact design. without_review signs on the automated checks alone. Any later change to the design files undoes
    the signature."""
    home = Project(project)
    if not home.pcb.exists():
        raise FileNotFoundError(f"{home.pcb} does not exist; there is no board to sign")
    result = check(project, only=["release"])
    errors = [f for f in result["findings"] if f["severity"] == "error"]
    design = design_hash(home)
    if not without_review and home.spec.get("review", {}).get("design") != design:
        errors.append(finding("error", "review_missing", "No independent review covers this version of the design",
                              fix="Call review, or sign with without_review"))
    record(project, {"signed": None if errors else design})
    return {"signed": not errors, "findings": errors, "counts": result["counts"],
            "accepted": home.spec.get("dismissed", {}), "unverified": result["unverified"]}


def signed(project):
    home = Project(project)
    return home.spec.get("signed") == design_hash(home)


TOOLS = [check, dismiss, review, sign_off]
