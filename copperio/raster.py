"""Shapes on a grid whose origin is the outline's top-left corner."""
import numpy as np
from numba import njit

from .kicad import MM, frame, origin, polygons


@njit(cache=True)
def _fill(xs, ys, starts, height, width):
    """Even-odd scanline fill at cell centres; coordinates are in cells."""
    mask = np.zeros((height, width), np.bool_)
    for c in range(len(starts) - 1):
        first, last = starts[c], starts[c + 1]
        for i in range(first, last):
            j = i + 1 if i + 1 < last else first
            x0, y0, x1, y1 = xs[i], ys[i], xs[j], ys[j]
            if y0 == y1:
                continue
            for row in range(max(0, int(np.ceil(min(y0, y1)))), min(height, int(np.ceil(max(y0, y1))))):
                column = max(0, int(np.ceil(x0 + (row - y0) * (x1 - x0) / (y1 - y0))))
                if column < width:
                    mask[row, column] ^= True
    for row in range(height):
        inside = False
        for column in range(width):
            inside ^= mask[row, column]
            mask[row, column] = inside
    return mask


class Grid:
    def __init__(self, board, pitch, margin=1.0):
        box = frame(board)
        self.pitch, self.margin = pitch, margin
        self.left, self.top = (v / MM - margin for v in origin(board))
        self.width = int((box.GetWidth() / MM + 2 * margin) / pitch) + 1
        self.height = int((box.GetHeight() / MM + 2 * margin) / pitch) + 1

    def cell(self, spot):
        """Column and row of a KiCad position, as floats."""
        return (spot[0] / MM - self.left) / self.pitch, (spot[1] / MM - self.top) / self.pitch

    def spot(self, column, row):
        return round((self.left + column * self.pitch) * MM), round((self.top + row * self.pitch) * MM)

    def window(self, poly):
        """The filled part of a polygon set as (row slice, column slice, mask)."""
        chains = [np.array(c, float) for c in polygons(poly) if len(c) > 2]
        if not chains:
            return slice(0, 0), slice(0, 0), np.zeros((0, 0), bool)
        points = np.vstack(chains) / MM
        xs, ys = (points[:, 0] - self.left) / self.pitch, (points[:, 1] - self.top) / self.pitch
        x0, x1 = (int(np.clip(v, 0, self.width)) for v in (xs.min(), xs.max() + 2))
        y0, y1 = (int(np.clip(v, 0, self.height)) for v in (ys.min(), ys.max() + 2))
        starts = np.cumsum([0] + [len(c) for c in chains])
        return slice(y0, y1), slice(x0, x1), _fill(xs - x0, ys - y0, starts, y1 - y0, x1 - x0)
