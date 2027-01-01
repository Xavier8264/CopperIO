"""Real parts, library symbols and footprints, and parts built from a datasheet."""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .evidence import squeeze, words
from .kicad import MM, Project, Quoted, by_hand, child, children, dump, parse, pcbnew, share, size_mm

CATALOG = "https://jlcsearch.tscircuit.com/api/search"
LIBRARY = "https://easyeda.com/api/products/{}/components?version=6.4.19.5"
SMD = {"R": "Resistor_SMD:R", "C": "Capacitor_SMD:C", "L": "Inductor_SMD:L", "LED": "LED_SMD:LED"}


def fetch(url, body=None):
    headers = {"User-Agent": "copperio", "Content-Type": "application/json"}
    request = urllib.request.Request(url, headers=headers, data=body and json.dumps(body).encode())
    for pause in (1, 2, 0):
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return json.load(reply)
        except urllib.error.URLError as problem:
            if not pause or getattr(problem, "code", 500) < 500:
                raise
            time.sleep(pause)


def jlc(query, limit):
    found = fetch(f"{CATALOG}?{urllib.parse.urlencode({'q': query, 'limit': limit})}")["components"]
    return [{"supplier": "LCSC", "sku": f"C{p['lcsc']}", "mpn": p["mfr"], "package": p["package"],
             "stock": p["stock"], "price": p["price"], "basic": p["is_basic"],
             "description": p["description"]} for p in found]


def library_pads(code):
    """Pads of an LCSC part as JLCPCB's own library draws it: (names, position in mm from its origin, y up). A diode's
    pads are also named A and K, because makers number them either way round.
    Empty when the library has no drawing or cannot be reached."""
    try:
        found = fetch(LIBRARY.format(code)).get("result")
    except OSError:
        return []
    if not found:
        return []
    drawn = found["packageDetail"]["dataStr"]
    corner = complex(float(drawn["head"]["x"]), float(drawn["head"]["y"]))
    pads = [shape.split("~") for shape in drawn["shape"] if shape.startswith("PAD~")]
    pins = [[text.split("~") for text in shape.split("^^")] for shape in found["dataStr"]["shape"] if shape.startswith("P~")]
    poles = {pin[4][4]: {"+": "A", "-": "K"}.get(pin[3][4], pin[3][4]) for pin in pins}
    poles = poles if {*poles.values()} == {"A", "K"} else {}
    return [([*(re.findall(r"[A-Z]\d+", pad[8]) or [pad[8]]), *({poles.get(pad[8])} - {None})],
             ((complex(float(pad[2]), float(pad[3])) - corner) * 0.254).conjugate()) for pad in pads]


def mouser(query, limit):
    key = os.environ["MOUSER_API_KEY"]
    body = {"SearchByKeywordRequest": {"keyword": query, "records": limit, "startingRecord": 0}}
    found = fetch(f"https://api.mouser.com/api/v1/search/keyword?apiKey={key}", body)["SearchResults"]["Parts"]
    return [{"supplier": "Mouser", "sku": p["MouserPartNumber"], "mpn": p["ManufacturerPartNumber"],
             "stock": int(p.get("AvailabilityInStock") or 0),
             "price": float(re.sub(r"[^\d.]", "", p["PriceBreaks"][0]["Price"])) if p["PriceBreaks"] else None,
             "lifecycle": p.get("LifecycleStatus"), "datasheet": p.get("DataSheetUrl"),
             "description": p["Description"]} for p in found]


def search_parts(query: str, limit: int = 8, basic_only: bool = False) -> list[dict]:
    """Search live stock and prices at JLCPCB/LCSC, and at Mouser when MOUSER_API_KEY is set.
    basic_only keeps JLCPCB basic parts, which cost less to assemble."""
    found = jlc(query, 100 if basic_only else limit)
    if basic_only:
        return [p for p in found if p["basic"]][:limit]
    return found + (mouser(query, limit) if os.environ.get("MOUSER_API_KEY") else [])


def bom(project: str, boards: int = 5) -> dict:
    """Bill of materials grouped by part, priced live for a number of boards. Parts carry their LCSC number
    in a field called LCSC. by_hand marks lines the user buys and solders. Reports what is missing, short or unknown."""
    groups = {}
    for ref, part in Project(project).netlist().items():
        if part["dnp"] or part["fields"].get("exclude_from_bom") == "yes":
            continue
        key = (part["value"], part["footprint"], part["fields"].get("LCSC", ""), by_hand(part))
        groups.setdefault(key, []).append(ref)
    codes = sorted({key[2] for key in groups if key[2]})
    with ThreadPoolExecutor(8) as pool:
        offers = {code: next((p for p in found if p["sku"] == code), None)
                  for code, found in zip(codes, pool.map(lambda code: jlc(code, 5), codes))}
    lines, problems, cost = [], [], 0
    for (value, footprint, code, hand), refs in groups.items():
        offer, need = offers.get(code), len(refs) * boards
        line = {"refs": sorted(refs), "value": value, "footprint": footprint, "lcsc": code, "quantity": need,
                "by_hand": hand}
        if offer:
            line |= {k: offer[k] for k in ("mpn", "package", "stock", "price", "basic", "description")}
            cost += need * (offer["price"] or 0)
            if offer["stock"] < need:
                problems.append(f"{', '.join(refs)}: {code} has {offer['stock']} in stock, {need} needed")
        elif code or not hand:
            problems.append(f"{', '.join(refs)}: " + (f"{code} not found" if code else "no LCSC part number"))
        lines.append(line)
    return {"lines": lines, "parts_cost_usd": round(cost, 2), "boards": boards, "problems": problems}


def split_name(name, project, kind):
    library, _, item = name.partition(":")
    suffix = {"symbols": ".kicad_sym", "footprints": ".pretty"}[kind]
    local = Project(project).dir / f"{library}{suffix}" if project else None
    return (local if local and local.exists() else share(kind) / f"{library}{suffix}"), item


def symbol(name, project=None):
    """The symbol's s-expression, with an `extends` parent merged in."""
    path, item = split_name(name, project, "symbols")
    if not path.exists():
        raise ValueError(f"No symbol library for {name}")
    found = {s[1]: s for s in children(parse(path.read_text(encoding="utf-8")), "symbol")}
    if item not in found:
        raise ValueError(f"No symbol {name}")
    node = found[item]
    base = child(node, "extends")
    if not base:
        return node
    own = {p[1]: p for p in children(node, "property")}
    merged = ["symbol", Quoted(item)]
    for part in found[base[1]][2:]:
        if isinstance(part, list) and part[0] == "property":
            part = own.pop(part[1], part)
        elif isinstance(part, list) and part[0] == "symbol":
            part = ["symbol", Quoted(item + part[1][len(base[1]):]), *part[2:]]
        merged.append(part)
    return merged[:2] + list(own.values()) + merged[2:]


def pins(node):
    """Pins as dicts with number, name, type, unit, position and outward angle, for the normal body style."""
    found = []
    for unit in children(node, "symbol"):
        index, style = map(int, unit[1].rsplit("_", 2)[1:])
        if style > 1:
            continue
        for pin in children(unit, "pin"):
            x, y, *angle = map(float, child(pin, "at")[1:])
            found.append({"number": str(child(pin, "number")[1]), "name": str(child(pin, "name")[1]), "type": pin[1],
                          "unit": index, "x": x, "y": y, "angle": angle[0] if angle else 0,
                          "hidden": bool(child(pin, "hide")) or "hide" in pin})
    return found


def footprint(name, project=None):
    path, item = split_name(name, project, "footprints")
    found = pcbnew.FootprintLoad(str(path), item) if path.is_dir() else None
    if not found:
        raise ValueError(f"No footprint {name}")
    library, _, item = name.partition(":")
    found.SetFPID(pcbnew.LIB_ID(library, item))
    return found


def full_footprint(ref, name):
    """Expand '0402' to the KiCad footprint for a resistor, capacitor, inductor or LED."""
    kind = "LED" if ref.startswith(("D", "LED")) else ref[0]
    if not re.fullmatch(r"\d{4}", name) or kind not in SMD:
        return name
    library, prefix = SMD[kind].split(":")
    match = sorted((share("footprints") / f"{library}.pretty").glob(f"{prefix}_{name}_*Metric.kicad_mod"))
    if not match:
        raise ValueError(f"No {name} footprint for {ref}")
    return f"{library}:{match[0].stem}"


def search_library(query: str, kind: str = "symbols", limit: int = 20) -> list[str]:
    """Find KiCad library names holding every word of the query. kind is symbols or footprints."""
    words = query.lower().split()
    if kind == "footprints":
        names = (f"{p.parent.stem}:{p.stem}" for p in share(kind).glob("*.pretty/*.kicad_mod"))
    else:
        names = (f"{p.stem}:{name}" for p in share(kind).glob("*.kicad_sym")
                 for name in re.findall(r'^\t\(symbol "([^"]+)"', p.read_text(encoding="utf-8"), re.M))
    return sorted((n for n in names if all(w in n.lower() for w in words)), key=len)[:limit]


def pinout(symbol_name: str, footprint_name: str = "", project: str = "") -> dict:
    """Pins of a symbol (number, name, type) and pads of a footprint, with whether the two agree."""
    node = symbol(symbol_name, project)
    props = {p[1]: p[2] for p in children(node, "property")}
    found = pins(node)
    result = {"pins": [f"{p['number']} {p['name']} ({p['type']})" for p in found],
              "datasheet": props.get("Datasheet"), "default_footprint": props.get("Footprint")}
    name = footprint_name or props.get("Footprint")
    if name:
        shape = footprint(name, project)
        pads = {p.GetNumber() for p in shape.Pads()} - {""}
        box = shape.GetCourtyard(pcbnew.F_CrtYd).BBox()
        result |= {"footprint": name, "size_mm": size_mm(box),
                   "pins_without_pad": sorted({p["number"] for p in found} - pads),
                   "pads_without_pin": sorted(pads - {p["number"] for p in found})}
    return result


def effects(size=1.27, hide=False, justify=None):
    return ["effects", ["font", ["size", size, size]], *([["justify", justify]] if justify else []),
            *([["hide", "yes"]] if hide else [])]


def create_part(project: str, name: str, pins: list[dict], pads: list[dict], body: list[float],
                datasheet: str, page: int, reference: str = "U") -> dict:
    """Build a symbol and footprint from datasheet numbers, saved with the project as local:NAME.
    pins: {number, name, type} where type is a KiCad pin type such as input, power_in, bidirectional, passive.
    pads: {number, x, y, w, h, shape?: rect|roundrect|oval|circle, drill?} in mm from the part's centre, y down.
    body: [width, height] in mm. datasheet: URL or file, and the page with its pin table. Pin names that are not in that
    text are refused; pad sizes cannot be looked up and stay unverified."""
    home = Project(project)
    printed = words(home, datasheet, page)
    strange = [pin["name"] for pin in pins if squeeze(pin["name"].replace("~{", "").replace("}", "")) not in printed]
    if strange:
        raise ValueError(f"{', '.join(strange)}: not on page {page} of {datasheet} or the pages beside it")
    library, folder = home.dir / "local.kicad_sym", home.dir / "local.pretty"
    folder.mkdir(parents=True, exist_ok=True)
    text = lambda key, value, y, hide=False: ["property", Quoted(key), Quoted(value), ["at", 0, y, 0],
                                          effects(hide=hide)]
    rows = (len(pins) + 1) // 2
    top, half = (rows - 1) * 1.27, 10.16
    drawn = []
    for i, pin in enumerate(pins):
        left = i < rows
        y = round(top - 2.54 * (i if left else i - rows), 2)
        drawn.append(["pin", pin["type"], "line", ["at", -half - 2.54 if left else half + 2.54, y, 0 if left else 180],
                      ["length", 2.54], *([[key, Quoted(str(pin[key])), effects()]
                                           for key in ("name", "number")])])
    node = ["symbol", Quoted(name), ["exclude_from_sim", "no"], ["in_bom", "yes"], ["on_board", "yes"],
            text("Reference", reference, top + 5.08), text("Value", name, top + 2.54),
            text("Footprint", f"local:{name}", 0, True), text("Datasheet", datasheet, 0, True),
            ["symbol", Quoted(f"{name}_0_1"), ["rectangle", ["start", -half, top + 1.27], ["end", half, -top - 1.27],
             ["stroke", ["width", 0.254], ["type", "default"]], ["fill", ["type", "background"]]]],
            ["symbol", Quoted(f"{name}_1_1"), *drawn]]
    root = parse(library.read_text(encoding="utf-8")) if library.exists() else [
        "kicad_symbol_lib", ["version", 20241209], ["generator", Quoted("copperio")]]
    root = [n for n in root if not (isinstance(n, list) and n[0] == "symbol" and n[1] == name)] + [node]
    library.write_text(dump(root), encoding="utf-8")

    shape = pcbnew.FOOTPRINT(None)
    shape.SetFPID(pcbnew.LIB_ID("local", name))
    shape.SetReference("REF**")
    shape.SetValue(name)
    shape.SetAttributes(pcbnew.FP_THROUGH_HOLE if any(p.get("drill") for p in pads) else pcbnew.FP_SMD)
    kinds = {"rect": pcbnew.PAD_SHAPE_RECT, "roundrect": pcbnew.PAD_SHAPE_ROUNDRECT, "oval": pcbnew.PAD_SHAPE_OVAL,
             "circle": pcbnew.PAD_SHAPE_CIRCLE}
    at = lambda x, y: pcbnew.VECTOR2I_MM(float(x), float(y))
    for spec in pads:
        pad = pcbnew.PAD(shape)
        pad.SetNumber(str(spec["number"]))
        pad.SetShape(kinds[spec.get("shape", "rect")])
        pad.SetSize(at(spec["w"], spec["h"]))
        pad.SetPosition(at(spec["x"], spec["y"]))
        if spec.get("drill"):
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetLayerSet(pcbnew.PAD.PTHMask())
            pad.SetDrillSize(at(spec["drill"], spec["drill"]))
        else:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pcbnew.PAD.SMDMask())
        shape.Add(pad)
    reach = [max([body[a] / 2] + [abs(p["xy"[a]]) + p["wh"[a]] / 2 for p in pads]) + 0.25 for a in (0, 1)]
    for layer, (x, y), width in ((pcbnew.F_Fab, (body[0] / 2, body[1] / 2), 0.1), (pcbnew.F_CrtYd, reach, 0.05)):
        box = pcbnew.PCB_SHAPE(shape, pcbnew.SHAPE_T_RECT)
        box.SetStart(at(-x, -y))
        box.SetEnd(at(x, y))
        box.SetLayer(layer)
        box.SetWidth(int(width * MM))
        shape.Add(box)
    dot = pcbnew.PCB_SHAPE(shape, pcbnew.SHAPE_T_CIRCLE)
    corner = at(pads[0]["x"] - pads[0]["w"] / 2 - 0.5, pads[0]["y"] - pads[0]["h"] / 2 - 0.5)
    dot.SetCenter(corner)
    dot.SetEnd(corner + at(0.15, 0))
    dot.SetLayer(pcbnew.F_SilkS)
    dot.SetWidth(int(0.15 * MM))
    shape.Add(dot)
    pcbnew.PCB_IO_KICAD_SEXPR().FootprintSave(str(folder), shape)
    return pinout(f"local:{name}", f"local:{name}", project) | {
        "unverified": ["pad positions and sizes: compare them with the datasheet's drawing"]}


TOOLS = [search_parts, bom, search_library, pinout, create_part]
