"""A printable or machinable case built around the placed board."""
import json
import re
from io import StringIO
from pathlib import Path

import numpy as np
import pcbnew
from scipy.spatial import ConvexHull

from . import mesh
from .kicad import MM, Project, finding, origin, outline, polygons, run

DEFAULTS = {"style": "shell", "process": "fdm", "shape": "outline", "wall": 2, "floor": 2, "gap": 0.5, "corner": 1.5,
            "below": None, "above": None, "clearance": 0.4, "mounts": None, "screw": None, "openings": {},
            "labels": {}, "heights": {}, "caps": True, "vents": [], "loose": [], "tabs": None, "loops": None,
            "base": [], "lid": [], "features": []}
MIN_WALL = {"fdm": 0.8, "resin": 0.6, "nylon": 0.8, "cnc": 0.8}
# Socket cap screws, ISO 4762: head diameter, head height; pilot is the hole a screw taps in plastic.
SCREWS = {1.6: (3, 1.6, 1.3), 2: (3.8, 2, 1.6), 2.5: (4.5, 2.5, 2.05), 3: (5.5, 3, 2.5), 4: (7, 4, 3.3)}
LENGTHS = (4, 5, 6, 8, 10, 12, 16, 20, 25, 30, 35, 40, 45, 50, 60)
# Largest plug body each connector's standard allows, width by height.
PLUGS = {r"USB_?C|USB4\d{3}|TYPE-?C": (12.35, 6.5), r"USB_Micro|Micro-?USB": (10.6, 8.5), r"USB_A": (16, 8),
         r"Barrel": (11, 11)}
ROLES = {"mount": r"(Mounting|Plain)_?Hole(?!s)", "none": r"Jumper|TestPoint|Fiducial|Tag-Connect|NetTie",
         "screen": r"Display|OLED|LCD|TFT|EPD", "button": r"Button_Switch|\bSW_|Tactile", "led": r"LED",
         "connector": r"Conn|USB|JST|Pin(Header|Socket)|Jack|Terminal|DSUB|HDMI|RJ45|FPC|Card"}
PREFIXES = {"SW": "button", "BTN": "button", "DS": "screen", "LED": "led", "J": "connector", "P": "connector",
            "CN": "connector", "CON": "connector"}
SIDES = {"right": 0, "back": 90, "left": 180, "front": 270}
COLORS = {"base": (0.35, 0.47, 0.62), "lid": (0.62, 0.72, 0.82), "pcb": (0.1, 0.42, 0.22), "loose": (0.8, 0.65, 0.2)}
LIFT = 1.5


def role(fp):
    name = fp.GetFPIDAsString()
    named = next((r for r, pattern in ROLES.items() if re.search(pattern, name)), None)
    return named or PREFIXES.get(re.match(r"[A-Za-z]*", fp.GetReference())[0].upper(), "none")


def grow(poly, mm):
    grown = pcbnew.SHAPE_POLY_SET(poly)
    grown.Inflate(round(mm * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 20000)
    return grown


def near(one, other, gap=0):
    """Whether two bounding boxes come within gap of each other."""
    return all(max(a, c) - gap < min(b, d) for a, b, c, d in zip(one.min, one.max, other.min, other.max))


def arcs(points, tolerance=0.03):
    """KiCad's polygonised outline as (start, end) lines and (start, middle, end) arcs again."""
    points = np.array(points)
    steps = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
    points = np.roll(points, -int(steps.argmax()) - 1, axis=0)
    points = np.vstack((points, points[:1]))
    found, i, last = [], 0, len(points) - 1
    while i < last:
        end = i + 1
        for j in range(i + 3, last + 1):
            stretch, (a, m, c) = points[i:j + 1], points[[i, (i + j) // 2, j]]
            (ux, uy), (vx, vy) = m - a, c - a
            twice = 2 * (ux * vy - uy * vx)
            if abs(twice) < 1e-9:
                break
            u, v = ux * ux + uy * uy, vx * vx + vy * vy
            middle = a + np.array((vy * u - uy * v, ux * v - vx * u)) / twice
            radius = np.linalg.norm(a - middle)
            stride = np.linalg.norm(np.diff(stretch, axis=0), axis=1)
            if (abs(np.linalg.norm(stretch - middle, axis=1) - radius).max() > tolerance or stride.max() ** 2 > radius / 2
                    or not 0.1 < stride.sum() / radius < 3):
                break
            end = j
        found.append(tuple(map(tuple, points[[i, end]] if end == i + 1 else points[[i, (i + end) // 2, end]])))
        i = end
    return found


def less(poly, other):
    left = pcbnew.SHAPE_POLY_SET(poly)
    left.BooleanSubtract(other)
    return left


def rectangles(boxes):
    """A polygon set of (x0, y0, x1, y1) boxes in nm."""
    poly = pcbnew.SHAPE_POLY_SET()
    for x0, y0, x1, y1 in boxes:
        poly.NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            poly.Append(round(x), round(y))
    poly.Simplify()
    return poly


def solid_of(shape):
    """A solid from its JSON description, see make_case."""
    import build123d as b
    kind = shape["shape"]
    if kind == "box":
        made = b.Box(*shape["size"], align=(b.Align.CENTER, b.Align.CENTER, b.Align.MIN))
    elif kind == "cylinder":
        low = shape["d"] / 2
        top = shape.get("d2", shape["d"]) / 2
        align = (b.Align.CENTER, b.Align.CENTER, b.Align.MIN)
        made = b.Cylinder(low, shape["h"], align=align) if low == top else b.Cone(low, top, shape["h"], align=align)
    elif kind == "sphere":
        made = b.Sphere(shape["d"] / 2)
    elif kind == "text":
        made = b.extrude(b.Text(shape["text"], font_size=shape["size"]), shape["h"])
    elif kind in ("extrude", "revolve"):
        svg = f'<svg xmlns="http://www.w3.org/2000/svg"><path d="{shape["path"]}"/></svg>'
        faces = [f for f in b.import_svg(StringIO(svg), align=None) if isinstance(f, b.Face)]
        if not faces:
            raise ValueError(f"path is not a closed outline: {shape['path']}")
        made = b.Compound([b.Solid.extrude(f, b.Vector(0, 0, shape["h"])) if kind == "extrude"
                           else b.revolve(f, b.Axis.Y, shape.get("angle", 360)).solid() for f in faces])
        if kind == "revolve":
            made = made.rotate(b.Axis.X, 90)
    elif kind == "step":
        found = b.import_step(Path(shape["file"]).expanduser()).solids()
        made = found[shape["solid"]] if "solid" in shape else b.Compound(found)
    else:
        raise ValueError(f"unknown shape {kind}")
    x, y, z = shape.get("at", (0, 0, 0))
    placed = b.Location((x, -y, z), shape.get("rotate", (0, 0, 0))) * made
    copies = [b.Pos(dx, -dy, dz) * placed for dx, dy, dz in shape.get("copies", [])]
    return b.Compound([placed, *copies]) if copies else placed


class Case:
    """World frame: x right, y up the page, z = 0 at the board's underside. The API's y points down."""

    def __init__(self, home, settings):
        try:
            import build123d as b
        except ModuleNotFoundError as missing:
            raise RuntimeError("Cases need build123d: pip install 'copperio[case]'") from missing
        self.b, self.home, self.s = b, home, settings
        self.board = home.load()
        self.left, self.top = origin(self.board)
        self.findings, self.unverified, self.screws, self.openings = [], [], [], {}
        self.read_parts()
        self.plan()
        self.build()

    def xy(self, at):
        return (at.x - self.left) / MM, (self.top - at.y) / MM

    def prism(self, poly, low, high):
        b, solids = self.b, []
        for i in range(poly.OutlineCount()):
            chains = [poly.Outline(i)] + [poly.Hole(i, h) for h in range(poly.HoleCount(i))]
            wires = [b.Wire([b.Edge.make_line(*e) if len(e) == 2 else b.Edge.make_three_point_arc(*e)
                             for e in arcs([self.xy(c.CPoint(k)) for k in range(c.PointCount())])]) for c in chains]
            solids.append(b.Solid.extrude(b.Face(wires[0], wires[1:]), b.Vector(0, 0, high - low)))
        return b.Pos(0, 0, low) * b.Compound(solids)

    def rod(self, x, y, low, high, d):
        return self.b.Pos(x, y, (low + high) / 2) * self.b.Cylinder(d / 2, high - low)

    def block(self, low, high):
        size = [h - l for l, h in zip(low, high)]
        return self.b.Pos(*[(l + h) / 2 for l, h in zip(low, high)]) * self.b.Box(*size)

    def read_parts(self):
        b, s = self.b, self.s
        self.home.out.mkdir(parents=True, exist_ok=True)
        step = self.home.out / "board.step"
        run("pcb", "export", "step", "-f", "--subst-models", "--no-dnp", "--user-origin",
            f"{self.left / MM}x{self.top / MM}mm", "-o", step, self.home.pcb)
        placed = {}
        for fp in self.board.GetFootprints():
            for model in fp.Models():
                placed.setdefault(Path(model.m_Filename).stem, []).append(fp)
        self.fps = {fp.GetReference(): fp for fp in self.board.GetFootprints()}
        unknown = {*s["heights"], *s["openings"], *s["labels"], *(s["mounts"] or ())} - self.fps.keys()
        if unknown:
            raise ValueError(f"Not on the board: {', '.join(sorted(unknown))}")
        self.parts, bodies = {}, []
        for child in b.import_step(step).children:
            if not child.faces():
                continue
            if child.label not in placed:
                bodies.append(child)
                continue
            c = child.bounding_box().center()
            fp = min(placed[child.label], key=lambda f: np.hypot(*np.subtract(self.xy(f.GetPosition()), (c.X, c.Y))))
            self.parts.setdefault(fp.GetReference(), []).append(child)
        self.pcb = b.Compound(bodies)
        self.thick = self.pcb.bounding_box().max.Z
        self.parts = {ref: b.Compound(shapes) for ref, shapes in self.parts.items()}
        for ref, height in s["heights"].items():
            box = self.fps[ref].GetBoundingBox(False)
            (x0, y1), (x1, y0) = self.xy(box.GetOrigin()), self.xy(box.GetEnd())
            z = (-height, 0) if self.fps[ref].IsFlipped() else (self.thick, self.thick + height)
            self.parts[ref] = self.block((x0, y0, z[0]), (x1, y1, z[1]))
            self.unverified.append(f"{ref} is taken as a {height} mm high box, as given in heights")
        for ref, fp in self.fps.items():
            if ref not in self.parts and role(fp) not in ("mount", "none") and not fp.IsDNP():
                used = role(fp) in ("connector", "button", "screen")
                self.findings.append(finding(
                    "error" if used else "warning", "case_no_model",
                    f"{ref} has no 3D model, so the case {'has no opening for' if used else 'ignores'} it", [ref],
                    at=self.api(*self.xy(fp.GetPosition())), fix=f'Set heights: {{"{ref}": mm}} to reserve its room'))
        self.boxes = {ref: shape.bounding_box() for ref, shape in self.parts.items()}

    def api(self, x, y):
        return x, -y

    def plan(self):
        """Heights, screws and outlines everything else is built from."""
        s = self.s
        self.edge = outline(self.board)
        self.mounts = []
        for ref, fp in self.fps.items():
            drill = max((min(p.GetDrillSize()) / MM for p in fp.Pads()), default=0)
            if (ref in s["mounts"] if s["mounts"] is not None else role(fp) == "mount" and 1.7 <= drill <= 5):
                size = s["screw"] or max((d for d in SCREWS if d < drill), default=min(SCREWS))
                self.mounts.append((ref, *self.xy(fp.GetPosition()), size))
        above = max((box.max.Z for box in self.boxes.values()), default=self.thick) - self.thick
        below = -min((box.min.Z for box in self.boxes.values()), default=0)
        for item in s["loose"]:
            if item.get("side", "below") == "below":
                below = max(below, 0) + item["size"][2]
            else:
                above += item["size"][2]
        grip = max((2 * m[3] + 1.5 - s["floor"] for m in self.mounts), default=0)
        self.below = s["below"] if s["below"] is not None else max(below + 0.8, grip, 1)
        self.above = s["above"] if s["above"] is not None else max(above + 1, 3)
        while s["above"] is None and s["style"] == "shell" and any(not self.screw(m[3]) for m in self.mounts):
            self.above += 0.25
        self.ceiling = self.thick + self.above
        self.bottom, self.roof = -self.below - s["floor"], self.ceiling + s["floor"]
        self.lip = min(2, self.above / 2)
        shape = self.edge
        if s["shape"] == "box":
            box = shape.BBox()
            shape = rectangles([(box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom())])
        points = np.array(polygons(self.edge)[0])
        self.hull = points[ConvexHull(points).vertices].tolist()
        notches = pcbnew.SHAPE_POLY_SET()
        notches.NewOutline()
        for x, y in self.hull:
            notches.Append(x, y)
        notches.BooleanIntersection(rectangles(map(self.sheet, self.boxes.values())))
        room = pcbnew.SHAPE_POLY_SET()
        room.AddOutline(shape.Outline(0))
        room.BooleanAdd(notches)
        room.Inflate(round(s["gap"] * MM), pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, 20000)
        self.cavity = grow(grow(room, -s["corner"]), s["corner"])
        self.outer = grow(self.cavity, s["wall"])

    def sheet(self, box):
        """A build123d bounding box as board nm, y down."""
        return (self.left + box.min.X * MM, self.top - box.max.Y * MM, self.left + box.max.X * MM,
                self.top - box.min.Y * MM)

    def screw(self, d):
        """(height of the tip, length) of the longest standard screw that reaches from lid to base post."""
        tip = -min(2.5 * d, self.below + self.s["floor"] - 1.5)
        roof = self.thick + self.above + self.s["floor"]
        fits = [n for n in LENGTHS if self.thick + 2 <= tip + n <= roof - SCREWS[d][1]]
        return fits and (tip, fits[-1])

    def facing(self, ref, angle=None):
        """The outline edge a part looks out over: (how far it reaches past it, its angle, its offset)."""
        box, fp = self.boxes[ref], self.fps[ref]
        centre = np.array((box.center().X, box.center().Y))
        corners = np.array([(x, y) for x in (box.min.X, box.max.X) for y in (box.min.Y, box.max.Y)])
        turn = fp.GetOrientationDegrees() + (0 if "PinHeader" in fp.GetFPIDAsString() else -90)
        front = np.array((np.cos(np.radians(turn)), np.sin(np.radians(turn))))
        found = []
        for chain in (polygons(self.edge)[0], self.hull):
            chain = [np.array(((x - self.left) / MM, (self.top - y) / MM)) for x, y in chain]
            sides = list(zip(chain, chain[1:] + chain[:1]))
            turning = np.sign(sum(a[0] * b[1] - a[1] * b[0] for a, b in sides))
            found += self.outlooks(sides, turning, centre, corners, front, angle)
        return max(found)[2:] if found else None

    @staticmethod
    def outlooks(sides, turning, centre, corners, front, angle):
        found = []
        for a, b in sides:
            length = np.linalg.norm(b - a)
            if length == 0:
                continue
            along = (b - a) / length
            normal = np.array((along[1], -along[0])) * turning
            heading = np.degrees(np.arctan2(normal[1], normal[0])) % 360
            off_axis = 0 if angle is None else abs((heading - angle + 180) % 360 - 180)
            if not -0.5 <= (centre - a) @ along <= length + 0.5 or off_axis > 45:
                continue
            reach = (corners @ normal).max() - a @ normal
            beyond = centre @ normal > a @ normal
            square = max(abs(normal @ front), abs(normal[0] * front[1] - normal[1] * front[0]))
            found.append((not beyond, reach + (2 if normal @ front > 0.9 else 0) - 8 * (1 - square), reach, heading, a @ normal))
        return found

    def opening(self, ref, kind, wish):
        """(cutting solid, plug solid or None, summary) for one part."""
        b, s = self.b, self.s
        fp, box, name = self.fps[ref], self.boxes[ref], self.fps[ref].GetFPIDAsString()
        side, c = wish.get("side"), s["clearance"]
        edge = self.facing(ref, SIDES.get(side, side) if side not in ("top", "bottom", None) else None)
        plug = next((size for pattern, size in PLUGS.items() if re.search(pattern, name)), None)
        if side is None:
            upright = "bottom" if fp.IsFlipped() else "top"
            limit = -np.inf if plug or "Horizontal" in name else -5 if kind == "connector" else -0.5
            side = "edge" if edge and edge[0] > limit and "Vertical" not in name else upright
        round_ = wish.get("shape", "round" if kind == "led" or kind == "button" and re.search(
            "Push|Tact|KMR|EVQ|B3", name) else "rect") == "round"
        if side in ("top", "bottom"):
            centre, size = (box.center().X, box.center().Y), (box.size.X, box.size.Y)
            if round_:
                size = [min(5, *size) if kind == "button" else max(2, min(5, *size))] * 2
            w, h = wish.get("size") or [v + (0 if round_ else 2 * c) for v in size]
            dx, dy = wish.get("offset", (0, 0))
            x, y = centre[0] + dx, centre[1] - dy
            low, high = ((min(box.max.Z, self.ceiling) - 0.2, self.roof + 1) if side == "top"
                         else (self.bottom - 1, max(box.min.Z, -self.below) + 0.2))
            tool = (self.rod(x, y, low, high, w) if round_
                    else self.block((x - w / 2, y - h / 2, low), (x + w / 2, y + h / 2, high)))
            return tool, None, {"side": side, "size": [w, h], "at": self.api(x, y), "round": round_}
        if not edge:
            raise ValueError(f"{ref} does not face the board edge asked for")
        reach, angle, offset = edge
        turned = self.parts[ref].rotate(b.Axis.Z, -angle).bounding_box()
        front = turned.max.X
        skin = mesh.triangles(self.parts[ref].rotate(b.Axis.Z, -angle))
        face = skin[skin[..., 0].max(1) > min(front, offset) - 0.3][..., 2]
        w, h, z = turned.size.Y, np.ptp(face), (face.max() + face.min()) / 2
        recess = offset + s["gap"] + s["wall"] - front
        if plug and recess > 0.5:
            w, h = max(w, plug[0]), max(h, plug[1])
        if round_:
            w = h = min(w, h, 5)
        w, h = wish.get("size") or (w + 2 * c, h + 2 * c)
        dx, dz = wish.get("offset", (0, 0))
        y, z = turned.center().Y + dx, z + dz
        start, end = min(front, offset) - 1.5, offset + s["gap"] + s["wall"] + 1
        if round_:
            tool = b.Pos((start + end) / 2, y, z) * b.Rot(0, 90, 0) * b.Cylinder(w / 2, end - start)
        else:
            tool = self.block((start, y - w / 2, z - h / 2), (end, y + w / 2, z + h / 2))
        if reach > 0 or z - h / 2 < self.thick + self.lip:
            low, high = min(z - h / 2, self.thick), max(z + h / 2, self.thick + self.lip)
            half, middle = (turned.size.Y / 2 + c, turned.center().Y) if reach > 0 else (w / 2, y)
            tool += self.block((start, middle - half, low), (end, middle + half, high))
        path = plug and self.block((front + 0.5, y - plug[0] / 2, z - plug[1] / 2),
                                   (front + 15, y + plug[0] / 2, z + plug[1] / 2)).rotate(b.Axis.Z, angle)
        x, y = np.array(((np.cos(np.radians(angle)), -np.sin(np.radians(angle))),
                         (np.sin(np.radians(angle)), np.cos(np.radians(angle))))) @ (offset + s["gap"], y)
        return tool.rotate(b.Axis.Z, angle), path, {"side": round(angle) % 360, "size": [w, h], "at": self.api(x, y),
                                                    "round": round_, "recess": recess}

    def cut_openings(self):
        self.tools, self.plugs, self.caps, sides = [], {}, {}, {}
        for ref in self.parts:
            kind, wish = role(self.fps[ref]), self.s["openings"].get(ref, {})
            if wish is False or not wish and kind in ("mount", "none"):
                continue
            tool, plug, about = self.opening(ref, kind, wish)
            if "side" not in wish:
                self.unverified.append(f"{ref} opens to {about['side']}, judged from its place and footprint name")
            self.tools.append(tool)
            box = tool.bounding_box()
            for other in sides.get(about["side"], []):
                flat = about["side"] in ("top", "bottom")
                spans = [(min(a, c), max(b, d)) if flat else sorted((max(a, c), min(b, d)))
                         for a, b, c, d in zip(other.min, other.max, box.min, box.max)]
                if near(box, other, 1.2) and (flat or about["side"] % 90 == 0):
                    self.tools.append(self.block([a - 0.01 for a, _ in spans], [b + 0.01 for _, b in spans]))
            sides.setdefault(about["side"], []).append(box)
            self.openings[ref] = {k: [round(float(i), 2) for i in v] if isinstance(v, (list, tuple)) else
                                  round(float(v), 2) if isinstance(v, float) else v for k, v in about.items()}
            if plug:
                self.plugs[ref] = plug
            if ref in self.s["labels"]:
                self.tools.append(self.label(self.s["labels"][ref], about))
        if self.s["caps"]:
            self.add_caps()

    def label(self, text, about):
        """Letters cut 0.4 mm into the lid, just inside the opening they name."""
        (x, y), (_, h) = about["at"], about["size"]
        if about["side"] in ("top", "bottom"):
            y += h / 2 + 3
        else:
            x -= 4 * np.cos(np.radians(about["side"]))
            y += 4 * np.sin(np.radians(about["side"]))
        turn = about["side"] % 180 if isinstance(about["side"], int) else 0
        return solid_of({"shape": "text", "text": text, "size": 3.5, "h": 1, "at": [x, y, self.roof - 0.4],
                         "rotate": [0, 0, turn]})

    def add_caps(self):
        """A loose plunger under each push-button hole and a light pipe under each LED hole, held in by a flange."""
        holes = {r: o for r, o in self.openings.items() if o["round"] and o["side"] == "top"}
        for ref, o in holes.items():
            (x, y), d = o["at"], o["size"][0]
            low = self.boxes[ref].max.Z + 0.1
            flange = d + 2
            crowded = any(np.hypot(x - q["at"][0], y - q["at"][1]) < (flange + q["size"][0] + 2) / 2 + 0.3
                          for r, q in holes.items() if r != ref)
            if crowded or self.ceiling - low < 1.4:
                continue
            proud = 1 if role(self.fps[ref]) == "button" else 0
            top = self.ceiling - 0.2
            self.caps[f"cap_{ref}"] = (self.rod(x, -y, low, self.roof + proud, d - 0.4)
                                       + self.rod(x, -y, top - 1, top, flange))

    def shells(self):
        """The solids that make each half before anything is cut from them."""
        s, half = self.s, self.s["wall"] / 2
        floor, roof = (self.bottom, -self.below), (self.ceiling, self.roof)
        if s["style"] == "sheets":
            return [self.prism(self.outer, *floor)], [self.prism(self.outer, *roof)]
        wall, joint = less(self.outer, self.cavity), self.thick + self.lip
        base = [self.prism(self.outer, *floor), self.prism(wall, -self.below, self.thick),
                self.prism(less(grow(self.cavity, half - 0.1), self.cavity), self.thick, joint)]
        lid = [self.prism(self.outer, *roof), self.prism(wall, joint + 0.2, self.ceiling),
               self.prism(less(self.outer, grow(self.cavity, half)), self.thick, joint + 0.2)]
        if len(self.mounts) < 2:
            middle, ridge = self.thick + self.lip / 2, grow(self.cavity, half + 0.1)
            base += [self.prism(less(ridge, self.cavity), middle - 0.4, middle + 0.4), self.ledge(-self.below, 0)]
            lid.append(self.ledge(self.thick + 0.15, self.ceiling))
            self.cuts["lid"].append(self.prism(less(grow(self.cavity, half + 0.2), self.cavity), middle - 0.5, middle + 0.5))
        return base, lid

    def ledge(self, low, high):
        """A rim that traps the board's edge, interrupted where parts and openings are."""
        solids = [*self.boxes.values(), *(tool.bounding_box() for tool in self.tools)]
        keep = [self.sheet(box) for box in solids if box.min.Z < high and box.max.Z > low]
        for pad in (p for fp in self.fps.values() for p in fp.Pads()):
            if pad.GetDrillSize().x or pad.IsOnLayer(pcbnew.F_Cu if low > 0 else pcbnew.B_Cu):
                box = pad.GetBoundingBox()
                keep.append((box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom()))
        rim = less(grow(self.cavity, 0.2), grow(self.edge, -1.2))
        if keep:
            rim = less(rim, grow(rectangles(keep), 0.4))
        return self.prism(grow(grow(rim, -0.5), 0.5), low, high)

    def fasten(self, add):
        b, posts, columns = self.b, [], []
        for ref, x, y, d in self.mounts:
            head, _, pilot = SCREWS[d]
            if self.s["style"] == "sheets":
                hole = self.rod(x, y, self.bottom - 1, self.roof + 1, d + 0.4)
                self.cuts["base"].append(hole)
                self.cuts["lid"].append(hole)
                self.screws.append({"mount": ref, "screw": f"M{d:g}",
                                    "spacers_mm": [round(self.below, 2), round(self.above, 2)]})
                continue
            fit = self.screw(d)
            if not fit:
                self.findings.append(finding("error", "case_screw", f"No standard M{d:g} screw fits at {ref}", [ref],
                                             at=self.api(x, y), fix="Raise above or below, or set another screw"))
                continue
            tip, seat = fit[0], sum(fit)
            posts.append(self.rod(x, y, -self.below, 0, 2.2 * d))
            columns += [self.rod(x, y, self.thick, self.ceiling, 2.2 * d),
                        self.rod(x, y, min(seat - 1.5, self.ceiling - 0.1), self.ceiling, head + 2.8)]
            self.cuts["base"].append(self.rod(x, y, tip - 0.5, 1, pilot))
            self.cuts["lid"] += [self.rod(x, y, 0, self.roof + 1, d + 0.4),
                                 self.rod(x, y, seat, self.roof + 1, head + 0.4)]
            self.screws.append({"mount": ref, "screw": f"M{d:g}x{fit[1]}"})
        if posts:
            hull = self.prism(self.outer, self.bottom, self.roof)
            add["base"].append(b.Compound(posts) & hull)
            add["lid"] += (b.Compound([c]) & hull for c in columns)

    def vents(self):
        """Slots over the middle of the case that keep clear of screws and openings."""
        area = grow(self.cavity, -3)
        box = area.BBox()
        keep = [self.sheet(self.rod(x, y, 0, 1, SCREWS[d][0] + 5).bounding_box()) for _, x, y, d in self.mounts]
        for tool in self.tools:
            keep.append(self.sheet(tool.bounding_box()))
        if keep:
            area = less(area, grow(rectangles(keep), 1.5))
        slots = rectangles([(x, box.GetTop(), x + 1.6 * MM, box.GetBottom())
                            for x in range(box.GetLeft() + 2 * MM, box.GetRight() - 2 * MM, 4 * MM)])
        slots.BooleanIntersection(area)
        slots = grow(grow(slots, -0.75), 0.75)
        for i in reversed(range(slots.OutlineCount())):
            if abs(slots.Outline(i).Area()) < 6 * MM * MM:
                slots.DeletePolygon(i)
        return slots

    def extras(self, add):
        """Trays for loose parts, wall tabs and strap loops."""
        s = self.s
        box = self.outer.BBox()
        x0, x1 = (box.GetLeft() - self.left) / MM, (box.GetRight() - self.left) / MM
        y0, y1 = (box.GetTop() - self.top) / MM, (box.GetBottom() - self.top) / MM
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        for item in s["loose"]:
            (x, y), (w, d, h) = item["at"], item["size"]
            low = item.get("side", "below") == "below"
            z = -self.below if low else self.ceiling - h * 0.6
            tray = self.block((x - w / 2 - 1.7, -y - d / 2 - 1.7, z), (x + w / 2 + 1.7, -y + d / 2 + 1.7, z + h * 0.6))
            tray -= self.block((x - w / 2 - 0.5, -y - d / 2 - 0.5, z - 1), (x + w / 2 + 0.5, -y + d / 2 + 0.5, z + h + 1))
            tray -= self.block((x - w / 4, -y - d, z - 1), (x + w / 4, -y + d, z + h + 1))
            add["base" if low else "lid"].append(tray)
            bottom = -self.below if low else self.ceiling - h
            self.loose[item["name"]] = self.block((x - w / 2, -y - d / 2, bottom + 0.05),
                                                  (x + w / 2, -y + d / 2, bottom + h - 0.05))
            if "window" in item:
                ww, wd = item["window"]
                ends = (self.bottom - 1, -self.below + 0.1) if low else (self.ceiling - 0.1, self.roof + 1)
                self.cuts["base" if low else "lid"].append(self.block((x - ww / 2, -y - wd / 2, ends[0]),
                                                                      (x + ww / 2, -y + wd / 2, ends[1])))
        room = self.prism(self.cavity, self.bottom - 1, self.roof + 1)
        if s["tabs"]:
            r = s["tabs"] + 3
            for x, way in ((x0, -1), (x1, 1)):
                hole = self.rod(x + way * r, -cy, self.bottom - 1, self.roof, s["tabs"] + 0.5)
                tab = self.rod(x + way * r, -cy, self.bottom, self.bottom + 3, 2 * r) + self.block(
                    (min(x - way * 4, x + way * r), -cy - r, self.bottom), (max(x - way * 4, x + way * r), -cy + r, self.bottom + 3))
                add["base"].append(tab - hole - room)
        if s["loops"]:
            long = x1 - x0 >= y1 - y0
            w = s["loops"] + 6
            for end, way in ((x0, -1), (x1, 1)) if long else ((-y1, -1), (-y0, 1)):
                bars = []
                for close, far, width, low, high in ((-4, 5.5, w, self.bottom, self.bottom + 4),
                                                    (0.3, 3, s["loops"], self.bottom - 1, self.bottom + 5)):
                    a, z = sorted((end + way * close, end + way * far))
                    m = -cy if long else cx
                    across = (m - width / 2, m + width / 2)
                    bars.append(self.block((a, across[0], low), (z, across[1], high)) if long else
                                self.block((across[0], a, low), (across[1], z, high)))
                add["base"].append(bars[0] - bars[1] - room)

    def own(self, shape):
        """A shape of the caller's; a STEP file placed "at": "mounts" is laid so its bosses meet the mounting holes."""
        if shape.get("at") != "mounts":
            return solid_of(shape)
        b = self.b
        made = solid_of({k: v for k, v in shape.items() if k != "at"})
        targets = np.array([(x, y) for _, x, y, _ in self.mounts])
        best = (0,)
        for turn in range(0, 360, 90):
            turned = made.rotate(b.Axis.Z, turn)
            bosses = [f for f in turned.faces().filter_by(b.GeomType.CYLINDER)
                      if f.radius < 3 and abs(f.axis_of_rotation.direction.Z) > 0.999]
            spots = np.array([(f.axis_of_rotation.position.X, f.axis_of_rotation.position.Y) for f in bosses])
            for shift in (t - s for t in targets for s in spots):
                apart = np.linalg.norm(targets[:, None] - (spots + shift)[None], axis=2)
                met = int((apart.min(1) < 0.3).sum())
                if met > best[0]:
                    height = max(f.bounding_box().max.Z for f, d in zip(bosses, apart.min(0)) if d < 0.3)
                    best = met, b.Pos(*shift, -height) * turned
        if best[0] < 2:
            raise ValueError(f"No two holes of {shape['file']} line up with the board's mounting holes; give it at and rotate")
        self.unverified.append(f"{shape['file']} was placed by {best[0]} of {len(targets)} mounting holes")
        return best[1]

    def build(self):
        b, s = self.b, self.s
        self.loose, self.cuts = {}, {"base": [], "lid": []}
        self.cut_openings()
        add = dict(zip(("base", "lid"), self.shells()))
        for name in add:
            add[name] = [self.own(shape) for shape in s[name]] or add[name]
        self.extras(add)
        self.fasten(add)
        for name in s["vents"]:
            low, high = (self.bottom - 1, -self.below + 0.1) if name == "base" else (self.ceiling - 0.1, self.roof + 1)
            self.cuts[name].append(self.prism(self.vents(), low, high))
        pieces = {name: add[name][0] + add[name][1:] - (self.cuts[name] + self.tools) for name in add}
        for f in s["features"]:
            name, op = f.get("on", "lid"), f["op"]
            if op in ("round", "chamfer"):
                level = f.get("edges", "top")
                if level == "vertical":
                    edges = pieces[name].edges().filter_by(b.Axis.Z)
                else:
                    flat = pieces[name].faces().filter_by(b.Plane.XY).group_by(b.Axis.Z)[-1 if level == "top" else 0]
                    edges = flat.sort_by(b.SortBy.AREA)[-1].outer_wire().edges()
                try:
                    pieces[name] = (b.fillet if op == "round" else b.chamfer)(edges, f["size"])
                except ValueError as problem:
                    raise ValueError(f"The {level} edges of {name} cannot take a {op} of {f['size']} mm; try a smaller one"
                                     ) from problem
            elif op == "part":
                pieces[f["name"]] = solid_of(f)
            else:
                pieces[name] = pieces[name] + solid_of(f) if op == "add" else pieces[name] - solid_of(f)
        self.pieces = {name: b.Compound(piece.solids()) for name, piece in (pieces | self.caps).items()}

    @staticmethod
    def shared(one, other):
        return sum(abs(s.volume) for s in (one & other or []))

    def check(self):
        """What would stop the case being made, closed or used, measured on the solids."""
        found, contents = self.findings, {**self.parts, **self.loose, "pcb": self.pcb}
        sizes = {name: shape.bounding_box() for name, shape in contents.items()}

        def hits(shape, names, skip=()):
            box = shape.bounding_box()
            for name in names:
                size = sizes[name]
                if name in skip or not near(box, size):
                    continue
                inside = shape & self.block(tuple(size.min), tuple(size.max))
                volume = inside and sum(self.shared(inside, solid) for solid in contents[name].solids()
                                        if near(solid.bounding_box(), inside.bounding_box()))
                if volume and volume > 0.05:
                    yield name, volume

        for name, piece in self.pieces.items():
            solids = piece.solids()
            if len(solids) != 1 or not piece.is_valid:
                found.append(finding("error", "case_solid", f"{name} is {len(solids)} separate solids, not one valid piece"
                                     if len(solids) != 1 else f"{name} is not a valid solid",
                                     fix="Make added shapes overlap the piece they belong to"))
            for other, volume in hits(piece, contents):
                box = sizes[other].center()
                found.append(finding("error", "case_collision", f"{name} runs into {other} by {volume:.1f} mm³",
                                     [other], at=self.api(box.X, box.Y)))
            thin, where = mesh.thinnest(mesh.triangles(piece))
            least = self.s.get("min_wall", MIN_WALL[self.s["process"]])
            if thin < least - 0.05:
                found.append(finding("warning", "case_thin", f"{name} is {thin:.2f} mm thick at height {where[2]:.1f}; "
                                     f"{self.s['process']} needs {least} mm", at=[float(v) for v in self.api(where[0], where[1])]))
        for name, way in (("lid", 1), ("base", -1)):
            blocked = {other for other, _ in hits(self.b.Pos(0, 0, way * LIFT) * self.pieces[name], contents)}
            if blocked:
                found.append(finding("error", "case_assembly", f"The {name} cannot be put on past {', '.join(sorted(blocked))}",
                                     sorted(blocked - {"pcb"}), fix="Widen or lengthen the opening there"))
        for ref, plug in self.plugs.items():
            blocked = [name for name, _ in hits(plug, contents, (ref,))]
            blocked += [name for name in ("base", "lid") if self.shared(plug, self.pieces[name]) > 0.05]
            if blocked:
                found.append(finding("error", "case_plug", f"A plug in {ref} would hit {', '.join(blocked)}", [ref],
                                     at=self.openings[ref]["at"],
                                     fix=f"Move {ref} towards the board edge, or widen its opening"))
        return found

    def sizes(self):
        box = self.b.Compound(list(self.pieces.values())).bounding_box()
        return {"outside_mm": [round(v, 2) for v in box.size],
                "heights_mm": {"bottom": round(self.bottom, 2), "floor": round(-self.below, 2), "board": [0, round(self.thick, 2)],
                               "ceiling": round(self.ceiling, 2), "roof": round(self.roof, 2)}}

    def folder(self):
        folder = self.home.out / "case"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write(self):
        b, folder = self.b, self.folder()
        for old in folder.iterdir():
            old.unlink()
        for name, piece in self.pieces.items():
            piece.label = name
            b.export_step(piece, folder / f"{name}.step")
            flipped = piece.rotate(b.Axis.X, 180) if name == "lid" else piece
            b.export_stl(flipped, folder / f"{name}.stl", tolerance=0.02)
            if self.s["style"] == "sheets" and name in ("base", "lid"):
                drawing = b.ExportDXF()
                drawing.add_shape(b.Pos(0, 0, -piece.bounding_box().min.Z) * piece.faces().sort_by(b.Axis.Z)[0])
                drawing.write(folder / f"{name}.dxf")
        self.pcb.label = "board"
        b.export_step(b.Compound(label="case", children=[self.pcb, *self.pieces.values()]), folder / "assembly.step")
        (folder / "assembly.md").write_text(self.instructions(), encoding="utf-8")
        return sorted(str(path) for path in folder.iterdir())

    def instructions(self):
        counts = {}
        for screw in self.screws:
            counts[screw["screw"]] = counts.get(screw["screw"], 0) + 1
        fixings = [f"- {n} x {name} socket cap screw (ISO 4762)" for name, n in counts.items()]
        if self.s["style"] == "sheets" and self.screws:
            lower, upper = self.screws[0]["spacers_mm"]
            fixings += [f"- {len(self.screws)} spacers of {lower} mm and {len(self.screws)} of {upper} mm, and a nut each"]
        steps = [f"Put {', '.join(item['name'] for item in self.s['loose'])} in place." if self.s["loose"] else "",
                 "Lower the board onto the base.",
                 f"Lay the lid upside down and drop in {', '.join(self.caps)}, then bring the two halves together." if self.caps else
                 "Put the lid on.",
                 "Drive the screws in from the lid." if self.screws else "Press the lid down until it clicks."]
        size = " x ".join(f"{v:g}" for v in self.sizes()["outside_mm"])
        return "\n".join([f"# {self.home.name} case", "", f"{size} mm, {self.s['process']}", "", "## Pieces", "",
                          *(f"- {name}" for name in self.pieces), *fixings, "", "## Steps", "",
                          *(f"{i}. {step}" for i, step in enumerate(filter(None, steps), 1)), ""])


def settings(home, changes):
    path = home.dir / "case.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    unknown = set(changes) - set(DEFAULTS) - {"min_wall"}
    if unknown:
        raise ValueError(f"unknown case settings: {', '.join(sorted(unknown))}")
    return {k: v for k, v in (saved | changes).items() if v is not None}


def closed_up(case, spread=0):
    """Every piece as (name, solid), the lid and caps raised by spread."""
    for name, piece in case.pieces.items():
        yield name, case.b.Pos(0, 0, 0 if name == "base" else spread) * piece


def make_case(project: str, changes: dict | None = None) -> dict:
    """Build a case round the placed board, save its settings in case.json and check it on real solids: collisions,
    putting it together, plug access, wall thickness. Writes output/case: STEP of the closed case, STEP and STL of each
    piece (DXF too for sheets) and assembly.md. Call with no changes to read the case as it stands. For simulate_heat inside
    it, put outside_mm in the spec as air.case_mm.

    Coordinates are the board's: mm, x right, y down from the outline's top-left corner; z = 0 is the board's underside,
    up is positive. changes are merged into case.json, null restores a default:
    style: shell | sheets (two flat plates on spacers). process: fdm | resin | nylon | cnc. shape: outline | box.
    wall, floor, gap (board to wall), corner (inside radius), clearance (round openings), min_wall: mm.
    below, above: mm of room under and over the board, else from its parts. heights: {"J1": mm} for parts with no model.
    mounts: [refs] of the mounting holes used; screw: 1.6 | 2 | 2.5 | 3 | 4. Fewer than two holes makes a snap-fit case.
    openings: {"J1": false | {"side": top | bottom | left | right | front | back | degrees, "shape": rect | round,
      "size": [w, h], "offset": [along, up]}}; connectors, buttons, LEDs and screens get one by themselves.
    labels: {"J1": "USB"} beside openings. caps: button caps and light pipes. vents: ["lid", "base"].
    loose: [{"name", "size": [x, y, z], "at": [x, y], "side": below | above, "window": [w, h]?}], a battery or a screen.
    tabs: screw size of wall tabs. loops: strap width.
    features: made in order, [{"op": add | cut | part | round | chamfer, "on": piece, ...}]. round and chamfer take
      size and edges: top | bottom (the rim) | vertical. The rest take a shape, and part a name:
      {"shape": "box", "size": [x, y, z]}, {"shape": "cylinder", "d", "d2"?, "h"}, {"shape": "sphere", "d"},
      {"shape": "text", "text", "size", "h"}, {"shape": "extrude", "path": SVG path, "h"},
      {"shape": "revolve", "path": SVG path of radius and depth, "angle"?}, {"shape": "step", "file", "solid"?},
      each with "at": [x, y, z] of the middle of its underside, "rotate": [x, y, z] degrees, "copies": [[dx, dy, dz]].
    base, lid: [shapes] of your own in place of that half; posts, screws and openings are still made in it. A case you drew
      elsewhere goes here as a step with "at": "mounts", which lines it up with the mounting holes."""
    home = Project(project)
    kept = settings(home, changes or {})
    case = Case(home, DEFAULTS | kept)
    (home.dir / "case.json").write_text(json.dumps(kept, indent=1), encoding="utf-8")
    return {"settings": case.s, "findings": case.check(), "unverified": case.unverified, "openings": case.openings, "screws": case.screws,
            **case.sizes(), "files": case.write()}


def view_case(project: str, look: str = "closed", azimuth: float = -60, elevation: float = 35) -> Path:
    """Picture of the saved case. look: closed, exploded, open (no lid), or section (cut through the middle).
    azimuth turns round it in degrees, -90 seeing the board's front edge; elevation 90 looks straight down."""
    case = Case(home := Project(project), DEFAULTS | settings(home, {}))
    spread = case.roof - case.bottom if look == "exploded" else 0
    meshes = [(mesh.triangles(piece), COLORS.get(name, COLORS["loose"])) for name, piece in closed_up(case, spread)
              if look != "open" or name == "base"]
    meshes.append((mesh.triangles(case.pcb), COLORS["pcb"]))
    meshes += [(mesh.triangles(part), (0.25, 0.25, 0.27)) for part in case.parts.values()]
    meshes += [(mesh.triangles(part), COLORS["loose"]) for part in case.loose.values()]
    box = case.pcb.bounding_box()
    across = 0 if abs(np.cos(np.radians(azimuth))) > 0.707 else 1
    middle = tuple(box.center())[across]
    facing = np.sign((np.cos, np.sin)[across](np.radians(azimuth)))
    return mesh.picture(meshes, case.folder() / f"{look}.png", azimuth, elevation,
                        (across, middle, facing) if look == "section" else None)


TOOLS = [make_case, view_case]
