"""Differential pairs: both tracks laid side by side along one centre line."""
import numpy as np

from .kicad import MM, distance, pcbnew
from .search import search


def pairs(board, codes):
    """Net code pairs, positive first."""
    found = set()
    for code in codes:
        other = board.DpCoupledNet(board.FindNet(code))
        if other and other.GetNetCode() in codes:
            both = sorted((board.FindNet(code), other), key=lambda n: n.GetNetname().endswith(("-", "N", "M")))
            found.add(tuple(n.GetNetCode() for n in both))
    return sorted(found)


def ports(board, pair):
    """Where a pair meets each part, or two parts such as series resistors: its positive and negative pads that sit
    closest, with equally close choices."""
    found, single = [], ([], [])
    spread = lambda ends: distance(ends[0].GetPosition(), ends[1].GetPosition())
    held = [[[p for p in shape.Pads() if p.GetNetCode() == code] for code in pair] for shape in board.GetFootprints()]
    for plus, minus in held:
        if bool(plus) != bool(minus):
            single[not plus].extend(plus or minus)
    for plus, minus in [*(h for h in held if all(h)), single]:
        choices = sorted(((p, m) for p in plus for m in minus), key=spread)
        if choices and spread(choices[0]) < 6:
            found.append([c for c in choices if spread(c) < spread(choices[0]) + 0.1])
    return found


def offset(points, shift):
    """The polyline moved sideways by shift, mitred at its corners."""
    ways = np.diff(np.asarray(points, float), axis=0)
    ways /= np.linalg.norm(ways, axis=1)[:, None]
    normals = np.column_stack((-ways[:, 1], ways[:, 0]))
    joints = np.vstack((normals[:1], normals[:-1] + normals[1:], normals[-1:]))
    joints[1:-1] /= (1 + (normals[:-1] * normals[1:]).sum(1))[:, None]
    return points + shift * joints


def tip(end, centre):
    """The cell by a track's end that is no nearer to the pair's other track."""
    cells = np.floor(end) + [[0, 0], [0, 1], [1, 0], [1, 1]]
    clear = cells[(cells - end) @ (end - centre) > -1e-6]
    return clear[np.linalg.norm(clear - end, axis=1).argmin()]


def centre_line(router, start, end, half, clearance):
    """Straight corners, in cells, of a single-layer path wide enough for the pair."""
    grid, wide = router.grid, router.owner("track", half, clearance)
    plane = router.shape[1] * router.shape[2]
    rows, columns = np.indices(router.shape[1:])
    gates = []
    for plus, minus in (start, end):
        a, b = (grid.cell(p.GetPosition()) for p in (plus, minus))
        x, y = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        gates.append(np.hypot(columns - x, rows - y))
    closed = np.full(router.shape, -1, np.int32)
    for i, layer in enumerate(router.cu):
        if not router.usable[i] or not all(p.IsOnLayer(layer) for p in (*start, *end)):
            continue
        edges = []
        for gap in gates:
            gap = np.where(wide[i] == 0, gap, np.inf)
            edges.append(gap <= gap.min() + 0.3 / grid.pitch if gap.min() * grid.pitch < 2.5 else None)
        if any(e is None for e in edges):
            continue
        targets = np.zeros(router.shape, bool)
        targets[i] = edges[1]
        lane = closed.copy()
        lane[i] = wide[i]
        none = np.zeros(router.shape, np.int16)
        path, marked = search(-2, lane, lane, closed[0], targets, none, none, none[0], router.history,
                              i * plane + np.flatnonzero(edges[0]), targets, False, router.usable, 0.0, 1.0,
                              router.detour, router.g, router.came, router.touched)
        router.g[router.touched[:marked]] = np.inf
        router.came[router.touched[:marked]] = -1
        if len(path) * grid.pitch > 1:
            spots = np.column_stack((path % plane % router.shape[2], path % plane // router.shape[2])).astype(float)
            turns = [0, *(k for k in range(1, len(spots) - 1)
                          if (spots[k + 1] - spots[k] != spots[k] - spots[k - 1]).any()), len(spots) - 1]
            return layer, spots[turns]
    return None


def straight(router, start, end, half, clearance):
    """The centre line and the positive track's side of it, unless the pair would have to cross over."""
    found = centre_line(router, start, end, half, clearance)
    if found:
        layer, line = found
        apart = lambda pads: np.subtract(*(router.grid.cell(p.GetPosition()) for p in pads))
        first, last = (np.sign(way[0] * gap[1] - way[1] * gap[0]) for way, gap in (
            (line[1] - line[0], apart(start)), (line[-1] - line[-2], apart(end))))
        if first == last:
            return layer, line, first


def lay_pairs(router, codes):
    """Lay every pair not yet begun, nearest parts first. Returns the length each pair runs side by side, and for
    each track laid the free ends where other copper may join it."""
    board, coupled, tips = router.board, {}, {}
    begun = {t.GetNetCode() for t in board.GetTracks()}
    for pair in pairs(board, codes):
        stops = ports(board, pair)
        if len(stops) < 2 or begun & set(pair):
            continue
        plus, minus = (router.nets[code] for code in pair)
        rule = router.settings.GetEffectiveNetClass(plus.name)
        width = rule.GetDiffPairWidth() / MM if rule.HasDiffPairWidth() else plus.width
        gap = max(rule.GetDiffPairGap() / MM if rule.HasDiffPairGap() else 0.15, plus.clearance)
        joined, waiting, total = [stops[0]], stops[1:], 0
        while waiting:
            here, there = min(((a, b) for a in joined for b in waiting),
                              key=lambda ends: distance(ends[0][0][0].GetPosition(), ends[1][0][0].GetPosition()))
            waiting.remove(there)
            joined.append(there)
            found = next(filter(None, (straight(router, a, b, width + gap / 2, plus.clearance)
                                       for a in here for b in there)), None)
            if not found:
                continue
            layer, line, first = found
            shift = first * (width + gap) / 2 / router.grid.pitch
            for net, way in ((plus, shift), (minus, -shift)):
                spots = offset(line, way)
                for i, (a, b) in enumerate(zip(spots, spots[1:])):
                    track = router.track(a, b, width, layer, net.code)
                    tips[track.m_Uuid.AsString()] = ([tip(a, line[0])] * (i == 0)
                                                     + [tip(b, line[-1])] * (i == len(spots) - 2))
            total += np.linalg.norm(np.diff(line, axis=0), axis=1).sum() * router.grid.pitch
            router.fixed = [*board.GetPads(), *board.GetTracks()]
            router.owners.clear()
        coupled[pair] = total
    return coupled, tips


def pair_report(board, router, codes, coupled):
    length = lambda code: sum(t.GetLength() for t in board.GetTracks() if t.GetNetCode() == code
                              and t.Type() != pcbnew.PCB_VIA_T) / MM
    return {f"{router.nets[p].name} {router.nets[n].name}": {
        "side_by_side_mm": round(float(coupled.get((p, n), 0)), 1), "length_mm": [round(length(p), 2), round(length(n), 2)]}
        for p, n in pairs(board, codes)}
