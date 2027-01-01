"""KiCad access: files, libraries, s-expressions. Board code takes pcbnew from here: KiCad 9 and 10's own, or ipc.py."""
import json
import math
import os
import re
from functools import cache
from pathlib import Path

from .engine import cli, run

try:
    import pcbnew
except ModuleNotFoundError:
    from . import ipc as pcbnew

MM = 1_000_000
MAJOR = pcbnew.GetMajorMinorVersion().split(".")[0]
TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([()])|([^\s()"]+)')
FABS = json.loads((Path(__file__).parent / "fabs.json").read_text(encoding="utf-8"))
FIELDS = {"MPN": ("mpn", "manufacturer part", "manufacturer part number", "manufacturer part #", "manufacturer_part_number",
                  "mfr part #", "mfr. part #", "mfg part #", "mfr part number", "part number", "partnumber"),
          "LCSC": ("lcsc", "lcsc part", "lcsc part #", "lcsc part number", "jlcpcb part #", "supplier part"),
          "Manufacturer": ("manufacturer", "mfr", "mfg", "manufacturer_name", "manufacturer name")}


class Quoted(str):
    pass


def parse(text):
    stack = [[]]
    for quoted, paren, atom in TOKEN.findall(text):
        if paren == "(":
            stack.append([])
        elif paren == ")":
            node = stack.pop()
            stack[-1].append(node)
        else:
            stack[-1].append(atom or Quoted(re.sub(r"\\(.)", lambda m: {"n": "\n"}.get(m[1], m[1]), quoted)))
    return stack[0][0]


def dump(node):
    if isinstance(node, list):
        return "(" + " ".join(map(dump, node)) + ")"
    if isinstance(node, Quoted):
        return '"' + node.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    return str(node)


def children(node, key):
    return [c for c in node if isinstance(c, list) and c and c[0] == key]


def child(node, key, default=None):
    return next(iter(children(node, key)), default)


@cache
def share(kind):
    override = [os.environ.get(f"KICAD{v}_{kind[:-1].upper()}_DIR") for v in (MAJOR, 9, 10)]
    root = Path(cli()).resolve().parent.parent
    for path in (*override, root / "share/kicad" / kind, root / "SharedSupport" / kind, f"/usr/share/kicad/{kind}"):
        if path and Path(path).is_dir():
            return Path(path)
    raise RuntimeError(f"KiCad {kind} library not found")


def standard(fields):
    """Part number fields under the names CopperIO reads."""
    known = {name: next((v for k, v in fields.items() if k.lower() in names and v), "") for name, names in FIELDS.items()}
    if not re.fullmatch(r"C\d+", known["LCSC"]):
        known["LCSC"] = ""
    return fields | {k: v for k, v in known.items() if v}


class Project:
    """A folder with one KiCad project. Its files are the only state."""

    def __init__(self, path):
        path = Path(path).expanduser().resolve()
        if path.suffix:
            self.dir, self.name = path.parent, path.stem
        else:
            found = [p for kind in ("pro", "pcb", "sch") for p in sorted(path.glob(f"*.kicad_{kind}"))]
            self.dir, self.name = path, found[0].stem if found else path.name
        self.sch, self.pcb, self.pro = (self.dir / f"{self.name}.kicad_{s}" for s in ("sch", "pcb", "pro"))
        self.out = self.dir / "output"
        self.spec_file = self.dir / "copperio.json"

    @property
    def spec(self):
        return json.loads(self.spec_file.read_text(encoding="utf-8")) if self.spec_file.exists() else {}

    def load(self):
        if not self.pcb.exists():
            raise FileNotFoundError(f"{self.pcb} does not exist; run place or import_design first")
        return pcbnew.LoadBoard(str(self.pcb))

    def save(self, board):
        pcbnew.SaveBoard(str(self.pcb), board, True)

    def settings(self):
        return json.loads(self.pro.read_text(encoding="utf-8")) if self.pro.exists() else {}

    def netlist(self):
        """Parts and nets as the schematic has them, or as the board has them when there is no schematic."""
        if not self.sch.exists():
            return board_netlist(self.load())
        self.out.mkdir(parents=True, exist_ok=True)
        target = self.out / "netlist.net"
        run("sch", "export", "netlist", "-o", target, self.sch)
        root = parse(target.read_text(encoding="utf-8"))
        parts = {}
        for comp in children(child(root, "components"), "comp"):
            fields = {f[1][1]: f[2] if len(f) > 2 else "" for f in children(child(comp, "fields", []), "field")}
            props = {p[1][1] for p in children(comp, "property")}
            parts[str(child(comp, "ref")[1])] = {
                "value": str(child(comp, "value")[1]),
                "footprint": str(child(comp, "footprint", [0, ""])[1]),
                "fields": standard({str(k): str(v) for k, v in fields.items()}),
                "symbol": ":".join(child(comp, "libsource")[i][1] for i in (1, 2)),
                "path": child(child(comp, "sheetpath"), "tstamps")[1] + child(comp, "tstamps")[1],
                "dnp": "dnp" in props,
                "pins": {},
            }
        for net in children(child(root, "nets"), "net"):
            name = str(child(net, "name")[1])
            for node in children(net, "node"):
                ref, pin = str(child(node, "ref")[1]), str(child(node, "pin")[1])
                function = str(child(node, "pinfunction", [0, ""])[1])
                if MAJOR != "9":
                    function = function.removesuffix(f"_{pin}")
                if ref in parts:
                    parts[ref]["pins"][pin] = {
                        "net": name, "name": function,
                        "type": str(child(node, "pintype", [0, ""])[1])}
        return parts


def library_table(home, kind, names):
    """List the libraries in use beside the project, so KiCad resolves them on any computer."""
    tag, suffix, variable = {"symbols": ("sym", "kicad_sym", "SYMBOL"), "footprints": ("fp", "pretty", "FOOTPRINT")}[kind]
    rows = []
    for library in sorted({n.split(":")[0] for n in names if ":" in n}):
        local = (home.dir / f"{library}.{suffix}").exists()
        folder = "${KIPRJMOD}" if local else f"${{KICAD{MAJOR}_{variable}_DIR}}"
        rows.append(["lib", ["name", Quoted(library)], ["type", Quoted("KiCad")],
                     ["uri", Quoted(f"{folder}/{library}.{suffix}")], ["options", Quoted("")], ["descr", Quoted("")]])
    (home.dir / f"{tag}-lib-table").write_text(dump([f"{tag}_lib_table", ["version", 7], *rows]), encoding="utf-8")


def board_netlist(board):
    return {fp.GetReference(): {
        "value": fp.GetValue(), "footprint": fp.GetFPIDAsString(), "symbol": "",
        "fields": standard({f.GetName(): f.GetText() for f in fp.GetFields()}), "path": "", "dnp": fp.IsDNP(),
        "pins": {p.GetNumber(): {"net": p.GetNetname(), "name": p.GetPinFunction(), "type": p.GetPinType()}
                 for p in fp.Pads() if p.GetNumber()}} for fp in board.GetFootprints()}


def kind_of(ref, part):
    """The reference's letters, or R, C or L when the symbol is one, so that a shunt RS1 is a resistor."""
    plain = re.fullmatch(r"Device:([RCL])(_US|_Small|_Small_US|_Polarized\w*|_Iron\w*|_Ferrite\w*)?", part["symbol"])
    return plain[1] if plain else re.match(r"[A-Za-z]*", ref)[0].upper()


def by_hand(part):
    """Whether the user solders this part, so that the factory leaves it out."""
    return part["fields"].get("Hand", "").lower() in ("true", "yes", "1")


def nets_of(parts):
    nets = {}
    for ref, part in parts.items():
        for pin, info in part["pins"].items():
            if info["net"]:
                nets.setdefault(info["net"], []).append((ref, pin))
    return nets


def pins_named(part, key):
    """Pin numbers matching a pin number or, failing that, a pin name."""
    return [key] if key in part else [n for n, info in part.items() if info["name"] == key]


def is_ground(net):
    return bool(re.search(r"(^|/|_)(GND|VSS|0V)", net.upper()) or re.search(r"[ADP]GND$", net.upper()))


def number(text):
    """'4k7', '100nF', '2.2u' or '10 ohm' as a float, None when it is not a quantity."""
    text = str(text).replace("Ω", "").replace("µ", "u").replace("μ", "u").strip()
    match = re.match(r"^(\d*\.?\d+)\s*([pnumkKMGR]?)(\d*)", text)
    if not match:
        return None
    whole, prefix, tail = match.groups()
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}.get(prefix, 1)
    return float(f"{whole}.{tail}" if tail and "." not in whole else whole) * scale


def size_mm(box):
    return [round(box.GetWidth() / MM, 2), round(box.GetHeight() / MM, 2)]


def rectangles(boxes):
    """A polygon set of (x0, y0, x1, y1) boxes in nm."""
    poly = pcbnew.SHAPE_POLY_SET()
    for x0, y0, x1, y1 in boxes:
        poly.NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            poly.Append(round(x), round(y))
    poly.Simplify()
    return poly


def add_shape(board, kind, layer, *spots, width=MM // 10):
    shape = pcbnew.PCB_SHAPE(board, kind)
    shape.SetLayer(layer)
    shape.SetWidth(width)
    if kind == pcbnew.SHAPE_T_ARC:
        shape.SetArcGeometry(*spots)
    else:
        shape.SetStart(spots[0])
        shape.SetEnd(spots[1])
    board.Add(shape)
    return shape


def net_count(board):
    return sum(bool(name) and not name.startswith("unconnected-") for name in map(str, board.GetNetsByName()))


def edges(board):
    """The outline as polygons, empty when it is not closed."""
    poly = pcbnew.SHAPE_POLY_SET()
    found = board.GetBoardPolygonOutlines(poly, *([] if MAJOR == "9" else [False]))
    return poly if found else pcbnew.SHAPE_POLY_SET()


def frame(board):
    """Bounding box of the outline, or of whatever is on Edge.Cuts when it is not closed."""
    poly = edges(board)
    return poly.BBox() if poly.OutlineCount() else board.GetBoardEdgesBoundingBox()


def origin(board):
    """Top-left corner of the board outline; every coordinate in the API is relative to it."""
    box = frame(board)
    return box.GetX(), box.GetY()


def point(board, x, y):
    left, top = origin(board)
    return pcbnew.VECTOR2I(left + round(x * MM), top + round(y * MM))


def outline(board):
    poly = edges(board)
    if not poly.OutlineCount():
        raise ValueError("The board outline on Edge.Cuts is missing or not closed")
    return poly


def polygons(poly):
    """Every contour, holes included, as lists of (x, y) in nm."""
    chains = []
    for i in range(poly.OutlineCount()):
        chains.append(poly.Outline(i))
        chains += [poly.Hole(i, h) for h in range(poly.HoleCount(i))]
    return [[(c.CPoint(k).x, c.CPoint(k).y) for k in range(c.PointCount())] for c in chains]


def fill_zones(board):
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())


def distance(a, b):
    return math.hypot(a.x - b.x, a.y - b.y) / MM


def finding(severity, code, message, refs=(), nets=(), at=None, layer="", fix=""):
    """severity is error, warning or info; at is (x, y) in mm from the outline's top-left corner."""
    found = {"severity": severity, "code": code, "message": message, "refs": list(refs), "nets": list(nets),
             "at": at and [round(v, 2) for v in at], "layer": layer, "fix": fix}
    return {k: v for k, v in found.items() if v}
