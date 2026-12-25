"""Triangle meshes: pictures and wall thickness."""
import struct
import zlib

import numpy as np
from numba import njit

BACKGROUND = 245


def triangles(shape, tolerance=0.1):
    vertices, faces = shape.tessellate(tolerance, 0.4)
    return np.array([(v.X, v.Y, v.Z) for v in vertices], float)[np.array(faces, int).reshape(-1, 3)]


@njit(cache=True)
def _raster(tris, clip, shade, color, cut, depth, image):
    height, width = depth.shape
    for n in range(len(tris)):
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = tris[n]
        area = (bx - ax) * (cy - ay) - (cx - ax) * (by - ay)
        if abs(area) < 1e-9:
            continue
        for y in range(max(0, int(min(ay, by, cy))), min(height, int(max(ay, by, cy)) + 2)):
            for x in range(max(0, int(min(ax, bx, cx))), min(width, int(max(ax, bx, cx)) + 2)):
                v = ((x - ax) * (cy - ay) - (cx - ax) * (y - ay)) / area
                w = ((bx - ax) * (y - ay) - (x - ax) * (by - ay)) / area
                if v < 0 or w < 0 or v + w > 1:
                    continue
                z = az + v * (bz - az) + w * (cz - az)
                kept = clip[n, 0] + v * (clip[n, 1] - clip[n, 0]) + w * (clip[n, 2] - clip[n, 0]) <= cut
                if kept and z > depth[y, x]:
                    depth[y, x] = z
                    for k in range(3):
                        image[y, x, k] = color[n, k] * shade[n]


def picture(meshes, path, azimuth, elevation, section=None, size=1100):
    """meshes: [(triangles, rgb 0-1)]; section: (axis, position, sign) hides everything past it."""
    tris = np.concatenate([m for m, _ in meshes])
    color = np.concatenate([np.tile(np.array(c, float), (len(m), 1)) for m, c in meshes])
    a, e = np.radians((azimuth, elevation))
    right = np.array([-np.sin(a), np.cos(a), 0])
    toward = np.array([np.cos(a) * np.cos(e), np.sin(a) * np.cos(e), np.sin(e)])
    up = np.cross(toward, right)
    normal = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    normal /= np.maximum(np.linalg.norm(normal, axis=1), 1e-12)[:, None]
    back = normal @ toward < 0
    shade = np.clip(0.35 + 0.65 * np.abs(normal @ (toward + 0.5 * up - 0.3 * right)), 0, 1)
    if section:
        color[back] = color[back] * 0.5 + np.array([0.45, 0.2, 0.1])
        shade[back] = 0.9
    view = np.stack([tris @ right, -(tris @ up), tris @ toward], axis=-1)
    low, high = view[..., :2].min((0, 1)), view[..., :2].max((0, 1))
    scale = size * 0.94 / (high - low).max()
    shape = np.ceil((high - low) * scale + size * 0.06).astype(int)
    view[..., :2] = (view[..., :2] - low) * scale + size * 0.03
    depth = np.full((shape[1], shape[0]), -np.inf)
    image = np.full((shape[1], shape[0], 3), BACKGROUND / 255)
    axis, cut, sign = section or (0, np.inf, 1)
    _raster(view, tris[..., axis] * sign, shade, color, cut * sign, depth, image)
    solid = np.where(np.isfinite(depth), depth, view[..., 2].min() - 5)
    step = np.zeros_like(depth, bool)
    step[1:] |= np.abs(np.diff(solid, axis=0)) > 1
    step[:, 1:] |= np.abs(np.diff(solid, axis=1)) > 1
    image[step] *= 0.35
    rows = np.pad((image * 255).astype(np.uint8).reshape(shape[1], -1), ((0, 0), (1, 0))).tobytes()
    chunks = ((b"IHDR", struct.pack(">2I5B", shape[0], shape[1], 8, 2, 0, 0, 0)), (b"IDAT", zlib.compress(rows)),
              (b"IEND", b""))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d)) for k, d in chunks))
    return path


@njit(cache=True)
def _thickness(tris, normals, widths, narrowest):
    best, where = np.inf, 0
    for i in range(len(tris)):
        if widths[i] < narrowest:
            continue
        origin = (tris[i, 0] + tris[i, 1] + tris[i, 2]) / 3
        ray, nearest = -normals[i], np.inf
        facing = False
        for j in range(len(tris)):
            slope = normals[j] @ ray
            if abs(slope) < 1e-6 or i == j:
                continue
            t = normals[j] @ (tris[j, 0] - origin) / slope
            if t < 1e-3 or t >= nearest:
                continue
            hit, inside = origin + t * ray, True
            for k in range(3):
                edge, spoke = tris[j, (k + 1) % 3] - tris[j, k], hit - tris[j, k]
                if np.cross(edge, spoke) @ normals[j] < -1e-9:
                    inside = False
                    break
            if inside:
                nearest, facing = t, slope > 0.9
        if facing and nearest < best:
            best, where = nearest, i
    return best, where


def thinnest(tris, narrowest=0.45):
    """(mm, point) of the thinnest wall between opposite faces, passing over details narrower than narrowest."""
    cross = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    length = np.maximum(np.linalg.norm(cross, axis=1), 1e-12)
    longest = np.linalg.norm(np.roll(tris, -1, axis=1) - tris, axis=2).max(1)
    best, where = _thickness(tris, cross / length[:, None], length / longest, narrowest)
    return best, tris[where].mean(0)
