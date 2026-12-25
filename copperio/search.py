"""Shortest-path search over the routing grid."""
import heapq

import numpy as np
from numba import njit

DX = np.array([1, 1, 0, -1, -1, -1, 0, 1])
DY = np.array([0, 1, 1, 1, 0, -1, -1, -1])


@njit(cache=True)
def stamp(count, x0, y0, x1, y1, radius, value):
    """Set every cell within radius of a segment; all in cells."""
    height, width = count.shape
    dx, dy = x1 - x0, y1 - y0
    length = dx * dx + dy * dy
    limit = radius * radius
    for row in range(max(0, int(min(y0, y1) - radius)), min(height, int(max(y0, y1) + radius) + 2)):
        for column in range(max(0, int(min(x0, x1) - radius)), min(width, int(max(x0, x1) + radius) + 2)):
            t = 0.0 if length == 0 else min(1.0, max(0.0, ((column - x0) * dx + (row - y0) * dy) / length))
            if (column - x0 - t * dx) ** 2 + (row - y0 - t * dy) ** 2 < limit:
                count[row, column] = value


@njit(cache=True)
def search(net, wide, neck, via, near, used, neck_used, used_via, history, sources, targets, to_via, usable, press, via_cost,
           detour, g, came, touched):
    """A* from any source cell to any target cell, or to any spot for a via when to_via is set.
    wide, neck and via hold, per cell, 0 when free, a net when only that net may enter, or -1.
    Returns the path as flat indices and the number of cells to undo in g and came."""
    layers, height, width = wide.shape
    plane = height * width
    heap = [(0.0, 0)]
    heap.pop()
    x0 = y0 = 1 << 30
    x1 = y1 = -1
    if not to_via:
        for cell in np.flatnonzero(targets):
            y, x = divmod(cell % plane, width)
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
    goal, marked = -1, 0
    w, n, u, slim = wide.ravel(), neck.ravel(), used.ravel(), neck_used.ravel()
    close, h, target = near.ravel(), history.ravel(), targets.ravel()
    v, uv = via.ravel(), used_via.ravel()

    def ahead(cell):
        if to_via:
            return 0.0
        y, x = divmod(cell % plane, width)
        ax, ay = max(x0 - x, 0, x - x1), max(y0 - y, 0, y - y1)
        return max(ax, ay) + 0.41421 * min(ax, ay)

    for cell in sources:
        if g[cell] > 0:
            g[cell] = 0
            came[cell] = -1
            touched[marked] = cell
            marked += 1
            heapq.heappush(heap, (ahead(cell), cell))
    while heap:
        estimate, cell = heapq.heappop(heap)
        cost = g[cell]
        if estimate > cost + ahead(cell) + 1e-3:
            continue
        layer, flat = divmod(cell, plane)
        y, x = divmod(flat, width)
        open_via = v[flat] == 0 or v[flat] == net
        if to_via and open_via and uv[flat] == 0 or not to_via and target[cell]:
            goal = cell
            break
        parent = came[cell]
        px = py = 0
        if parent >= 0 and parent // plane == layer:
            py, px = divmod(parent % plane, width)
            px, py = x - px, y - py
        for k in range(8):
            nx, ny = x + DX[k], y + DY[k]
            if not (0 <= nx < width and 0 <= ny < height):
                continue
            step = cell + DX[k] + DY[k] * width
            if w[step] != 0 and w[step] != net and not (close[step] and (n[step] == 0 or n[step] == net)):
                continue
            crowd = min(u[step], slim[step]) if close[step] else u[step]
            if press < 0 and crowd:
                continue
            price = 1.41421 if DX[k] and DY[k] else 1.0
            fresh = cost + price * (detour[layer] + h[step] + abs(press) * crowd)
            if (px or py) and (px != DX[k] or py != DY[k]):
                fresh += 0.7 if px * DX[k] + py * DY[k] > 0 else 4.0
            if fresh < g[step] - 1e-4:
                if g[step] == np.inf:
                    touched[marked] = step
                    marked += 1
                g[step], came[step] = fresh, cell
                heapq.heappush(heap, (fresh + ahead(step), step))
        if not to_via and open_via and not (press < 0 and uv[flat]):
            for other in range(layers):
                step = other * plane + flat
                if other == layer or not usable[other] or (w[step] != 0 and w[step] != net and not (
                        close[step] and (n[step] == 0 or n[step] == net))):
                    continue
                fresh = cost + via_cost + abs(press) * 3 * uv[flat]
                if fresh < g[step] - 1e-4:
                    if g[step] == np.inf:
                        touched[marked] = step
                        marked += 1
                    g[step], came[step] = fresh, cell
                    heapq.heappush(heap, (fresh + ahead(step), step))
    path = [goal]
    while path[-1] >= 0 and came[path[-1]] >= 0:
        path.append(came[path[-1]])
    return np.array(path[::-1] if goal >= 0 else [0][:0], np.int64), marked
