"""Places parts by simulated annealing: short connections, room for the tracks, no overlaps, nothing off the board."""
import numpy as np
from numba import njit


@njit(cache=True)
def _area(table, rect, pitch):
    height, width = table.shape
    x0, y0, x1, y1 = rect / pitch
    inner = (max(0.0, min(x1, width - 1)) - min(max(0.0, x0), width - 1)) * (
        max(0.0, min(y1, height - 1)) - min(max(0.0, y0), height - 1))
    c0, c1 = min(max(int(np.floor(x0)), 0), width - 1), min(max(int(np.ceil(x1)), 0), width - 1)
    r0, r1 = min(max(int(np.floor(y0)), 0), height - 1), min(max(int(np.ceil(y1)), 0), height - 1)
    return ((x1 - x0) * (y1 - y0) - inner + table[r1, c1] - table[r0, c1] - table[r1, c0] + table[r0, c0]) * pitch ** 2


@njit(cache=True)
def _spread(load, room, bin_size, x0, y0, x1, y1, copper):
    """Add copper (mm2) evenly over a box. Returns how much worse the crowding gets, in mm of track."""
    rows, columns = load.shape
    if x1 - x0 < bin_size:
        x0, x1 = (x0 + x1 - bin_size) / 2, (x0 + x1 + bin_size) / 2
    if y1 - y0 < bin_size:
        y0, y1 = (y0 + y1 - bin_size) / 2, (y0 + y1 + bin_size) / 2
    density, change = copper / ((x1 - x0) * (y1 - y0)), 0.0
    for r in range(max(0, int(y0 / bin_size)), min(rows, int(y1 / bin_size) + 1)):
        high = min(y1, (r + 1) * bin_size) - max(y0, r * bin_size)
        for c in range(max(0, int(x0 / bin_size)), min(columns, int(x1 / bin_size) + 1)):
            wide = min(x1, (c + 1) * bin_size) - max(x0, c * bin_size)
            old = load[r, c]
            load[r, c] = new = old + density * high * wide
            change += (max(0.0, new - room[r, c]) ** 2 - max(0.0, old - room[r, c]) ** 2) / bin_size ** 2
    return change


@njit(cache=True)
def _claim(i, sign, marks, mark, pos, rot, rects, pads, part_pads, part_starts, net_of, net_pads, net_starts, crowd):
    """Add (sign 1) or remove (-1) the copper of a part's pads and nets, skipping nets already marked."""
    load, room, bin_size, wire, solid = crowd
    mine = rects[i, rot[i]]
    change = _spread(load, room, bin_size, mine[0] + pos[i, 0], mine[1] + pos[i, 1], mine[2] + pos[i, 0],
                     mine[3] + pos[i, 1], sign * solid[i])
    for k in range(part_starts[i], part_starts[i + 1]):
        net = net_of[part_pads[k]]
        if net < 0 or marks[net] == mark or wire[net] == 0:
            continue
        marks[net] = mark
        x0, y0, x1, y1 = _box(net, pos, rot, pads, net_pads, net_starts)
        change += _spread(load, room, bin_size, x0, y0, x1, y1, sign * wire[net] * (x1 - x0 + y1 - y0))
    return change


@njit(cache=True)
def _box(net, pos, rot, pads, net_pads, net_starts):
    x0 = y0 = 1e9
    x1 = y1 = -1e9
    for m in range(net_starts[net], net_starts[net + 1]):
        pad = net_pads[m]
        part = int(pads[pad, 0, 0])
        x = pos[part, 0] + pads[pad, 1 + rot[part], 0]
        y = pos[part, 1] + pads[pad, 1 + rot[part], 1]
        x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
    return x0, y0, x1, y1


@njit(cache=True)
def _cost(i, pos, rot, sides, rects, pads, part_pads, part_starts, net_of, net_pads, net_starts, weights, near,
          outside, pitch, press):
    total = 0.0
    seen = -1
    for k in range(part_starts[i], part_starts[i + 1]):
        net = net_of[part_pads[k]]
        if net < 0 or net == seen or weights[net] == 0:
            continue
        seen = net
        x0, y0, x1, y1 = _box(net, pos, rot, pads, net_pads, net_starts)
        total += weights[net] * (x1 - x0 + y1 - y0)
    for k in range(len(near)):
        a, b = near[k]
        pa, pb = int(pads[a, 0, 0]), int(pads[b, 0, 0])
        if pa == i or pb == i:
            total += 4 * np.hypot(pos[pa, 0] + pads[a, 1 + rot[pa], 0] - pos[pb, 0] - pads[b, 1 + rot[pb], 0],
                                  pos[pa, 1] + pads[a, 1 + rot[pa], 1] - pos[pb, 1] - pads[b, 1 + rot[pb], 1])
    mine = rects[i, rot[i]]
    ax0, ay0, ax1, ay1 = mine[0] + pos[i, 0], mine[1] + pos[i, 1], mine[2] + pos[i, 0], mine[3] + pos[i, 1]
    clash = 0.0
    for j in range(len(pos)):
        if j != i and sides[i] & sides[j]:
            other = rects[j, rot[j]]
            w = min(ax1, other[2] + pos[j, 0]) - max(ax0, other[0] + pos[j, 0])
            h = min(ay1, other[3] + pos[j, 1]) - max(ay0, other[1] + pos[j, 1])
            if w > 0 and h > 0:
                clash += w * h + 0.5 * min(w, h)
    off = _area(outside, np.array([ax0, ay0, ax1, ay1]), pitch)
    return total + press * (clash + off + (0.3 if off > 0.01 else 0)), clash


@njit(cache=True)
def anneal(pos, rot, freedom, sides, rects, pads, part_pads, part_starts, net_of, net_pads, net_starts, weights, near,
           outside, pitch, crowd, leash, moves, seed):
    """freedom: 0 fixed, 1 slides in x, 2 slides in y, 3 free. No part goes farther than leash from where it began.
    crowd: (copper per bin, room per bin, bin size, track pitch per net, pad copper per part).
    Returns the final cost; pos and rot change in place."""
    np.random.seed(seed)
    movable = np.flatnonzero(freedom)
    size = min(max(outside.shape) * pitch, 2 * leash)
    links = (pads, part_pads, part_starts, net_of, net_pads, net_starts)
    args = (*links, weights, near, outside, pitch)
    if len(movable) == 0:
        return 0.0
    start, marks, crowding = pos.copy(), np.full(len(weights), -1), 0.0
    for i in range(len(pos)):
        crowding += _claim(i, 1, marks, 0, pos, rot, rects, *links, crowd)
    mark = 0
    for step in range(moves):
        cool = 1 - step / moves
        heat, reach, press = min(20, size) * cool ** 3 + 1e-4, max(0.1, size / 2 * cool ** 2), 5 + 95 * (1 - cool)
        i = movable[np.random.randint(len(movable))]
        j = movable[np.random.randint(len(movable))]
        kind = np.random.random()
        swap = kind < 0.1 and i != j and freedom[i] == 3 and freedom[j] == 3
        old_i, old_j, turn_i, turn = pos[i].copy(), pos[j].copy(), rot[i], rot[i]
        spot = old_j.copy() if swap else old_i.copy()
        if kind < 0.3 and freedom[i] == 3 and not swap:
            turn = np.random.randint(4)
        elif not swap:
            for axis in range(2):
                if freedom[i] >> axis & 1:
                    spot[axis] = round((spot[axis] + np.random.normal() * reach) * 20) / 20
        if np.abs(spot - start[i]).max() > leash or swap and np.abs(old_i - start[j]).max() > leash:
            continue
        moving = np.array([i, j])[:2 if swap else 1]
        before = _cost(i, pos, rot, sides, rects, *args, press)[0]
        if swap:
            before += _cost(j, pos, rot, sides, rects, *args, press)[0]
        change = 0.0
        for sign in (-1, 1):
            mark += 1
            for k in moving:
                change += _claim(k, sign, marks, mark, pos, rot, rects, *links, crowd)
            if sign < 0:
                pos[i], rot[i] = spot, turn
                if swap:
                    pos[j] = old_i
        after = _cost(i, pos, rot, sides, rects, *args, press)[0] + change
        if swap:
            after += _cost(j, pos, rot, sides, rects, *args, press)[0]
        if after <= before or np.random.random() < np.exp((before - after) / heat):
            crowding += change
            continue
        for sign in (-1, 1):
            mark += 1
            for k in moving:
                _claim(k, sign, marks, mark, pos, rot, rects, *links, crowd)
            if sign < 0:
                pos[i], rot[i] = old_i, turn_i
                if swap:
                    pos[j] = old_j
    total = crowding
    for i in range(len(pos)):
        total += _cost(i, pos, rot, sides, rects, *args, 100.0)[0]
    return total
