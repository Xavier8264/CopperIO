"""Shared by the copper and heat benches: rasters, the layer stack, linear solves and pictures."""
import re
import struct
import zlib

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu

FR4_GAP = 1.51


def raster(contours, x0, y0, step, shape):
    """Even-odd fill of contours (points in mm), sampled at the centres of shape's cells."""
    rows, columns = [], []
    for points in contours:
        a = np.asarray(points, float)
        b = np.roll(a, -1, 0)
        low, high = np.where((a[:, 1] < b[:, 1])[:, None], a, b), np.where((a[:, 1] < b[:, 1])[:, None], b, a)
        first, last = (np.clip(np.ceil((end[:, 1] - y0) / step - 0.5), 0, shape[0]).astype(int) for end in (low, high))
        count = last - first
        edge = np.repeat(np.arange(len(a)), count)
        row = np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count) + first[edge]
        rise = (y0 + (row + 0.5) * step - low[edge, 1]) / (high[edge, 1] - low[edge, 1])
        x = low[edge, 0] + rise * (high[edge, 0] - low[edge, 0])
        rows.append(row)
        columns.append(np.clip(np.ceil((x - x0) / step - 0.5), 0, shape[1]).astype(int))
    toggles = np.zeros((shape[0], shape[1] + 1), np.int32)
    np.add.at(toggles, (np.concatenate(rows), np.concatenate(columns)), 1)
    return np.cumsum(toggles, 1)[:, :-1] % 2 == 1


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
    """Pairs of touching cells in a (rows, columns) array of node numbers, along x then along y."""
    return (index[:, :-1], index[:, 1:]), (index[:-1], index[1:])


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
