"""The heat bench: how warm the board and each part get in still or moving air."""
import math
from pathlib import Path

import numpy as np

from ..kicad import MM, finding, outline, pcbnew
from .copper import PLATING, routed
from .electrical import round3
from .field import Cells, neighbours, picture, solve

COPPER, FR4_ALONG, FR4_THROUGH = 0.385, 0.81e-3, 0.29e-3
EMISSIVITY, STEFAN = 0.9, 5.67e-14
CELLS = 100_000


def film(rise, air, length, facing, flow=0):
    """Heat shed by a horizontal face in W/mm2/C: natural or forced convection, and radiation. Length in mm."""
    rise = np.maximum(rise, 0.1)
    natural = (1.32 if facing == "up" else 0.59) * (rise / (length / 1e3)) ** 0.25
    surface, room = rise + air + 273.15, air + 273.15
    radiated = EMISSIVITY * STEFAN * (surface ** 2 + room ** 2) * (surface + room)
    return np.maximum(natural, 3.9 * math.sqrt(flow / (length / 1e3))) * 1e-6 + radiated


def inside_case(watts, air, size):
    """Air temperature in a closed case: the heat crosses a film of air inside its walls and another outside."""
    w, d, h = size
    area, rise = 2 * (w * d + w * h + d * h), 1.0
    for _ in range(30):
        rise = watts / area / film(rise, air, max(size), "down")
    return air + 2 * rise


def temperatures(board, layers, sources, air, flow=0):
    """Rise above the air of every cell in every layer. sources: arrays of layer depth, x, y in mm and watts."""
    shape = outline(board)
    area = shape.Area() / MM ** 2
    cells = Cells(board, max(0.4, math.sqrt(area * len(layers) / CELLS)))
    solid = cells.filled(cells.paint([shape])) >= 0.5
    count, plane = int(solid.sum()), cells.size ** 2
    index = np.full(solid.shape, -1)
    index[solid] = np.arange(count)
    links = []
    for depth, (layer, copper, gap) in enumerate(layers):
        paint = pcbnew.SHAPE_POLY_SET()
        board.ConvertBrdLayerToPolygonalContours(layer, paint)
        paint.Simplify()
        above = layers[depth - 1][2] if depth else 0
        for (a, b), share in zip(neighbours(index), cells.joined(cells.paint([paint]))):
            on = (a >= 0) & (b >= 0)
            links.append((a[on] + depth * count, b[on] + depth * count,
                          share[on] * copper * COPPER + (above + gap) / 2 * FR4_ALONG))
        if depth + 1 < len(layers):
            through = np.full(solid.shape, plane * FR4_THROUGH / gap)
            holes = [(v.GetPosition(), v.GetDrillValue()) for v in board.GetTracks() if v.Type() == pcbnew.PCB_VIA_T
                     and v.IsOnLayer(layer) and v.IsOnLayer(layers[depth + 1][0])]
            holes += [(p.GetPosition(), p.GetDrillSize().x) for p in board.GetPads()
                      if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]
            for at, drill in holes:
                row, column = np.clip(cells.at(at.x / MM, at.y / MM), 0, np.array(solid.shape) - 1)
                through[row, column] += COPPER * math.pi * (drill / MM + PLATING) * PLATING / gap
            links.append((index[solid] + depth * count, index[solid] + (depth + 1) * count, through[solid]))
    a, b, conductance = map(np.concatenate, zip(*links))

    depth, x, y, watts = sources
    row, column = cells.at(x, y)
    inside = (row >= 0) & (row < solid.shape[0]) & (column >= 0) & (column < solid.shape[1])
    spot = np.where(inside, index[np.clip(row, 0, solid.shape[0] - 1), np.clip(column, 0, solid.shape[1] - 1)], -1)
    if watts[spot < 0].sum() > 0.01 * watts.sum():
        raise ValueError("Heat is made outside the board outline; move the parts onto the board")
    inflow = np.bincount(spot[spot >= 0] + depth[spot >= 0].astype(int) * count, watts[spot >= 0], count * len(layers))

    rise, faces = np.full(count * len(layers), 10.0), (slice(0, count), slice(-count, None))
    for _ in range(12):
        leak = np.zeros_like(rise)
        for face, facing in zip(faces, ("up", "down")):
            leak[face] += plane * film(rise[face], air, math.sqrt(area), facing, flow)
        previous, rise = rise, solve(a, b, conductance, inflow, leak=leak)
        if abs(rise - previous).max() < 0.05:
            break
    maps = np.full((len(layers), *solid.shape), np.nan)
    maps[:, solid] = rise.reshape(len(layers), count)
    return cells, maps


def contacts(board, layers, step=0.25):
    """Where each part's heat enters: rows of layer depth, x, y in mm and the share there, by pad area."""
    order, found = [layer for layer, *_ in layers], {}
    for footprint in board.GetFootprints():
        rows = []
        for pad in footprint.Pads():
            depth = next((d for d, layer in enumerate(order) if pad.IsOnLayer(layer)), None)
            if depth is None:
                continue
            width, height = pad.GetSize().x / MM, pad.GetSize().y / MM
            across, down = (max(1, round(v / step)) for v in (width, height))
            turn = pad.GetOrientation().AsRadians()
            for i, j in np.ndindex(across, down):
                x, y = width * ((i + 0.5) / across - 0.5), height * ((j + 0.5) / down - 0.5)
                rows.append((depth, pad.GetPosition().x / MM + x * math.cos(turn) + y * math.sin(turn),
                             pad.GetPosition().y / MM - x * math.sin(turn) + y * math.cos(turn),
                             width * height / across / down))
        if rows:
            found[footprint.GetReference()] = spots = np.array(rows).T
            spots[3] /= spots[3].sum()
    return found


def simulate_heat(project: str, load: str = "typical", max_c: float = 85, picture_only: bool = False,
                  changes: dict | None = None) -> dict | Path:
    """How warm the board and each part get, from the power the circuit bench finds and the current in the copper.
    The board lies flat and sheds heat from both faces by convection and radiation; nothing leaves through a part's top,
    so real parts run a little cooler. board_c is the board under a part. junction_c needs parts.REF.theta_jb, the
    datasheet's junction-to-board resistance in C/W. parts.REF.watts is the heat a part keeps when the rest leaves the board,
    as with a motor driver (its losses) or a connector (0). The spec's air sets the surroundings: {"c": 25, "flow_m_s": 0,
    "case_mm": [w, d, h]} where case_mm is a closed case. max_c is the warmest the board may get and parts.REF.max_c a
    junction, 125 unless stated. The map is saved to output/heat.png, hottest layer at each point; picture_only returns
    it. missing, load and changes work as in simulate_circuit."""
    circuit, op, board, layers, nets = routed(project, load, changes)
    supplies, spots = {ref for ref, _ in circuit.sources}, contacts(board, layers)
    watts = {ref: float(w[-1]) if (kept := circuit.stat(ref, "watts")) is None else kept for ref, w in op.watts.items()
             if ref in spots and ref not in supplies and w[-1] > 1e-6}
    warm = [np.vstack([spots[ref][:3], spots[ref][3] * heat]) for ref, heat in watts.items()]
    sources = np.concatenate([np.zeros((4, 0)), *warm, *(net.heat() for net in nets.values())], 1)
    surroundings = circuit.spec.get("air", {})
    air, total = surroundings["c"] if "c" in surroundings else circuit.assume("air.c", 25), sources[3].sum()
    if "case_mm" in surroundings:
        air = inside_case(total, air, surroundings["case_mm"])
    cells, maps = temperatures(board, layers, sources, air, surroundings.get("flow_m_s", 0))
    maps += air
    parts, faults = [], []
    for ref, heat in watts.items():
        row, column = cells.at(*spots[ref][1:3])
        under = float(np.nanmax(maps[spots[ref][0].astype(int), row, column]))
        entry = {"part": ref, "watts": round3(heat), "board_c": round(under, 1)}
        theta = circuit.stat(ref, "theta_jb", None, f"What is the junction-to-board thermal resistance of {ref} "
                             f"({circuit.parts[ref]['value']}), in C/W?" if heat > 0.1 else None)
        if theta is not None:
            entry["junction_c"] = round(under + theta * heat, 1)
            limit = circuit.stat(ref, "max_c", 125)
            if entry["junction_c"] > limit:
                faults.append(finding("error", "part_too_hot",
                                      f"{ref} reaches {entry['junction_c']} C inside, limit {limit} C", [ref],
                                      fix="Lower its losses, or give it more copper and vias under its thermal pad."))
        parts.append(entry)
    hottest = np.unravel_index(np.nanargmax(maps), maps.shape)
    if maps[hottest] > max_c:
        x, y = cells.centre(*hottest[1:])
        near = [max(parts, key=lambda p: p["board_c"])["part"]] if parts else []
        faults.append(finding("warning", "board_too_hot", f"The board reaches {maps[hottest]:.0f} C, limit {max_c:.0f} C",
                              near, at=(x - cells.grid.left, y - cells.grid.top),
                              layer=board.GetLayerName(layers[hottest[0]][0]),
                              fix="Spread the heat with wider pours and vias, or lower the losses there."))
    circuit.project.out.mkdir(parents=True, exist_ok=True)
    path = circuit.project.out / "heat.png"
    picture(path, maps.max(0))
    if picture_only:
        return path
    return {"air_c": round(air, 1), "watts": round3(total), "watts_in_copper": round3(total - sum(watts.values())),
            "hottest_board_c": round(float(maps[hottest]), 1), "coolest_board_c": round(float(np.nanmin(maps)), 1),
            "parts": sorted(parts, key=lambda p: -p.get("junction_c", p["board_c"]))[:15],
            "map": str(path)} | circuit.verdict(faults)
