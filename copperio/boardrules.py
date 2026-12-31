"""Layout mistakes that DRC cannot see, found on the placed and routed board."""
import math
import re

from .kicad import MM, distance, fill_zones, finding, is_ground, origin, outline, pcbnew
from .layout import SIDES, between, body, corners, edge_spot

PAIR = re.compile(r"(.*?(?:D|DP|DM|TX|RX|CLK|LVDS|DATA|DA|CK|USB)\w*?)(\+|-|_?P|_?N|_?M)$", re.I)
FAST = re.compile(r"USB|D[+-]$|D[PM]$|D_[PN]$|HDMI|TMDS|PCIE|ETH|LVDS|MIPI|[DC]SI|SGMII", re.I)
SKEW = 1.27  # 50 mil within a USB 2.0 pair, TI SPRAAR7J
STIFF = re.compile("USB|HDMI", re.I)  # a board edge in front of these sockets stops the plug
UPRIGHT = re.compile("Vertical|PinHeader|PinSocket", re.I)


class Layout:
    def __init__(self, design, board):
        self.design, self.board = design, board
        self.left, self.top = origin(board)
        self.footprints = {f.GetReference(): f for f in board.GetFootprints() if not f.IsDNP()}
        self.tracks = {}
        for track in board.GetTracks():
            self.tracks.setdefault(track.GetNetname(), []).append(track)

    def pads(self, ref, net):
        return [p for p in self.footprints[ref].Pads() if p.GetNetname() == net] if ref in self.footprints else []

    def at(self, spot):
        return (spot.x - self.left) / MM, (spot.y - self.top) / MM

    def gap(self, ref, net, others, kind=""):
        """Farthest pad of ref on a net, of one kind of pin when given, from its nearest partner: (mm, pad)."""
        ends = [p.GetPosition() for other in others for p in self.pads(other, net)]
        gaps = [(min(distance(p.GetPosition(), end) for end in ends), p) for p in self.pads(ref, net)
                if ends and p.GetPinType().startswith(kind)]
        return max(gaps, key=lambda g: g[0], default=(0, None))


def far_parts(b):
    c = b.design
    for ref in c.of("U"):
        for net in {p["net"] for p in c.parts[ref]["pins"].values() if p["type"] == "power_in"}:
            mm, pad = b.gap(ref, net, c.capacitors(net), "power_in") if not is_ground(net) else (0, None)
            if mm > 5:
                yield finding("warning", "decoupling_far", f"{ref} pin {pad.GetNumber()} is {mm:.1f} mm from the "
                              f"nearest capacitor on {net}", [ref], [net], b.at(pad.GetPosition()),
                              fix="Place one within 2 to 3 mm of the pin")
    for ref, ends in c.crystals().items():
        for net in ends:
            mm, pad = b.gap(ref, net, c.on(net, "U"))
            if mm > 12:
                yield finding("warning", "crystal_far", f"Crystal {ref} is {mm:.1f} mm from its chip", [ref], [net],
                              b.at(pad.GetPosition()))


def thermal_vias(b):
    for ref, footprint in b.footprints.items():
        if b.design.kind(ref) != "U":
            continue
        pads = [p for p in footprint.Pads() if is_ground(p.GetNetname()) and p.IsOnCopperLayer()]
        big = max(pads, key=lambda p: p.GetSizeX() * p.GetSizeY(), default=None)
        if not big or big.GetAttribute() == pcbnew.PAD_ATTRIB_PTH or min(big.GetSizeX(), big.GetSizeY()) < 2 * MM:
            continue
        holes = [t.GetPosition() for t in b.tracks.get(big.GetNetname(), ()) if isinstance(t, pcbnew.PCB_VIA)]
        holes += [p.GetPosition() for p in pads if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]
        if not any(big.HitTest(hole) for hole in holes):
            yield finding("warning", "thermal_pad_without_vias", f"The {big.GetSizeX() / MM:.1f} x "
                          f"{big.GetSizeY() / MM:.1f} mm ground pad of {ref} has no vias", [ref], [big.GetNetname()],
                          b.at(big.GetPosition()), fix="Add vias in the pad to carry heat and ground")


def pairs(b):
    found = {}
    for net in b.tracks:
        match = PAIR.match(net) if FAST.search(net) else None
        if match:
            found.setdefault(match[1], []).append(net)
    return [sorted(nets) for nets in found.values() if len(nets) == 2]


def pair_skew(b):
    for nets in pairs(b):
        long, short = sorted((sum(t.GetLength() for t in b.tracks[n]) / MM for n in nets), reverse=True)
        if long - short > SKEW:
            yield finding("warning", "pair_skew", f"The lengths of {nets[0]} and {nets[1]} differ by "
                          f"{long - short:.2f} mm; USB 2.0 allows {SKEW} mm", nets=nets)


def pair_reference(b):
    """High-speed pairs need unbroken ground on the neighbouring copper layer."""
    stack = list(b.board.GetEnabledLayers().CuStack())
    zones = [z for z in b.board.Zones() if is_ground(z.GetNetname()) and not z.GetIsRuleArea()]
    for nets in pairs(b):
        bare, total, worst = 0, 0, None
        for track in (t for n in nets for t in b.tracks[n] if not isinstance(t, pcbnew.PCB_VIA)):
            place = stack.index(track.GetLayer())
            beside = [stack[i] for i in (place - 1, place + 1) if 0 <= i < len(stack)]
            steps = max(1, round(track.GetLength() / MM / 0.5))
            start, end = track.GetStart(), track.GetEnd()
            for i in range(steps):
                part = (i + 0.5) / steps
                spot = pcbnew.VECTOR2I(*(int(a + (z - a) * part) for a, z in ((start.x, end.x), (start.y, end.y))))
                total += track.GetLength() / steps / MM
                if not any(z.IsOnLayer(layer) and z.HitTestFilledArea(layer, spot) for z in zones for layer in beside):
                    bare += track.GetLength() / steps / MM
                    worst = worst or spot
        if bare > 3 and bare > 0.1 * total:
            yield finding("warning", "pair_without_ground", f"{bare:.1f} of {total:.1f} mm of {nets[0]} and {nets[1]} "
                          "runs without ground on the next layer", nets=nets, at=b.at(worst),
                          fix="Keep a solid ground pour under the whole pair")


def detours(b):
    """Signals of a few pads whose tracks run far longer than the shortest tree between the pads."""
    poured = {z.GetNetname() for z in b.board.Zones()}
    spots = {}
    for pad in b.board.GetPads():
        spots.setdefault(pad.GetNetname(), []).append(pad.GetPosition())
    for net in b.tracks.keys() - poured - {""}:
        joined, waiting, least = spots.get(net, [])[:1], spots.get(net, [])[1:7], 0
        while waiting:
            gap, nearest = min(((distance(a, z), z) for a in joined for z in waiting), key=lambda pair: pair[0])
            least += gap
            joined.append(nearest)
            waiting.remove(nearest)
        length = sum(t.GetLength() for t in b.tracks[net]) / MM
        if 2 <= len(spots.get(net, ())) <= 7 and length > 3 * least and length - least > 20:
            yield finding("warning", "track_detour", f"{net} has {length:.0f} mm of track between pads {least:.0f} mm "
                          "apart", nets=[net], fix="Route it again, more directly")


def edge_connectors(b, stated):
    """(ref, footprint, how far its body and the edge its drawing wants lie inside the board in mm) of each connector
    within 5 mm of the edge, and of every USB or HDMI socket. The wanted edge is None when no drawing states it."""
    board = outline(b.board)
    deep = lambda spot: board.Outline(0).Distance(spot, True) / MM * (1 if board.Contains(spot) else -1)

    def reach(footprint, side):
        """The middle one of three points, as a socket may sit in a notch or beside a corner."""
        ends = corners(footprint, side)
        return sorted(map(deep, (*ends, between(*ends))), key=abs)[1]

    for ref, footprint in b.footprints.items():
        name = footprint.GetFPIDAsString()
        if b.design.kind(ref) != "J" or UPRIGHT.search(name) or len({p.GetNumber() for p in footprint.Pads()}) < 2:
            continue
        side = min(SIDES, key=lambda s: abs(reach(footprint, s)))
        inside, spot = reach(footprint, side), edge_spot(footprint, side, stated.get(ref))
        if abs(inside) < 5 or STIFF.search(name):
            yield ref, footprint, inside, spot and deep(spot)


def at_edge(b, stated):
    for ref, footprint, inside, wanted in edge_connectors(b, stated):
        stiff, at = STIFF.search(footprint.GetFPIDAsString()), b.at(footprint.GetPosition())
        if wanted is None and stiff and body(footprint) and inside > 0.3:
            yield finding("error", "connector_inside", f"The body of {ref} ends {inside:.2f} mm inside the board edge, "
                          "so a plug may not go in all the way", [ref], at=at,
                          fix="Move it out to the edge in its maker's drawing, and put that in the spec's edges")
        elif wanted is not None and abs(wanted) > 0.3:
            yield finding("error" if stiff and wanted > 0 else "warning",
                          "connector_inside" if wanted > 0 else "connector_outside",
                          f"{ref} sits {abs(wanted):.2f} mm too far {'in' if wanted > 0 else 'out'}: its drawing puts "
                          "the board edge elsewhere", [ref], at=at)


def unplaced(b, stated):
    """Edge connectors whose place nothing confirms, with what to compare with the maker's drawing."""
    board = outline(b.board)
    gap = lambda pad: board.Outline(0).Distance(pad.GetPosition(), True) / MM
    for ref, footprint, _, wanted in edge_connectors(b, stated):
        if wanted is None:
            pads = [p for p in footprint.Pads() if not p.GetNumber()] or list(footprint.Pads())
            pad = min(pads, key=gap)
            yield (f"{ref} ({f'pad {pad.GetNumber()}' if pad.GetNumber() else 'locating holes'} "
                   f"{gap(pad):.2f} mm from the edge)")


def facing_inwards(b):
    """Side-entry connectors whose opening, at the bottom of KiCad's own drawings, looks across the board."""
    board = b.board.GetBoardEdgesBoundingBox()
    for ref, footprint in b.footprints.items():
        if not re.search("(JST|USB).*Horizontal", footprint.GetFPIDAsString()) or footprint.IsFlipped():
            continue
        turn, box = footprint.GetOrientation().AsRadians(), footprint.GetBoundingBox(False)
        x, y = round(math.sin(turn)), round(math.cos(turn))
        sides = {(-1, 0): box.GetLeft() - board.GetLeft(), (1, 0): board.GetRight() - box.GetRight(),
                 (0, -1): box.GetTop() - board.GetTop(), (0, 1): board.GetBottom() - box.GetBottom()}
        if (x, y) in sides and sides[x, y] - sides[-x, -y] > 5 * MM:
            yield finding("warning", "connector_inside", f"Connector {ref} opens towards the middle of the board",
                          [ref], at=b.at(footprint.GetPosition()), fix="Turn it round")


def under_crystals(b):
    """Tracks of other nets below a crystal, on its own layer or the next one."""
    stack = list(b.board.GetEnabledLayers().CuStack())
    for ref, ends in b.design.crystals().items():
        if ref not in b.footprints:
            continue
        near = stack[-2:] if b.footprints[ref].IsFlipped() else stack[:2]
        box = b.footprints[ref].GetBoundingBox(False)
        for net in b.tracks.keys() - {*ends}:
            if not is_ground(net) and any(t.GetLayer() in near and t.Type() != pcbnew.PCB_VIA_T and box.Contains(
                    t.GetStart() + (t.GetEnd() - t.GetStart()) / 2) for t in b.tracks[net]):
                yield finding("warning", "track_under_crystal", f"{net} runs under crystal {ref}", [ref], [net],
                              b.at(b.footprints[ref].GetPosition()), fix="Keep other signals away from the crystal")


def fiducials(b):
    fine = []
    for ref, footprint in b.footprints.items():
        spots = [p.GetPosition() for p in footprint.Pads()
                 if p.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and p.GetNumber()]
        if len(spots) > 8 and min(d for i, a in enumerate(spots) for z in spots[:i] if (d := distance(a, z))) <= 0.5:
            fine.append(ref)
    if fine and not any("fiducial" in f.GetFPIDAsString().lower() for f in b.footprints.values()):
        yield finding("info", "no_fiducials", f"{', '.join(fine)} have a pitch of 0.5 mm or less and the board has no "
                      "fiducials", fine, fix="Add three 1 mm fiducials for machine assembly")


def stale_pours(board, fresh):
    fill_zones(fresh)
    after = {z.m_Uuid.AsString(): z for z in fresh.Zones()}
    for zone in board.Zones():
        if zone.GetIsRuleArea():
            continue
        old, new = zone.CalculateFilledArea() / MM**2, after[zone.m_Uuid.AsString()].CalculateFilledArea() / MM**2
        if abs(old - new) > max(2, 0.01 * max(old, new)) or new and not old:
            yield finding("warning" if old else "error", "stale_pour", f"The {zone.GetNetname()} pour covers "
                          f"{old:.0f} mm2 in the file and {new:.0f} mm2 when filled again", nets=[zone.GetNetname()],
                          layer=board.GetLayerName(zone.GetFirstLayer()), fix="Fill all zones and check again")


RULES = [far_parts, thermal_vias, pair_skew, pair_reference, detours, facing_inwards,
         under_crystals, fiducials]


def inspect(design, board, fresh, stated, unsure):
    layout = Layout(design, board)
    if loose := list(unplaced(layout, stated)):
        unsure.append("No drawing says where the board edge belongs at these connectors; compare with the maker's and "
                      f"add it to the spec's edges: {', '.join(loose)}")
    return [f for rule in RULES for f in rule(layout)] + [*at_edge(layout, stated), *stale_pours(board, fresh)]
