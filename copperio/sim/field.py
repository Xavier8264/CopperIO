"""Shared by the copper and heat benches: cells, the layer stack, linear solves and pictures."""
import re
import struct
import zlib

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu

from ..raster import Grid

FINE = 4
FR4_GAP = 1.51


class Cells:
    """The board as square cells, each FINE by FINE raster samples, so copper narrower than a cell keeps its width."""

    def __init__(self, board, size):
        self.size, self.grid = size, Grid(board, size / FINE, 0)
        self.shape = -(-self.grid.height // FINE), -(-self.grid.width // FINE)

    def paint(self, polys):
        mask = np.zeros((self.shape[0] * FINE, self.shape[1] * FINE), bool)
        for poly in polys:
            rows, columns, part = self.grid.window(poly)
            mask[rows, columns] |= part
        return mask

    def under(self, poly, mask=True):
        """Flat numbers of the cells a polygon covers where the mask is painted, and the share it covers."""
        rows, columns, part = self.grid.window(poly)
        ys, xs = np.nonzero(part & (mask if mask is True else mask[rows, columns]))
        found, count = np.unique((ys + rows.start) // FINE * self.shape[1] + (xs + columns.start) // FINE, return_counts=True)
        return found, count / FINE ** 2

    def at(self, x, y):
        """Row and column of the cell at a KiCad position in mm, not always on the board."""
        return tuple(np.floor((np.asarray(v) - edge) / self.size + 0.5 / FINE).astype(int)
                     for v, edge in ((y, self.grid.top), (x, self.grid.left)))

    def centre(self, row, column):
        middle = (FINE - 1) / 2 / FINE
        return self.grid.left + (column + middle) * self.size, self.grid.top + (row + middle) * self.size

    def filled(self, mask):
        """The share of each cell that is painted."""
        return mask.reshape(self.shape[0], FINE, self.shape[1], FINE).mean((1, 3))

    def joined(self, mask):
        """For cells touching along x, then along y (transposed): the share of their width painted centre to centre."""
        half = FINE // 2
        for lanes in (mask, mask.T):
            lanes = lanes.reshape(len(lanes), -1, FINE)
            open_ = lanes[:, :-1, half:].all(2) & lanes[:, 1:, :half].all(2)
            yield open_.reshape(-1, FINE, open_.shape[1]).mean(1)


def stack(project, board):
    """Each copper layer from top to bottom: layer id, copper thickness and the gap to the next layer, in mm."""
    layers = list(board.GetEnabledLayers().CuStack())
    text = project.pcb.read_text(encoding="utf-8")
    start = text.find("(stackup")
    found = re.findall(r'\(layer "[^"]*"\s*\(type "([^"]*)"\)(.*?)(?=\(layer|\(copper_finish|\(dielectric_con)',
                       text[start:text.find("(pad_to_mask", start)], re.S) if start >= 0 else []
    copper, gaps = [], [0]
    for kind, rest in found:
        thickness = sum(map(float, re.findall(r"\(thickness ([\d.]+)", rest)))
        if kind == "copper":
            copper.append(thickness)
            gaps.append(0)
        elif "Mask" not in kind:
            gaps[-1] += thickness
    if len(copper) != len(layers):
        copper = [0.035 if i in (0, len(layers) - 1) else 0.0175 for i in range(len(layers))]
        gaps = [0] + [FR4_GAP / max(len(layers) - 1, 1)] * len(layers)
    return [(layer, copper[i], gaps[i + 1]) for i, layer in enumerate(layers)]


def solve(a, b, conductance, inflow, fixed=None, leak=0):
    """Potentials of a resistor network: conductances join nodes a and b, inflow enters each node, the fixed node is at 0
    and leak is each node's conductance to 0."""
    size = len(inflow)
    entries = np.concatenate([conductance, conductance, -conductance, -conductance])
    matrix = coo_matrix((entries, (np.concatenate([a, b, a, b]), np.concatenate([a, b, b, a]))), (size, size)).tocsc()
    ground = np.zeros(size) + leak
    if fixed is not None:
        ground[fixed] += conductance.max()
    matrix.setdiag(matrix.diagonal() + ground)
    return splu(matrix, permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0, options={"SymmetricMode": True}).solve(inflow)


def neighbours(index):
    """Pairs of touching cells in a (rows, columns) array of node numbers, along x, then along y (transposed)."""
    return (index[:, :-1], index[:, 1:]), (index.T[:, :-1], index.T[:, 1:])


def picture(path, values, scale=4):
    """A PNG of a field from blue (its lowest) through green and yellow to red (its highest); NaN is white."""
    low, high = np.nanmin(values), np.nanmax(values)
    share = np.nan_to_num((values - low) / max(high - low, 1e-12))
    stops = np.array([[48, 18, 160], [30, 140, 220], [60, 190, 90], [250, 215, 60], [215, 40, 30]])
    pixels = np.stack([np.interp(share, np.linspace(0, 1, 5), stops[:, c]) for c in range(3)], -1)
    pixels[np.isnan(values)] = 255
    pixels = pixels.astype(np.uint8).repeat(scale, 0).repeat(scale, 1)
    rows = np.pad(pixels.reshape(len(pixels), -1), ((0, 0), (1, 0))).tobytes()
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", pixels.shape[1], len(pixels), 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))
