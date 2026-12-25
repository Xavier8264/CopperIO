"""Negotiated-congestion router: nets may cross at first, then pay ever more until every conflict is gone."""
import time
from dataclasses import dataclass, field

import numpy as np
import pcbnew

from .kicad import FABS, MM, Project, distance, fill_zones, frame, origin, outline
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
    terminals: list = field(default_factory=list)
    paths: list = field(default_factory=list)


class Router:
    def __init__(self, board, fab, pitch):
        self.board, self.fab = board, fab
        self.grid = grid = Grid(board, pitch)
        self.cu = list(board.GetEnabledLayers().CuStack())
        self.shape = (len(self.cu), grid.height, grid.width)
        self.usable = np.array([board.GetLayerType(l) != pcbnew.LT_POWER for l in self.cu])
        self.detour = np.array([1.0 if l == pcbnew.F_Cu else 1.15 for l in self.cu])
        settings = board.GetDesignSettings()
        self.settings = settings.m_NetSettings
        self.drill_gap = settings.m_HoleToHoleMin / MM
        self.edge = max(settings.m_CopperEdgeClearance / MM, fab["edge"])
        self.nets, self.owners, self.used = {}, {}, {}
        self.history = np.zeros(self.shape, np.float32)
        self.g = np.full(np.prod(self.shape), np.inf, np.float32)
        self.came = np.full(np.prod(self.shape), -1, np.int64)
        self.touched = np.empty(np.prod(self.shape), np.int64)
        poured = {}
        for zone in board.Zones():
            if not zone.GetIsRuleArea():
                poured.setdefault(zone.GetNetCode(), set()).update(zone.GetLayerSet().CuStack())
        for code in range(1, board.GetNetCount()):
            info = board.FindNet(code)
            rule = self.settings.GetEffectiveNetClass(info.GetNetname())
            width = rule.GetTrackWidth() / MM
            self.nets[code] = Net(code, info.GetNetname(), width, min(width, max(fab["track"], 0.15)),
                                  rule.GetClearance() / MM, rule.GetViaDiameter() / MM, rule.GetViaDrill() / MM,
                                  poured.get(code, set()))
        self.fixed = [*board.GetPads(), *board.GetTracks()]
        self.areas = [z for z in board.Zones() if z.GetIsRuleArea()]
        self.areas += [z for f in board.GetFootprints() for z in f.Zones() if z.GetIsRuleArea()]
        self.graphics = [d for d in [*board.GetDrawings(), *(g for f in board.GetFootprints()
                                                             for g in f.GraphicalItems())] if d.IsOnCopperLayer()]

    def mask(self, item, layer, grow):
        poly = pcbnew.SHAPE_POLY_SET()
        if isinstance(item, pcbnew.ZONE):
            poly = pcbnew.SHAPE_POLY_SET(item.Outline())
            poly.Inflate(int(grow * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        else:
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

        def claim(level, window, code):
            rows, columns, mask = window
            view = cells[level, rows, columns]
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
                    claim(level, self.mask(item, layer, half + gap), code or -1)
            for item in self.graphics:
                if item.IsOnLayer(layer):
                    claim(level, self.mask(item, layer, half + clearance), -1)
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
            for path in net.paths:
                self._count(count, key, net, path, 1)
        self.used[key] = count
        return cells

    def maps(self, net):
        keys = [("track", net.width / 2), ("track", net.neck / 2), ("via", net.via / 2)]
        found = [self.owner(kind, half, net.clearance) for kind, half in keys]
        return found, [self.used[kind, round(half, 3), round(net.clearance, 3)] for kind, half in keys]

    def _count(self, count, key, net, path, sign):
        """Add or remove the cells a path denies to tracks or vias of the size in key."""
        kind, half, clearance = key
        gap = max(net.clearance, clearance) + half
        marks = {}
        for layer, a, b, width in path["runs"]:
            level = 0 if kind == "via" else layer
            mark = marks.setdefault(level, np.zeros(self.shape[1:], np.uint8))
            stamp(mark, *a, *b, (gap + width / 2) / self.grid.pitch - 1e-6, 1)
        for x, y in path["vias"]:
            for level in range(count.shape[0]):
                mark = marks.setdefault(level, np.zeros(self.shape[1:], np.uint8))
                stamp(mark, x, y, x, y, (gap + net.via / 2) / self.grid.pitch - 1e-6, 1)
        for level, mark in marks.items():
            count[level] += sign * mark.astype(np.int16)

    def apply(self, net, path, sign):
        for key, count in self.used.items():
            self._count(count, key, net, path, sign)

    def find_terminals(self, only):
        """Group each net's pads, copper and fills that already touch; every group is one terminal."""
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
        for code, level, cells, inside in islands:
            parent.append(len(parent))
            me = len(parent) - 1
            items.append((code, level, cells))
            for n in inside(items):
                parent[root(n)] = me
        for net in self.nets.values():
            if net.code in only:
                net.terminals = []
        groups = {}
        for n, item in enumerate(items):
            if isinstance(item, tuple) or item.Type() != pcbnew.PCB_ZONE_T:
                groups.setdefault(root(n), []).append(item)
        for members in groups.values():
            if not any(map(is_pad, members)):
                continue
            code = members[0][0] if isinstance(members[0], tuple) else members[0].GetNetCode()
            self.nets[code].terminals.append(members)

    def islands(self, zone):
        """Each separate filled area of a zone, with a test for the items that touch it."""
        found = []
        for layer in zone.GetLayerSet().CuStack():
            fill = zone.GetFilledPolysList(layer)
            for i in range(fill.OutlineCount()):
                area = pcbnew.SHAPE_POLY_SET(fill.Outline(i))

                def inside(items, area=area, layer=layer, code=zone.GetNetCode()):
                    return [n for n, item in enumerate(items) if not isinstance(item, tuple) and
                            item.Type() != pcbnew.PCB_ZONE_T and item.GetNetCode() == code and item.IsOnLayer(layer)
                            and area.Collide(item.GetEffectiveShape(layer), 0)]

                core = pcbnew.SHAPE_POLY_SET(area)
                core.Inflate(-int(0.15 * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
                rows, columns, mask = self.grid.window(core)
                y, x = np.nonzero(mask)
                level = self.cu.index(layer)
                cells = level * self.shape[1] * self.shape[2] + (y + rows.start) * self.shape[2] + x + columns.start
                found.append((zone.GetNetCode(), level, cells, inside))
        return found

    def cells(self, item):
        """Flat indices where a track may end on this item."""
        if isinstance(item, tuple):
            return item[2] if self.usable[item[1]] else item[2][:0]
        found, plane = [], self.shape[1] * self.shape[2]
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

    def connect(self, net, press, fanout):
        """Join the net's terminals. A negative press treats other nets' copper as solid. Returns what stayed open."""
        (wide, neck, via), (used, _, used_via) = self.maps(net)
        close = self.near(net)
        own_vias = via[0].copy()
        size = self.grid.pitch
        plane = self.shape[1] * self.shape[2]

        def run(sources, targets, to_via):
            path, marked = search(net.code, wide, neck, own_vias, close, used, used_via[0], self.history, sources,
                                  targets, to_via, self.usable, press, VIA_COST / size, self.detour, self.g, self.came,
                                  self.touched)
            self.g[self.touched[:marked]] = np.inf
            self.came[self.touched[:marked]] = -1
            return path

        def commit(path, end_via):
            made = self.shape_path(net, path, wide, end_via)
            for x, y in made["vias"]:
                stamp(own_vias, x, y, x, y, (net.drill + self.drill_gap) / size, -1)
                own_vias[y, x] = net.code
            net.paths.append(made)
            self.apply(net, made, 1)

        nothing = np.zeros(self.shape, bool)
        if fanout:
            missed = 0
            for item in fanout:
                path = run(self.cells(item), nothing, True)
                if len(path):
                    commit(path, True)
                missed += not len(path)
            return missed
        groups = [np.concatenate([self.cells(m) for m in members]) for members in net.terminals]
        groups = [g for g in groups if len(g)]
        if len(groups) < 2:
            return 0
        groups.sort(key=len)
        joined, waiting, missed = groups[0], groups[1:], 0
        while waiting:
            targets = nothing.copy()
            for cells in waiting:
                targets.flat[cells] = True
            path = run(joined, targets, False)
            if not len(path):
                missed += 1
                joined = np.concatenate([waiting.pop(0)])
                continue
            hit = next(i for i, cells in enumerate(waiting) if path[-1] in cells)
            commit(path, False)
            joined = np.concatenate([joined, waiting.pop(hit), path])
        return missed

    def shape_path(self, net, path, wide, end_via):
        """Turn cells into straight runs (layer, start, end, width) and via positions."""
        plane, width = self.shape[1] * self.shape[2], self.shape[2]
        spots = [(int(c // plane), int(c % plane % width), int(c % plane // width)) for c in path]
        flat = wide.ravel()
        thin = [flat[c] not in (0, net.code) for c in path]
        runs, vias = [], []
        for (a, b), slim in zip(zip(spots, spots[1:]), (p or q for p, q in zip(thin, thin[1:]))):
            if a[0] != b[0]:
                vias.append(a[1:])
                continue
            size, last = net.neck if slim else net.width, runs[-1] if runs else None
            if last and last[0] == a[0] and last[2] == a[1:] and last[3] == size and (
                    np.sign(last[2][0] - last[1][0]), np.sign(last[2][1] - last[1][1])) == (b[1] - a[1], b[2] - a[2]):
                runs[-1] = (a[0], last[1], b[1:], size)
            else:
                runs.append((a[0], a[1:], b[1:], size))
        if end_via:
            vias.append(spots[-1][1:])
        return {"cells": path, "runs": runs, "vias": vias}

    def clashes(self, net):
        """Number of cells where this net's copper sits too close to another net's."""
        _, (used, neck_used, used_via) = self.maps(net)
        total = 0
        for path in net.paths:
            counts = np.minimum(used.flat[path["cells"]], neck_used.flat[path["cells"]] + 1)
            bad = path["cells"][counts > 1]
            self.history.flat[bad] += 0.5
            total += len(bad) + sum(int(used_via[0, y, x] > 1) for x, y in path["vias"])
        return total

    def negotiate(self, jobs, deadline, rounds=60):
        """jobs: {net code: pads to fan out to a pour, or None to join the net's terminals}."""
        span = {}
        for code in jobs:
            places = [p.GetPosition() for p in self.board.GetPads() if p.GetNetCode() == code]
            span[code] = max(p.x for p in places) - min(p.x for p in places) + max(p.y for p in places) - min(
                p.y for p in places)
        order = sorted(jobs, key=lambda code: (jobs[code] is None, span[code]))
        press, active = 0.5, order
        for _ in range(rounds):
            for code in active:
                net = self.nets[code]
                self.rip(net)
                self.connect(net, press, jobs[code])
            active = [code for code in order if self.clashes(self.nets[code])]
            if not active or time.time() > deadline:
                break
            press = min(press * 1.5, 1e4)
        while active:
            worst = max(active, key=lambda code: self.clashes(self.nets[code]))
            self.rip(self.nets[worst])
            active = [code for code in order if self.clashes(self.nets[code])]
        for code in order:
            net = self.nets[code]
            if not net.paths:
                self.connect(net, -1.0, jobs[code])

    def rip(self, net):
        for path in net.paths:
            self.apply(net, path, -1)
        net.paths = []

    def write(self):
        """Draw the paths as tracks and vias."""
        spot = lambda cell: pcbnew.VECTOR2I(*self.grid.spot(*cell))
        for net in self.nets.values():
            for path in net.paths:
                for layer, a, b, width in path["runs"]:
                    track = pcbnew.PCB_TRACK(self.board)
                    track.SetStart(spot(a))
                    track.SetEnd(spot(b))
                    track.SetWidth(int(width * MM))
                    track.SetLayer(self.cu[layer])
                    track.SetNetCode(net.code)
                    self.board.Add(track)
                for cell in path["vias"]:
                    add_via(self.board, spot(cell), net)


def add_via(board, spot, net):
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(spot)
    via.SetWidth(int(net.via * MM))
    via.SetDrill(int(net.drill * MM))
    via.SetNetCode(net.code)
    board.Add(via)


def thermal_vias(router, only):
    """A grid of vias under every large ground pad that a pour can cool."""
    board = router.board
    for pad in list(board.GetPads()):
        net = router.nets.get(pad.GetNetCode())
        side = min(pad.GetSize().x, pad.GetSize().y) / MM
        if not net or net.code not in only or not net.poured or side < 1.5 or pad.HasHole() or any(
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


def route(project: str, nets: list[str] | None = None, fresh: bool = False, seconds: float = 120) -> dict:
    """Route the board. By default finishes only what is open and keeps all copper already there.
    nets limits the work to those nets. fresh takes up their unlocked copper first and lays it again.
    Reports each connection it could not make, and why."""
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
    started = time.time()
    deadline = started + seconds
    fab = FABS[home.spec.get("fab", "jlcpcb")]
    box = frame(board)
    cells = box.GetWidth() / MM * box.GetHeight() / MM * board.GetCopperLayerCount()
    pitch = 0.05 if cells < 25_000 else 0.1
    fill_zones(board)
    thermal_vias(Router(board, fab, 1.0), codes)
    router = Router(board, fab, pitch)
    router.find_terminals(codes)
    jobs = {}
    for code in codes:
        net = router.nets[code]
        if net.poured:
            lone = [pad for members in net.terminals for pad in members if is_pad(pad) and not pad.HasHole()
                    and not any(is_via(m) and distance(m.GetPosition(), pad.GetPosition()) < 2 for m in members)]
            if lone:
                jobs[code] = lone
        elif len(net.terminals) > 1:
            jobs[code] = None
    router.negotiate(jobs, deadline)
    router.write()
    fill_zones(board)
    for _ in range(3):
        router = Router(board, fab, pitch)
        router.find_terminals(codes)
        split = {code: None for code in codes if len(router.nets[code].terminals) > 1}
        if not split:
            break
        router.negotiate(split, deadline, rounds=1)
        router.write()
        fill_zones(board)
    open_nets = {}
    router = Router(board, fab, pitch)
    router.find_terminals(codes)
    for code in codes:
        net = router.nets[code]
        if len(net.terminals) > 1:
            open_nets[net.name] = explain(router, net)
    home.save(board)
    tracks = [t for t in board.GetTracks() if t.Type() != pcbnew.PCB_VIA_T]
    narrow = sorted({t.GetNetname() for t in tracks
                     if t.GetWidth() / MM < router.nets[t.GetNetCode()].width - 0.001} if tracks else [])
    return {"open": open_nets, "tracks_mm": round(sum(t.GetLength() for t in tracks) / MM, 1),
            "vias": len(board.GetTracks()) - len(tracks), "narrowed_beside_pins": narrow,
            "seconds": round(time.time() - started, 1)}


TOOLS = [route]
