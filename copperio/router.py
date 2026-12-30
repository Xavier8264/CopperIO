"""Negotiated-congestion router: nets may cross at first, then pay ever more until every conflict is gone."""
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from .kicad import FABS, MM, Project, distance, fill_zones, frame, outline, pcbnew, run
from .pairs import lay_pairs, pair_report
from .raster import Grid
from .search import search, stamp

VIA_COST = 1.5


def is_pad(item):
    return not isinstance(item, tuple) and item.Type() == pcbnew.PCB_PAD_T


def is_via(item):
    return not isinstance(item, tuple) and item.Type() == pcbnew.PCB_VIA_T


@dataclass
class Net:
    code: int
    name: str
    width: float
    neck: float
    clearance: float
    via: float
    drill: float
    poured: set
    era: int = 0
    terminals: list = field(default_factory=list)
    paths: list = field(default_factory=list)


class Router:
    def __init__(self, board, fab, pitch, tips=None):
        self.board, self.fab, self.tips = board, fab, tips or {}
        self.grid = grid = Grid(board, pitch)
        self.cu = list(board.GetEnabledLayers().CuStack())
        self.shape = (len(self.cu), grid.height, grid.width)
        self.sag = pitch ** 2 / 4
        self.usable = np.array([l in (pcbnew.F_Cu, pcbnew.B_Cu) or board.GetLayerType(l) != pcbnew.LT_POWER for l in self.cu])
        self.detour = np.array([1.0 if l == pcbnew.F_Cu else 1.15 for l in self.cu])
        settings = board.GetDesignSettings()
        self.settings = settings.m_NetSettings
        thinnest = max(fab["track"], settings.m_TrackMinWidth / MM, 0.15)
        self.drill_gap = settings.m_HoleToHoleMin / MM
        self.edge = max(settings.m_CopperEdgeClearance / MM, fab["edge"])
        self.nets, self.owners, self.used = {}, {}, {}
        self.history = np.zeros(self.shape, np.float32)
        self.g = np.full(np.prod(self.shape), np.inf)
        self.came = np.full(np.prod(self.shape), -1, np.int64)
        self.touched = np.empty(np.prod(self.shape), np.int64)
        poured = {}
        for zone in board.Zones():
            if not zone.GetIsRuleArea():
                poured.setdefault(zone.GetNetCode(), set()).update(zone.GetLayerSet().CuStack())
        for code in range(1, board.GetNetCount()):
            info = board.FindNet(code)
            rule = self.settings.GetEffectiveNetClass(info.GetNetname())
            width = max(rule.GetTrackWidth(), settings.m_TrackMinWidth) / MM
            drill = max(rule.GetViaDrill(), settings.m_MinThroughDrill)
            via = max(rule.GetViaDiameter(), settings.m_ViasMinSize, drill + 2 * settings.m_ViasMinAnnularWidth)
            self.nets[code] = Net(code, info.GetNetname(), width, min(width, thinnest),
                                  max(rule.GetClearance(), settings.m_MinClearance) / MM, via / MM, drill / MM,
                                  poured.get(code, set()))
        self.fixed = [*board.GetPads(), *board.GetTracks()]
        self.areas = [z for z in board.Zones() if z.GetIsRuleArea()]
        self.areas += [z for f in board.GetFootprints() for z in f.Zones() if z.GetIsRuleArea()]
        self.graphics = [(g, False) for g in board.GetDrawings()]
        for part in board.GetFootprints():
            pads = [p.GetBoundingBox() for p in part.Pads()]
            self.graphics += [(g, any(g.GetBoundingBox().Intersects(p) for p in pads)) for g in part.GraphicalItems()]

    def mask(self, item, layer, grow):
        if isinstance(item, pcbnew.ZONE):
            poly = pcbnew.SHAPE_POLY_SET(item.Outline())
            poly.Inflate(int(grow * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        else:
            poly = pcbnew.SHAPE_POLY_SET()
            item.TransformShapeToPolygon(poly, layer, int(grow * MM), 5000, pcbnew.ERROR_OUTSIDE)
        return self.grid.window(poly)

    def hole(self, item, grow):
        poly = pcbnew.SHAPE_POLY_SET()
        item.GetEffectiveHoleShape().TransformToPolygon(poly, 5000, pcbnew.ERROR_OUTSIDE)
        poly.Inflate(int(grow * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        return self.grid.window(poly)

    def owner(self, kind, half, clearance):
        """Which net may put a track centre (kind 'track') or a via centre in each cell."""
        key = kind, round(half, 3), round(clearance, 3)
        if key in self.owners:
            return self.owners[key]
        depth = 1 if kind == "via" else len(self.cu)
        cells = np.zeros((depth, *self.shape[1:]), np.int32)

        def claim(level, window, code, share=False):
            rows, columns, mask = window
            view = cells[level, rows, columns]
            if not share:
                view[mask & (view != 0) & (view != code)] = -1
            view[mask & (view == 0)] = code

        inside = np.zeros(self.shape[1:], bool)
        edge = outline(self.board)
        edge.Inflate(-int((self.edge + half) * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        rows, columns, mask = self.grid.window(edge)
        inside[rows, columns] = mask
        cells[:, ~inside] = -1
        for i, layer in enumerate(self.cu):
            level = 0 if kind == "via" else i
            for item in self.fixed:
                if item.IsOnLayer(layer):
                    code = item.GetNetCode()
                    gap = max(clearance, self.nets[code].clearance if code else 0)
                    claim(level, self.mask(item, layer, half + gap + self.sag / (half + gap)), code or -1)
            opening = {pcbnew.F_Cu: pcbnew.F_Mask, pcbnew.B_Cu: pcbnew.B_Mask}.get(layer, layer)
            for item, on_pad in self.graphics:  # copper drawn over a pad, as in a net tie, leaves the pad reachable
                if item.GetLayer() in (layer, opening):
                    claim(level, self.mask(item, item.GetLayer(), half + clearance), -1, on_pad)
            for area in self.areas:
                banned = area.GetDoNotAllowVias() if kind == "via" else area.GetDoNotAllowTracks()
                if banned and area.IsOnLayer(layer):
                    claim(level, self.mask(area, layer, half), -1)
        for item in self.fixed:
            if item.HasHole():
                plated = item.Type() == pcbnew.PCB_VIA_T or item.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH
                if kind == "via":
                    claim(0, self.hole(item, max(self.fab["drill"] / 2 + self.drill_gap, 0 if plated else half + 0.2)), -1)
                elif not plated:
                    for level in range(depth):
                        claim(level, self.hole(item, half + 0.2), -1)
            if kind == "via" and item.Type() == pcbnew.PCB_PAD_T and item.GetAttribute() == pcbnew.PAD_ATTRIB_SMD:
                claim(0, self.mask(item, item.GetPrincipalLayer(), half), -1)
        self.owners[key] = cells
        count = np.zeros(cells.shape, np.int16)
        for net in self.nets.values():
            self.tally(count, key, net, 1)
        self.used[key] = count
        return cells

    def maps(self, net):
        keys = [("track", net.width / 2), ("track", net.neck / 2), ("via", net.via / 2)]
        found = [self.owner(kind, half, net.clearance) for kind, half in keys]
        return found, [self.used[kind, round(half, 3), round(net.clearance, 3)] for kind, half in keys]

    def tally(self, count, key, net, sign):
        """Add or remove the cells a net's copper denies to tracks or vias of the size in key."""
        kind, half, clearance = key
        gap = max(net.clearance, clearance) + half
        gap += self.sag / gap
        marks = {}
        mark = lambda level: marks.setdefault(level, np.zeros(self.shape[1:], np.int16))
        for path in net.paths:
            for layer, a, b, width in path["runs"]:
                stamp(mark(0 if kind == "via" else layer), *a, *b, (gap + width / 2) / self.grid.pitch - 1e-6, 1)
            for spot in path["vias"]:
                for level in range(count.shape[0]):
                    stamp(mark(level), *spot, *spot, (gap + net.via / 2) / self.grid.pitch - 1e-6, 1)
        for level, cells in marks.items():
            count[level] += sign * cells

    def apply(self, net, sign):
        for key, count in self.used.items():
            self.tally(count, key, net, sign)

    def find_terminals(self, only):
        """Group each net's pads, copper and fills that already touch. Groups with a pad are terminals; tracks that reach
        none are loose."""
        self.board.BuildConnectivity()
        links = self.board.GetConnectivity()
        items = [i for i in [*self.board.GetPads(), *self.board.GetTracks()] if i.GetNetCode() in only]
        items += [z for z in self.board.Zones() if not z.GetIsRuleArea() and z.GetNetCode() in only]
        group = {i.m_Uuid.AsString(): n for n, i in enumerate(items)}
        parent = list(range(len(items)))

        def root(n):
            while parent[n] != n:
                parent[n] = parent[parent[n]]
                n = parent[n]
            return n

        islands = []
        for n, item in enumerate(items):
            if item.Type() == pcbnew.PCB_ZONE_T:
                islands += self.islands(item)
                continue
            for other in [*links.GetConnectedPads(item), *links.GetConnectedTracks(item)]:
                if other.m_Uuid.AsString() in group:
                    parent[root(n)] = root(group[other.m_Uuid.AsString()])
        for *island, inside in islands:
            parent.append(len(parent))
            touching = inside(items)
            items.append(tuple(island))
            for n in touching:
                parent[root(n)] = len(parent) - 1
        for net in self.nets.values():
            if net.code in only:
                net.terminals = []
        groups, self.loose = {}, []
        for n, item in enumerate(items):
            if isinstance(item, tuple) or item.Type() != pcbnew.PCB_ZONE_T:
                groups.setdefault(root(n), []).append(item)
        for members in groups.values():
            if not any(is_pad(m) or not isinstance(m, tuple) and m.m_Uuid.AsString() in self.tips for m in members):
                self.loose += [m for m in members if not isinstance(m, tuple)]
                continue
            code = members[0][0] if isinstance(members[0], tuple) else members[0].GetNetCode()
            self.nets[code].terminals.append(members)

    def islands(self, zone):
        """Each separate filled area of a zone, with a test for the items that touch it."""
        found = []
        for layer in zone.GetLayerSet().CuStack():
            fill = zone.GetFilledPolysList(layer)
            for i in range(fill.OutlineCount()):
                area, level = pcbnew.SHAPE_POLY_SET(fill.Outline(i)), self.cu.index(layer)

                def inside(items, area=area, layer=layer, level=level, code=zone.GetNetCode()):
                    return [n for n, item in enumerate(items) if isinstance(item, tuple) and item[:2] == (code, level)
                            and item[4] is not zone and area.Collide(item[3], 0) or not isinstance(item, tuple) and
                            item.Type() != pcbnew.PCB_ZONE_T and item.GetNetCode() == code and item.IsOnLayer(layer)
                            and area.Collide(item.GetEffectiveShape(layer), 0)]

                core = pcbnew.SHAPE_POLY_SET(area)
                core.Inflate(-int(0.15 * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
                rows, columns, mask = self.grid.window(core)
                y, x = np.nonzero(mask)
                cells = level * self.shape[1] * self.shape[2] + (y + rows.start) * self.shape[2] + x + columns.start
                found.append((zone.GetNetCode(), level, cells, area, zone, inside))
        return found

    def cells(self, item):
        """Flat indices where a track may end on this item."""
        if isinstance(item, tuple):
            return item[2] if self.usable[item[1]] else item[2][:0]
        found, plane = [], self.shape[1] * self.shape[2]
        ends = self.tips.get(item.m_Uuid.AsString())
        if ends is not None:
            level = self.cu.index(item.GetLayer()) * plane
            return np.array([level + round(y) * self.shape[2] + round(x) for x, y in ends], np.int64)
        for i, layer in enumerate(self.cu):
            if not self.usable[i] or not item.IsOnLayer(layer):
                continue
            box = item.GetBoundingBox()
            small = min(box.GetWidth(), box.GetHeight()) / MM
            for shrink in (small / 4, small / 8, 0):
                rows, columns, mask = self.mask(item, layer, -shrink)
                y, x = np.nonzero(mask)
                if len(y):
                    break
            if not len(y):
                x, y = (np.array([round(v)]) for v in self.grid.cell(item.GetPosition()))
                rows = columns = slice(0, 0)
            found.append(i * plane + (y + rows.start) * self.shape[2] + x + columns.start)
        return np.concatenate(found) if found else np.empty(0, np.int64)

    def near(self, net):
        """Cells beside the net's own pads, where a wide track may narrow to fit between pins."""
        close = np.zeros(self.shape, bool)
        for members in net.terminals:
            for item in members:
                if is_pad(item):
                    for i, layer in enumerate(self.cu):
                        if item.IsOnLayer(layer):
                            rows, columns, mask = self.mask(item, layer, 0.8)
                            close[i, rows, columns] |= mask
        return close

    def connect(self, net, press, stubs):
        """Lay the net's missing stubs, then join its terminals. A negative press treats other nets as solid."""
        (wide, neck, via), (used, neck_used, used_via) = self.maps(net)
        close = self.near(net)
        own_vias = via[0].copy()
        size = self.grid.pitch
        nothing = np.zeros(self.shape, bool)

        def run(sources, targets, to_via=False):
            path, marked = search(net.code, wide, neck, own_vias, close, used, neck_used, used_via[0], self.history, sources,
                                  targets, to_via, self.usable, press, VIA_COST / size, self.detour, self.g, self.came,
                                  self.touched)
            self.g[self.touched[:marked]] = np.inf
            self.came[self.touched[:marked]] = -1
            return path

        def reserve(vias):
            for x, y in vias:
                stamp(own_vias, x, y, x, y, (net.drill + self.drill_gap) / size, -1)
                own_vias[y, x] = net.code

        def commit(path, pad=None, link=None):
            blocked = (wide != 0) & (wide != net.code) | close & (used > 0)
            net.paths.append(self.shape_path(net, path, blocked, pad) | {"link": link, "era": net.era})
            reserve(net.paths[-1]["vias"])

        for path in net.paths:
            reserve(path["vias"])
        done = {id(path["pad"]) for path in net.paths}
        for pad in stubs:
            path = run(self.cells(pad), nothing, True) if id(pad) not in done else ()
            if len(path):
                commit(path, pad)
        if net.poured and not net.era:
            return
        groups = {n: cells for n, cells in enumerate(np.concatenate([self.cells(m) for m in members])
                                                     for members in net.terminals) if len(cells)}
        for path in [p for p in net.paths if p["link"] and p["era"] == net.era]:
            a, b = [next((n for n in groups if path["cells"][end] in groups[n]), None) for end in (0, -1)]
            if a is None or b is None:
                net.paths = [p for p in net.paths if p is not path]
            elif a != b:
                groups[a] = np.concatenate([groups[a], groups.pop(b), path["cells"]])
        waiting = sorted(groups.values(), key=len)
        joined = waiting.pop(0) if waiting else None
        while waiting:
            targets = nothing.copy()
            for cells in waiting:
                targets.flat[cells] = True
            path = run(joined, targets)
            if not len(path):
                joined = waiting.pop(0)
                continue
            hit = next(i for i, cells in enumerate(waiting) if path[-1] in cells)
            commit(path, link=True)
            joined = np.concatenate([joined, waiting.pop(hit), path])

    def shape_path(self, net, path, slim, pad):
        """Turn cells into straight runs (layer, start, end, width) and via positions."""
        plane, width = self.shape[1] * self.shape[2], self.shape[2]
        spots = [(int(c // plane), int(c % plane % width), int(c % plane // width)) for c in path]
        thin = slim.flat[path]
        runs, vias = [], []
        for (a, b), narrow in zip(zip(spots, spots[1:]), (p or q for p, q in zip(thin, thin[1:]))):
            if a[0] != b[0]:
                vias.append(a[1:])
                continue
            size, last = net.neck if narrow else net.width, runs[-1] if runs else None
            if last and last[0] == a[0] and last[2] == a[1:] and last[3] == size and (
                    np.sign(last[2][0] - last[1][0]), np.sign(last[2][1] - last[1][1])) == (b[1] - a[1], b[2] - a[2]):
                runs[-1] = (a[0], last[1], b[1:], size)
            else:
                runs.append((a[0], a[1:], b[1:], size))
        if pad:
            vias.append(spots[-1][1:])
        return {"cells": path, "thin": thin, "runs": runs, "vias": vias, "pad": pad}

    def clashes(self, net, press=0.0):
        """The net's paths that sit too close to another net's copper; press makes those cells dearer."""
        _, (used, neck_used, used_via) = self.maps(net)
        found = []
        for path in net.paths:
            cells = path["cells"]
            bad = cells[np.where(path["thin"], neck_used.flat[cells], used.flat[cells]) > 1]
            self.history.flat[bad] += press / 10
            if len(bad) or any(used_via[0, y, x] > 1 for x, y in path["vias"]):
                found.append(path)
        return found

    def negotiate(self, jobs, active, deadline):
        """jobs: {net code: pads that need a stub to a pour}. Starts with the active nets and draws in what they hit."""
        span = {}
        for code in jobs:
            places = [p.GetPosition() for p in self.board.GetPads() if p.GetNetCode() == code]
            span[code] = max(p.x for p in places) - min(p.x for p in places) + max(p.y for p in places) - min(
                p.y for p in places)
        order = sorted(jobs, key=lambda code: (not self.nets[code].poured, span[code]))
        active = [code for code in order if code in active]
        press, fewest, stale = 0.5, len(active), 0
        while active and stale < 40 and time.time() < deadline:
            for code in active:
                if time.time() < deadline:
                    net = self.nets[code]
                    self.rip(net)
                    self.connect(net, press, jobs[code])
                    self.apply(net, 1)
            active = [code for code in order if self.clashes(self.nets[code], press)]
            stale = 0 if len(active) < fewest else stale + 1
            fewest = min(fewest, len(active))
            press = min(press * 1.5, 300)
        while active:
            worst = max(active, key=lambda code: len(self.clashes(self.nets[code])))
            self.rip(self.nets[worst])
            self.apply(self.nets[worst], 1)
            active = [code for code in order if self.clashes(self.nets[code])]
        for code in order:
            net = self.nets[code]
            if net.poured or not net.paths:
                self.apply(net, -1)
                self.connect(net, -1.0, jobs[code])
                self.apply(net, 1)

    def rip(self, net):
        """Take up the net, or only the clashing parts of one that has a pour."""
        bad = {id(path) for path in self.clashes(net)} if net.poured else None
        self.apply(net, -1)
        net.paths = [path for path in net.paths if net.poured and id(path) not in bad]

    def spot(self, cell):
        return pcbnew.VECTOR2I(*self.grid.spot(*cell))

    def track(self, start, end, width, layer, code):
        track = pcbnew.PCB_TRACK(self.board)
        track.SetStart(self.spot(start))
        track.SetEnd(self.spot(end))
        track.SetWidth(int(width * MM))
        track.SetLayer(layer)
        track.SetNetCode(code)
        self.board.Add(track)
        return track

    def write(self):
        """Draw the paths as tracks and vias, and return them."""
        made = []
        for net in self.nets.values():
            for path in net.paths:
                for layer, a, b, width in path["runs"]:
                    made.append(self.track(a, b, width, self.cu[layer], net.code))
            for cell in {cell for path in net.paths for cell in path["vias"]}:
                made.append(add_via(self.board, self.spot(cell), net))
        return made


def add_via(board, spot, net):
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(spot)
    via.SetWidth(int(net.via * MM))
    via.SetDrill(int(net.drill * MM))
    via.SetNetCode(net.code)
    board.Add(via)
    return via


def thermal_vias(router, only):
    """A grid of vias under every large pad that a pour on another layer can cool, unless its footprint has holes there."""
    board = router.board
    drilled = [p for p in board.GetPads() if p.HasHole()]
    for pad in list(board.GetPads()):
        net = router.nets.get(pad.GetNetCode())
        side = min(pad.GetSize().x, pad.GetSize().y) / MM
        elsewhere = net and net.poured - {pad.GetPrincipalLayer()}
        if not elsewhere or net.code not in only or side < 1.5 or any(pad.HitTest(p.GetPosition()) for p in drilled) or any(
                t.Type() == pcbnew.PCB_VIA_T and pad.HitTest(t.GetPosition()) for t in board.GetTracks()):
            continue
        poly = pcbnew.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(poly, pad.GetPrincipalLayer(), -int(net.via / 2 * MM), 5000, pcbnew.ERROR_INSIDE)
        box, step = poly.BBox(), 1.2 * MM
        spread = lambda size: [step * (i - (n - 1) / 2) for n in [int(size // step) + 1] for i in range(n)]
        for dx in spread(box.GetWidth()):
            for dy in spread(box.GetHeight()):
                spot = box.Centre() + pcbnew.VECTOR2I(int(dx), int(dy))
                clear = all(not other.IsOnLayer(layer) or other.GetNetCode() == net.code or
                            not other.GetEffectiveShape(layer).Collide(spot, int((net.via / 2 + net.clearance) * MM))
                            for other in router.fixed for layer in router.cu)
                if poly.Contains(spot) and clear:
                    add_via(board, spot, net)


def explain(router, net):
    """Why a net stayed open: the pins with no way out, and what surrounds them."""
    (wide, neck, via), (used, _, _) = router.maps(net)
    notes = []
    for members in net.terminals:
        cells = np.concatenate([router.cells(m) for m in members])
        reach = np.zeros(router.shape, bool)
        reach.flat[cells] = True
        steps = int(1.2 / router.grid.pitch)
        free = ((neck == 0) | (neck == net.code)) & (used == 0)
        for _ in range(steps):
            grown = reach.copy()
            grown[:, 1:] |= reach[:, :-1]
            grown[:, :-1] |= reach[:, 1:]
            grown[:, :, 1:] |= reach[:, :, :-1]
            grown[:, :, :-1] |= reach[:, :, 1:]
            grown &= free | reach
            if (grown == reach).all():
                break
            reach = grown
        else:
            continue
        pad = next(filter(is_pad, members))
        around = set()
        for other in router.board.GetPads():
            if other.GetNetCode() != net.code and distance(other.GetPosition(), pad.GetPosition()) < 2.5:
                around.add(other.GetParentFootprint().GetReference())
        notes.append(f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()} is closed in by "
                     f"{', '.join(sorted(around)) or 'other tracks'}")
    return "; ".join(notes) or "no path left between its pins; move parts apart, narrow it or add layers"


def lay(board, fab, pitch, codes, deadline, tips):
    """Route everything open in these nets, then join the pieces their copper cut the pours into."""
    fill_zones(board)
    router = Router(board, fab, pitch, tips)
    router.find_terminals(codes)
    jobs = {}
    for code in codes:
        net = router.nets[code]
        jobs[code] = [pad for members in net.terminals for pad in members if is_pad(pad) and not pad.HasHole()
                      and (len(net.poured) > 1 or not pad.IsOnLayer(*net.poured))
                      and not any(is_via(m) and distance(m.GetPosition(), pad.GetPosition()) < 2 for m in members)
                      ] if net.poured else []
        if not jobs[code] and len(net.terminals) < 2:
            del jobs[code]
    active = jobs.keys()
    for attempt in range(8):
        router.negotiate(jobs, active, deadline)
        made = router.write()
        fill_zones(board)
        poured = {code for code in codes if router.nets[code].poured}
        router.find_terminals(poured)
        active = {code for code in poured if len(router.nets[code].terminals) > 1}
        if not active or time.time() > deadline or attempt == 7:
            return made
        for item in made:
            board.Remove(item)
        for code in active:
            router.nets[code].era += 1
            jobs.setdefault(code, [])


def open_nets(board, fab, codes):
    router = Router(board, fab, 0.1)
    router.find_terminals(codes)
    return router, {code: len(router.nets[code].terminals) - 1 for code in codes
                    if len(router.nets[code].terminals) > 1}


def make_room(board, fab, pitch, codes, laid, deadline, tips):
    """Take up this run's copper around each open connection and try those nets together, keeping what helps."""
    for reach in (1.5, 3, 5, 8):
        router, missing = open_nets(board, fab, codes)
        if not missing or time.time() > deadline:
            return
        spots = [m.GetPosition() for code in missing for members in router.nets[code].terminals for m in members
                 if is_pad(m) or is_via(m)]
        crowd = {t.GetNetCode() for t in laid
                 if any(t.HitTest(spot, int(reach * MM)) for spot in spots)} | missing.keys()
        lifted = [t for t in laid if t.GetNetCode() in crowd]
        for track in lifted:
            board.Remove(track)
        fresh = lay(board, fab, pitch, crowd, deadline, tips)
        if sum(open_nets(board, fab, codes)[1].values()) < sum(missing.values()):
            laid = [t for t in laid if t not in lifted] + fresh
            continue
        for track in fresh:
            board.Remove(track)
        for track in lifted:
            board.Add(track)
        fill_zones(board)


def drc(home, board):
    home.save(board)
    home.out.mkdir(parents=True, exist_ok=True)
    report = home.out / "route-drc.json"
    run("pcb", "drc", "--severity-all", "--format", "json", "-o", report, home.pcb)
    return json.loads(report.read_text(encoding="utf-8"))


def finish(home, board, kept):
    """Join pads solidly to a pour that KiCad finds has too few spokes, and drop new vias that join one layer only."""
    found = {}
    for violation in drc(home, board)["violations"]:
        found.setdefault(violation["type"], set()).update(i["uuid"] for i in violation["items"])
    for pad in board.GetPads():
        if pad.m_Uuid.AsString() in found.get("starved_thermal", ()):
            pad.SetLocalZoneConnection(pcbnew.ZONE_CONNECTION_FULL)
    for track in list(board.GetTracks()):
        if track.m_Uuid.AsString() in found.get("via_dangling", set()) - kept:
            board.Delete(track)
    prune(board, [], kept)
    fill_zones(board)


def prune(board, loose, kept):
    """Remove new copper that leads nowhere: groups without a pad, then track ends that touch nothing."""
    loose = loose + dangling(board)
    while mine := {t.m_Uuid.AsString(): t for t in loose if t.m_Uuid.AsString() not in kept}:
        for track in mine.values():
            board.Delete(track)
        loose = dangling(board)


def dangling(board):
    board.BuildConnectivity()
    links = board.GetConnectivity()
    return [t for t in board.GetTracks() if t.Type() != pcbnew.PCB_VIA_T and links.TestTrackEndpointDangling(t, True)]


def pitch_for(router):
    """Grid pitch in mm: fine on small boards, coarser on large ones."""
    box = frame(router.board)
    size = box.GetWidth() / MM * box.GetHeight() / MM * len(router.cu)
    finest = min(net.width + net.clearance for net in router.nets.values())
    return 0.05 if size < 5_000 else 0.1 if finest < 0.6 else 0.15


def route(project: str, nets: list[str] | None = None, fresh: bool = False, seconds: float = 180) -> dict:
    """Route the board. By default finishes only what is open and keeps all copper already there.
    nets limits the work to those nets. fresh takes up their unlocked copper first and lays it again.
    Differential pairs (D+ and D-, X_P and X_N) run side by side. Reports each connection it could not make, and why."""
    home = Project(project)
    board = home.load()
    codes = {code for code in range(1, board.GetNetCount())
             if not nets or board.FindNet(code).GetNetname() in nets}
    missing = set(nets or []) - {board.FindNet(code).GetNetname() for code in codes}
    if missing:
        raise ValueError(f"No such nets: {', '.join(sorted(missing))}")
    if fresh:
        for track in list(board.GetTracks()):
            if track.GetNetCode() in codes and not track.IsLocked():
                board.Delete(track)
    kept = {t.m_Uuid.AsString() for t in board.GetTracks()}
    started = time.time()
    deadline = started + seconds
    fab = FABS[home.spec.get("fab", "jlcpcb")]
    router = Router(board, fab, 1.0)
    thermal_vias(router, codes)
    pitch = pitch_for(router)
    paired, tips = lay_pairs(Router(board, fab, pitch), codes)
    laid = lay(board, fab, pitch, codes, deadline, tips)
    make_room(board, fab, pitch, codes, laid, deadline, tips)
    prune(board, open_nets(board, fab, codes)[0].loose, kept)
    finish(home, board, kept)
    report = drc(home, board)
    router, missing = open_nets(board, fab, codes)
    named = re.findall(r"\[([^\]]+)\]", " ".join(i["description"] for v in report["unconnected_items"] for i in v["items"]))
    missing = {*missing, *(code for code in codes if router.nets[code].name in named)}
    tracks = [t for t in board.GetTracks() if t.Type() != pcbnew.PCB_VIA_T]
    narrow = {t.GetNetname() for t in tracks if t.GetWidth() / MM < router.nets[t.GetNetCode()].width - 0.001}
    return {"open": {router.nets[code].name: explain(router, router.nets[code]) for code in missing},
            "tracks_mm": round(sum(t.GetLength() for t in tracks) / MM, 1), "vias": len(board.GetTracks()) - len(tracks),
            "narrowed_beside_pins": sorted(narrow), "pairs": pair_report(board, router, codes, paired),
            "drc_errors": dict(Counter(v["type"] for v in report["violations"] if v["severity"] == "error")),
            "seconds": round(time.time() - started, 1)}


TOOLS = [route]
