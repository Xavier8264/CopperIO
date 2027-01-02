"""Board shape, part placement, pours and silkscreen."""
import copy
import json
import math
import re

import numpy as np

from .kicad import (FABS, MM, Project, add_shape, distance, fill_zones, frame, is_ground, library_table, nets_of, origin,
                    outline, pcbnew, pins_named, point, polygons, size_mm)
from .parts import footprint
from .placer import anneal
from .raster import Grid

OWN = "copperio"
FILL = 0.5  # the share of a copper layer that tracks can fill before routing gets hard
TURN = {"bottom": 0, "right": 90, "top": 180, "left": 270}
SIDES = {"left": (-1, 0), "right": (1, 0), "top": (0, -1), "bottom": (0, 1)}


def project_file(home, widths):
    """Design rules from the chosen factory and a net class per track width."""
    fab = FABS[home.spec.get("fab", "jlcpcb")]
    data = home.settings()
    if not data:
        gap = max(0.15, fab["clearance"])
        data = {"meta": {"filename": home.pro.name, "version": 3}, "board": {"design_settings": {"rules": {
            "min_clearance": fab["clearance"], "min_track_width": fab["track"], "min_via_diameter": fab["via"],
            "min_through_hole_diameter": fab["limits"]["via_drill"], "min_via_annular_width": fab["annular"],
            "min_hole_to_hole": fab["hole_to_hole"], "min_copper_edge_clearance": fab["edge"],
            "min_hole_clearance": 0.2}}}, "net_settings": {"meta": {"version": 4}, "classes": [
                {"name": "Default", "clearance": gap, "track_width": max(0.2, fab["track"]), "priority": 2147483647,
                 "via_diameter": max(0.6, fab["via"]), "via_drill": fab["drill"]}], "netclass_patterns": []}}
    nets = data.setdefault("net_settings", {})
    classes, patterns = nets.setdefault("classes", []), nets.setdefault("netclass_patterns", [])
    for net, width in widths.items():
        name = f"{width}mm"
        if name not in {c["name"] for c in classes}:
            base = next((c for c in classes if c["name"] == "Default"), {})
            classes.append(copy.deepcopy(base) | {"name": name, "track_width": width, "priority": len(classes)})
        patterns[:] = [p for p in patterns if p["pattern"] != net] + [{"netclass": name, "pattern": net}]
    home.pro.write_text(json.dumps(data, indent=2), encoding="utf-8")


def draw_outline(board, spec):
    """Replace the outline, mounting holes and keep-outs; the top-left corner stays where it was."""
    edges = [d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    left, top = origin(board) if edges else (100 * MM, 100 * MM)
    at = lambda x, y: pcbnew.VECTOR2I(left + round(x * MM), top + round(y * MM))
    if "size" in spec or "points" in spec:
        for item in edges:
            board.Delete(item)
        line, arc = pcbnew.SHAPE_T_SEGMENT, pcbnew.SHAPE_T_ARC
        if "points" in spec:
            corners = [at(*p) for p in spec["points"]]
            for a, b in zip(corners, corners[1:] + corners[:1]):
                add_shape(board, line, pcbnew.Edge_Cuts, a, b)
        elif spec.get("round"):
            r = spec["size"][0] / 2
            add_shape(board, pcbnew.SHAPE_T_CIRCLE, pcbnew.Edge_Cuts, at(r, r), at(2 * r, r))
        else:
            (w, h), r = spec["size"], spec.get("corner", 0)
            c = r * (1 - math.sqrt(0.5))
            for a, b in (((r, 0), (w - r, 0)), ((w, r), (w, h - r)), ((w - r, h), (r, h)), ((0, h - r), (0, r))):
                add_shape(board, line, pcbnew.Edge_Cuts, at(*a), at(*b))
            for a, m, b in (((0, r), (c, c), (r, 0)), ((w - r, 0), (w - c, c), (w, r)),
                            ((w, h - r), (w - c, h - c), (w - r, h)), ((r, h), (c, h - c), (0, h - r))) if r else ():
                add_shape(board, arc, pcbnew.Edge_Cuts, at(*a), at(*m), at(*b))
    if "holes" in spec:
        for item in [f for f in board.GetFootprints() if f.GetFPID().GetLibItemName() == "MountingHole"]:
            board.Delete(item)
        for i, hole in enumerate(spec["holes"]):
            shape = pcbnew.FOOTPRINT(board)
            shape.SetFPID(pcbnew.LIB_ID("", "MountingHole"))
            shape.SetReference(f"H{i + 1}")
            shape.Reference().SetVisible(False)
            shape.SetAttributes(pcbnew.FP_BOARD_ONLY | pcbnew.FP_EXCLUDE_FROM_BOM | pcbnew.FP_EXCLUDE_FROM_POS_FILES)
            pad = pcbnew.PAD(shape)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.VECTOR2I_MM(hole["drill"], hole["drill"]))
            pad.SetDrillSize(pad.GetSize())
            pad.SetLayerSet(pcbnew.PAD.UnplatedHoleMask())
            shape.Add(pad)
            ring = pcbnew.PCB_SHAPE(shape, pcbnew.SHAPE_T_CIRCLE)
            ring.SetLayer(pcbnew.F_CrtYd)
            ring.SetWidth(int(0.05 * MM))
            ring.SetEnd(pcbnew.VECTOR2I_MM(hole.get("head", hole["drill"] * 2) / 2, 0))
            shape.Add(ring)
            shape.SetPosition(at(hole["x"], hole["y"]))
            shape.SetLocked(True)
            board.Add(shape)
    if "keepouts" in spec:
        for zone in [z for z in board.Zones() if z.GetIsRuleArea() and z.GetZoneName() == OWN]:
            board.Delete(zone)
        for x, y, w, h in spec["keepouts"]:
            zone = new_zone(board, [at(x, y), at(x + w, y), at(x + w, y + h), at(x, y + h)])
            zone.SetIsRuleArea(True)
            # KiCad 9 and ipc.py call it SetDoNotAllowCopperPour
            no_fill = getattr(zone, "SetDoNotAllowZoneFills", None) or zone.SetDoNotAllowCopperPour
            for forbid in (no_fill, zone.SetDoNotAllowTracks, zone.SetDoNotAllowVias, zone.SetDoNotAllowFootprints):
                forbid(True)
            zone.SetDoNotAllowPads(False)
            zone.SetLayerSet(pcbnew.LSET.AllCuMask(board.GetCopperLayerCount()))


def new_zone(board, corners):
    zone = pcbnew.ZONE(board)
    zone.SetZoneName(OWN)
    chain = pcbnew.SHAPE_LINE_CHAIN()
    for corner in corners:
        chain.Append(corner)
    chain.SetClosed(True)
    zone.Outline().AddOutline(chain)
    board.Add(zone)
    return zone


def draw_pours(board, pours):
    for zone in [z for z in board.Zones() if not z.GetIsRuleArea() and z.GetZoneName() == OWN]:
        board.Delete(zone)
    whole = [pcbnew.VECTOR2I(*p) for p in polygons(outline(board))[0]]
    for net, layers in pours.items():
        if net not in {str(n) for n in board.GetNetsByName()}:
            raise ValueError(f"No net {net} to pour")
        for name in layers:
            layer = board.GetLayerID(name)
            area = layers[name] if isinstance(layers, dict) else None
            zone = new_zone(board, [point(board, *p) for p in area] if area else whole)
            zone.SetAssignedPriority(1 if area else 0)
            zone.SetLayer(layer)
            zone.SetNet(board.FindNet(net))
            zone.SetLocalClearance(int(0.2 * MM))
            zone.SetMinThickness(int(0.2 * MM))
            zone.SetThermalReliefGap(int(0.2 * MM))
            zone.SetThermalReliefSpokeWidth(int(0.25 * MM))
            zone.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
            if layer not in (pcbnew.F_Cu, pcbnew.B_Cu):
                board.SetLayerType(layer, pcbnew.LT_POWER)


def default_pours(board, parts):
    nets = sorted(nets_of(parts).items(), key=lambda item: -len(item[1]))
    ground = next((n for n, _ in nets if is_ground(n)), None)
    if not ground:
        return {}
    layers = board.GetCopperLayerCount()
    pours = {ground: ["F.Cu", "B.Cu"] + (["In1.Cu"] if layers > 2 else []) + (
        [f"In{layers - 2}.Cu"] if layers > 4 else [])}
    power = next((n for n, pads in nets if n != ground and any(
        parts[r]["pins"][p]["type"].startswith("power") for r, p in pads)), None)
    return pours | ({power: ["In2.Cu"]} if layers == 4 and power else {})


def sync(home, board):
    """Bring the board's parts and nets in line with the schematic. Returns the netlist, references added, and those
    with a pad on a new net."""
    parts = home.netlist()
    present = {f.GetReference(): f for f in board.GetFootprints()}
    for ref, shape in present.items():
        if ref not in parts and not shape.GetAttributes() & pcbnew.FP_BOARD_ONLY:
            board.Delete(shape)
    names = nets_of(parts)
    known = {str(n) for n in board.GetNetsByName()}
    for name in names:
        if name not in known:
            board.Add(pcbnew.NETINFO_ITEM(board, name))
    added, rewired = [], set()
    for ref, part in parts.items():
        if not part["footprint"]:
            raise ValueError(f"{ref} has no footprint")
        shape, old = present.get(ref), None
        if shape and shape.GetFPIDAsString() != part["footprint"]:
            shape, old = None, shape
        if not shape:
            shape = footprint(part["footprint"], str(home.dir))
            shape.SetReference(ref)
            board.Add(shape)
            if old:
                shape.SetPosition(old.GetPosition())
                shape.SetOrientation(old.GetOrientation())
                if old.IsFlipped():
                    shape.Flip(shape.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
                board.Delete(old)
            else:
                added.append(ref)
        shape.SetValue(part["value"])
        shape.SetPath(pcbnew.KIID_PATH(part["path"]))
        shape.SetDNP(part["dnp"])
        for key, text in part["fields"].items():
            if key not in ("Footprint", "Reference", "Value"):
                shape.SetField(key, text)
                next(f for f in shape.GetFields() if f.GetName() == key).SetVisible(False)
        for pad in shape.Pads():
            pin = part["pins"].get(pad.GetNumber())
            if pin:
                if pad.GetNetname() != pin["net"]:
                    rewired.add(ref)
                pad.SetNet(board.FindNet(pin["net"]))
                pad.SetPinFunction(pin["name"])
                pad.SetPinType(pin["type"])
    library_table(home, "footprints", {p["footprint"] for p in parts.values()})
    return parts, added, rewired


def set_side(shape, back):
    if shape.IsFlipped() != back:
        shape.Flip(shape.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)


def courtyard(shape):
    layer = pcbnew.B_CrtYd if shape.IsFlipped() else pcbnew.F_CrtYd
    poly = shape.GetCourtyard(layer)
    return poly.BBox() if poly.OutlineCount() else shape.GetBoundingBox(False)


def arrange(board, parts, freedom, spacing, effort, leash=math.inf, seeds=range(4)):
    """Anneal the parts in `freedom` ({ref: 1 slides in x, 2 in y, 3 free}); all others stay put. leash is the farthest
    any may go, in mm."""
    grid = Grid(board, 0.25, margin=0)
    outside = np.ones((grid.height, grid.width), bool)
    rows, columns, mask = grid.window(outline(board))
    outside[rows, columns] &= ~mask
    for zone in board.Zones():
        if zone.GetIsRuleArea() and zone.GetDoNotAllowFootprints():
            rows, columns, mask = grid.window(zone.Outline())
            outside[rows, columns] |= mask
    table = np.zeros((grid.height + 1, grid.width + 1))
    table[1:, 1:] = outside.cumsum(0).cumsum(1)
    left, top = origin(board)
    shapes = sorted(board.GetFootprints(), key=lambda f: f.GetReference())
    index = {s.GetReference(): i for i, s in enumerate(shapes)}
    pos = np.array([[(s.GetPosition().x - left) / MM, (s.GetPosition().y - top) / MM] for s in shapes])
    rects, pads, nets, sides = np.zeros((len(shapes), 4, 4)), [], [], []
    names = {}
    for i, shape in enumerate(shapes):
        box, home = courtyard(shape), shape.GetPosition()
        corners = [((x - home.x) / MM, (y - home.y) / MM) for x in (box.GetLeft(), box.GetRight())
                   for y in (box.GetTop(), box.GetBottom())]
        turns = lambda x, y: [(x, y), (y, -x), (-x, -y), (-y, x)]
        for r in range(4):
            spots = np.array([turns(*c)[r] for c in corners])
            rects[i, r] = [*(spots.min(0) - spacing / 2), *(spots.max(0) + spacing / 2)]
        through = any(p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH for p in shape.Pads())
        sides.append(3 if through else 2 if shape.IsFlipped() else 1)
        for pad in shape.Pads():
            x, y = (pad.GetPosition().x - home.x) / MM, (pad.GetPosition().y - home.y) / MM
            pads.append([(i, 0), *turns(x, y)])
            net = pad.GetNetname()
            nets.append(-1 if not net or net.startswith("unconnected-") else names.setdefault(net, len(names)))
    if not pads:
        return
    pads, nets = np.array(pads, float), np.array(nets)
    by_part, by_net = np.lexsort((nets, pads[:, 0, 0])), np.argsort(nets, kind="stable")
    part_starts = np.searchsorted(pads[by_part, 0, 0], np.arange(len(shapes) + 1))
    net_starts = np.searchsorted(nets[by_net], np.arange(len(names) + 1))
    counts = np.diff(net_starts)
    paired = lambda name: board.DpCoupledNet(board.FindNet(name)) is not None
    weights = np.array([0 if is_ground(n) else 3 if paired(n) else 1 if counts[k] < 7 else 0.3
                        for n, k in names.items()] or [0.0], float)
    near = []
    for ref, part in parts.items():
        target, _, pin = part["fields"].get("Near", "").partition(".")
        if target not in index or target not in parts:  # improve leaves out parts that are not fitted
            continue
        numbers = pins_named(parts[target]["pins"], pin) or [""]
        there = [k for k in np.flatnonzero(pads[:, 0, 0] == index[target])]
        pad_numbers = [p.GetNumber() for p in shapes[index[target]].Pads()]
        goal = there[pad_numbers.index(numbers[0])] if numbers[0] in pad_numbers else there[0]
        mine = np.flatnonzero(pads[:, 0, 0] == index[ref])
        near.append((next((k for k in mine if nets[k] == nets[goal]), mine[0]), goal))
    near = np.array(near, np.int64).reshape(-1, 2)
    free = np.array([freedom.get(s.GetReference(), 0) for s in shapes])
    poured = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea()}
    rules = {n: board.GetDesignSettings().m_NetSettings.GetEffectiveNetClass(n) for n in names}
    wire = np.array([0 if n in poured or is_ground(n) else (r.GetTrackWidth() + r.GetClearance()) / MM
                     for n, r in rules.items()] or [0.0], float)
    layers = sum(board.GetLayerType(l) != pcbnew.LT_POWER for l in board.GetEnabledLayers().CuStack())
    solid = np.array([sum((p.GetBoundingBox().GetWidth() / MM + 0.2) * (p.GetBoundingBox().GetHeight() / MM + 0.2)
                          * (layers if p.HasHole() else 1) for p in s.Pads()) for s in shapes])
    side = max(2.0, max(outside.shape) * grid.pitch / 40)
    edges = lambda count: np.minimum((np.arange(int(count * grid.pitch / side) + 2) * side / grid.pitch).astype(int), count)
    down, across = edges(grid.height), edges(grid.width)
    room = np.diff(np.diff(table[np.ix_(down, across)], axis=0), axis=1)
    room = FILL * layers * grid.pitch ** 2 * (np.outer(np.diff(down), np.diff(across)) - room)
    best = None
    for seed in seeds:
        trial, turn = pos.copy(), np.zeros(len(shapes), np.int64)
        crowd = np.zeros(room.shape), room, side, wire, solid
        cost = anneal(trial, turn, free, np.array(sides), rects, pads, by_part, part_starts, nets, by_net, net_starts,
                      weights, near, table, grid.pitch, crowd, float(leash), int(effort * 15000 * max(1, (free > 0).sum())), seed)
        if best is None or cost < best[0]:
            best = cost, trial, turn
    for i, shape in enumerate(shapes):
        if free[i]:
            shape.SetPosition(point(board, *best[1][i]))
            shape.SetOrientationDegrees(shape.GetOrientationDegrees() + 90 * int(best[2][i]))


def edge_line(shape):
    """Where a footprint's own drawing puts the board edge: the line labelled so, which some draw on Fab."""
    items = list(shape.GraphicalItems())
    marks = [i.GetPosition() for i in items if isinstance(i, pcbnew.PCB_TEXT)
             and re.search("(pcb|board) ?edge", i.GetText(), re.I)]
    lines = [i for i in items if isinstance(i, pcbnew.PCB_SHAPE) and i.GetShape() == pcbnew.SHAPE_T_SEGMENT]
    drawn = [i for i in lines if i.GetLayer() in (pcbnew.Dwgs_User, pcbnew.Cmts_User)] or [
        i for i in lines if i.GetLayer() in (pcbnew.F_Fab, pcbnew.B_Fab) and any(i.HitTest(m, MM // 10) for m in marks)]
    return max(drawn, key=lambda i: i.GetLength(), default=None) if marks else None


def body(shape):
    """The box of a part's body as drawn on Fab; None when that layer holds only marks, away from the pads' middle."""
    boxes = [i.GetBoundingBox() for i in shape.GraphicalItems()
             if isinstance(i, pcbnew.PCB_SHAPE) and i.GetLayer() in (pcbnew.F_Fab, pcbnew.B_Fab)]
    for box in boxes[1:]:
        boxes[0].Merge(box)
    x, y = zip(*((p.GetPosition().x, p.GetPosition().y) for p in shape.Pads()))
    middle = pcbnew.VECTOR2I((min(x) + max(x)) // 2, (min(y) + max(y)) // 2)
    return boxes[0] if boxes and boxes[0].Contains(middle) else None


def corners(shape, side):
    """Both ends of one side of a part."""
    box, (x, y) = body(shape) or shape.GetBoundingBox(False), SIDES[side]
    ends = [(box.GetRight() if x > 0 else box.GetLeft(), v) for v in (box.GetTop(), box.GetBottom())] if x else [
        (v, box.GetBottom() if y > 0 else box.GetTop()) for v in (box.GetLeft(), box.GetRight())]
    return [pcbnew.VECTOR2I(*end) for end in ends]


def between(a, z):
    return pcbnew.VECTOR2I((a.x + z.x) // 2, (a.y + z.y) // 2)


def edge_spot(shape, side, stated):
    """A point where the board should end on this side of a connector, from the spec's `edges` or the footprint's
    drawing; None when neither says."""
    if stated:
        x, y = SIDES[side]
        pads = [p.GetPosition() for p in shape.Pads() if p.GetNumber() == stated["pad"]]
        if not pads:
            raise ValueError(f"edges: {shape.GetReference()} has no pad '{stated['pad']}'")
        reach = max(p.x * x + p.y * y for p in pads) + round(stated["mm"] * MM)
        spot = between(*corners(shape, side))
        return pcbnew.VECTOR2I(x * reach if x else spot.x, y * reach if y else spot.y)
    line = edge_line(shape)
    return line and between(line.GetStart(), line.GetEnd())


def seat(board, shape, edge, rotation, stated):
    """Put a connector where its drawing wants the board edge, or else its body flush with it, and a vertical one's
    whole outline inside. It can then slide along that edge."""
    shape.SetOrientationDegrees(TURN[edge] if rotation is None else rotation)
    box, vertical = courtyard(shape), "Vertical" in shape.GetFPIDAsString()
    if rotation is None and vertical and (box.GetWidth() < box.GetHeight()) == (edge in ("top", "bottom")):
        shape.SetOrientationDegrees(TURN[edge] + 90)
    limits, home = frame(board), shape.GetPosition()
    pads = [p.GetBoundingBox() for p in shape.Pads()]
    side = getattr(pcbnew.BOX2I, f"Get{edge.capitalize()}")
    outer, way = (min, -1) if edge in ("left", "top") else (max, 1)
    axis = edge in ("top", "bottom")
    wanted = edge_spot(shape, edge, stated)
    end = side(shape.GetBoundingBox(False)) if vertical and not wanted else (wanted or corners(shape, edge)[0])[axis]
    spot = [home.x, home.y]
    spot[axis] += side(limits) - outer(end, outer(map(side, pads)) + way * int(0.3 * MM))
    return pcbnew.VECTOR2I(*spot), 1 if axis else 2


def overlaps(board):
    shapes = [(f.GetReference(), f.GetCourtyard(s), s) for f in board.GetFootprints()
              for s in (pcbnew.F_CrtYd, pcbnew.B_CrtYd)]
    return [f"{a} and {b}" for i, (a, p, s) in enumerate(shapes) for b, q, t in shapes[i + 1:]
            if s == t and p.OutlineCount() and q.OutlineCount() and p.BBox().Intersects(q.BBox()) and p.Collide(q, 0)]


def place(project: str, board: dict | None = None, parts: dict | None = None, widths: dict | None = None,
          pours: dict | None = None, rearrange: bool = False, spacing: float = 0.3, effort: float = 1.0) -> dict:
    """Make or change the board from the schematic. Millimetres from the outline's top-left corner, y down.
    board: {"size": [w, h], "corner": radius} or {"size": [d, d], "round": true} or {"points": [[x, y], ...]}, with
    "layers": 2 to 12, "thickness", "holes": [{"x", "y", "drill", "head"}], "keepouts": [[x, y, w, h], ...].
    parts: {"J1": {"edge": "left", "rotation"?}, "U1": {"at": [x, y], "rotation", "side": "back", "lock": true}}.
    An edge part slides along its edge with its opening outwards; edge_unknown lists those whose distance from the
    edge neither the footprint nor the spec's edges states, so it is a guess. New parts are placed by themselves and
    parts already there stay, unless rearrange is true, which moves every unlocked part. widths: {"VBUS": 0.5} sets
    required track widths. pours: {"GND": ["F.Cu", "B.Cu"], "+5V": {"In2.Cu": [[x, y], ...]}} fills whole layers or
    areas, which win where they meet; ground is poured by default. Copper reaching a moved part is taken up, so route
    again afterwards."""
    home, parts = Project(project), parts or {}
    stated = home.spec.get("edges", {})
    project_file(home, widths or {})
    new = not home.pcb.exists()
    pcb = pcbnew.NewBoard(str(home.pcb)) if new else home.load()
    spec = board or {}
    if new and not {"size", "points"} & spec.keys():
        raise ValueError("A new board needs a size or points")
    if "layers" in spec:
        pcb.SetCopperLayerCount(spec["layers"])
    if "thickness" in spec:
        pcb.GetDesignSettings().SetBoardThickness(int(spec["thickness"] * MM))
    draw_outline(pcb, spec)
    netlist, added, rewired = sync(home, pcb)
    unknown = parts.keys() - netlist.keys()
    if unknown:
        raise ValueError(f"No such parts: {', '.join(sorted(unknown))}")
    if added:
        home.save(pcb)
        pcb = home.load()  # KiCad 11 tells the track widths of saved nets only
    shapes = {f.GetReference(): f for f in pcb.GetFootprints()}
    state = lambda f: (f.GetPosition().x, f.GetPosition().y, f.GetOrientationDegrees(), f.IsFlipped())
    before = {r: state(f) for r, f in shapes.items() if r not in added}
    limits = frame(pcb)
    freedom = {}
    for ref, shape in shapes.items():
        wish = parts.get(ref, {})
        if "side" in wish:
            set_side(shape, wish["side"] == "back")
        if ref in added:
            shape.SetPosition(limits.Centre())
        if "edge" in wish:
            spot, freedom[ref] = seat(pcb, shape, wish["edge"], wish.get("rotation"), stated.get(ref))
            shape.SetPosition(spot)
        elif "rotation" in wish:
            shape.SetOrientationDegrees(wish["rotation"])
        if "at" in wish:
            shape.SetPosition(point(pcb, *wish["at"]))
            freedom.pop(ref, None)
        elif "edge" not in wish and (ref in added or rearrange and not shape.IsLocked()):
            freedom[ref] = 3
        if "lock" in wish:
            shape.SetLocked(wish["lock"])
    if freedom:
        arrange(pcb, netlist, freedom, spacing, effort)
    moved = {r for r, was in before.items() if r in shapes and state(shapes[r]) != was}
    lift_copper(pcb, moved, rewired)
    if pours is not None or new:
        draw_pours(pcb, default_pours(pcb, netlist) if pours is None else pours)
    pcb.BuildConnectivity()
    fill_zones(pcb)
    tidy_labels(pcb, [r for r in shapes if r in added or r in moved])
    home.save(pcb)
    left, top = origin(pcb)
    near = {}
    for ref, part in netlist.items():
        target, _, pin = part["fields"].get("Near", "").partition(".")
        if target in shapes:
            goals = [p for p in shapes[target].Pads() if p.GetNumber() in pins_named(netlist[target]["pins"], pin)]
            gaps = [distance(p.GetPosition(), g.GetPosition()) for p in shapes[ref].Pads() for g in goals]
            near[ref] = f"{min(gaps):.1f} mm from {target}.{pin}" if gaps else f"{target} has no pad {pin}"
    return {"file": str(home.pcb), "size": size_mm(limits),
            "layers": pcb.GetCopperLayerCount(),
            "parts": {r: [round((f.GetPosition().x - left) / MM, 2), round((f.GetPosition().y - top) / MM, 2),
                          round(f.GetOrientationDegrees()) % 360, "back" if f.IsFlipped() else "front"]
                      for r, f in sorted(shapes.items())},
            "edge_unknown": [r for r, wish in parts.items()
                             if "edge" in wish and r not in stated and not edge_line(shapes[r])],
            "overlaps": overlaps(pcb), "near": near, "open_connections": pcb.GetConnectivity().GetUnconnectedCount(False)}


def lift_copper(board, moved, rewired):
    """Take up unlocked copper of nets on moved parts, any other copper their pads touch, and other nets' copper on the
    pads of new or rewired parts."""
    shapes = {f.GetReference(): f for f in board.GetFootprints()}
    pads = [(p, ref in moved) for ref in {*moved, *rewired} for p in shapes[ref].Pads()]
    nets = {p.GetNetname() for ref in moved for p in shapes[ref].Pads() if not is_ground(p.GetNetname())}
    for track in list(board.GetTracks()):
        layers = [pcbnew.F_Cu, pcbnew.B_Cu] if track.Type() == pcbnew.PCB_VIA_T else [track.GetLayer()]
        hit = any((whole or p.GetNetCode() != track.GetNetCode()) and p.IsOnLayer(layer)
                  and p.GetEffectiveShape(layer).Collide(track.GetEffectiveShape(layer), 200000)
                  for p, whole in pads for layer in layers)
        if not track.IsLocked() and (hit or track.GetNetname() in nets):
            board.Delete(track)


def tidy_labels(board, refs):
    """Put each reference beside its part, clear of pads, holes, the edge and other labels, or hide it."""
    limits = frame(board)
    limits.Inflate(-int(0.3 * MM))
    shapes = list(board.GetFootprints())
    blocked = {side: [p.GetBoundingBox() for f in shapes for p in f.Pads()
                      if p.IsOnLayer(pcbnew.B_Mask if side else pcbnew.F_Mask)] for side in (False, True)}
    for item in board.GetDrawings():
        if item.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS):
            blocked[item.GetLayer() == pcbnew.B_SilkS].append(item.GetBoundingBox())
    for shape in shapes:
        blocked[shape.IsFlipped()] += [g.GetBoundingBox() for g in shape.GraphicalItems()
                                       if g.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS)]
        if shape.GetReference() not in refs and shape.Reference().IsVisible():
            blocked[shape.IsFlipped()].append(shape.Reference().GetBoundingBox())
    for shape in sorted(shapes, key=lambda f: -f.GetArea()):
        if shape.GetReference() not in refs or shape.GetAttributes() & pcbnew.FP_BOARD_ONLY:
            continue
        text, box, taken = shape.Reference(), courtyard(shape), blocked[shape.IsFlipped()]
        text.SetVisible(True)
        text.SetLayer(pcbnew.B_SilkS if shape.IsFlipped() else pcbnew.F_SilkS)
        text.SetKeepUpright(True)
        if not settle(text, box, limits, taken):
            text.SetVisible(False)


def settle(text, box, limits, taken):
    """Put a label beside or on its part at the 1 mm height factories print; False when nothing is free."""
    centre = box.Centre()
    text.SetTextSize(pcbnew.VECTOR2I_MM(1, 1))
    text.SetTextThickness(int(0.15 * MM))
    for angle in (0, 90):
        text.SetTextAngleDegrees(angle)
        text.SetPosition(centre)
        own = text.GetBoundingBox()
        dx, dy = (box.GetWidth() + own.GetWidth()) // 2, (box.GetHeight() + own.GetHeight()) // 2
        for x, y in ((0, -dy), (0, dy), (dx, 0), (-dx, 0), (dx, -dy), (-dx, -dy), (dx, dy), (-dx, dy), (0, 0)):
            text.SetPosition(pcbnew.VECTOR2I(centre.x + x, centre.y + y))
            own = text.GetBoundingBox()
            if limits.Contains(own) and not any(own.Intersects(t) for t in taken):
                taken.append(own)
                return True
    return False


TOOLS = [place]
