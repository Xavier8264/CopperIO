"""The copper bench: voltage lost and heat made in the routed copper."""
import math

import numpy as np
import pcbnew
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from ..kicad import MM, finding, is_ground, origin, polygons
from .circuit import Circuit
from .electrical import last, rails, round3
from .field import neighbours, raster, solve, stack

RESISTIVITY = 1.72e-5 * (1 + 0.00393 * 20)
PLATING = 0.02
CELLS = 150_000
FINE = 4
SHORT = 1e6
MIN_AMPS = 0.01
CONTACT = 0.3


def trace_rise(amps, area, outer):
    """Temperature rise of a conductor by the IPC-2221 curve fit; area in mm2."""
    return (amps / ((0.048 if outer else 0.024) * (area * 1550) ** 0.725)) ** (1 / 0.44)


def area_for(amps, rise, outer):
    return (amps / ((0.048 if outer else 0.024) * rise ** 0.44)) ** (1 / 0.725) / 1550


def contours(poly):
    return [[(x / MM, y / MM) for x, y in chain] for chain in polygons(poly)]


def arc_points(arc):
    """Points along an arc track, every 10 degrees or less."""
    centre, radius = arc.GetCenter(), arc.GetStart() - arc.GetCenter()
    turn = arc.GetAngle().AsRadians()
    count = math.ceil(abs(turn) / 0.175)
    spokes = [complex(radius.x, radius.y) * complex(math.cos(turn * i / count), math.sin(turn * i / count))
              for i in range(1, count)]
    return [centre + pcbnew.VECTOR2I(round(z.real), round(z.imag)) for z in spokes]


class Net:
    """One net as a resistor network at 40 C: tracks and vias are wires, pours a grid, pads solid contacts."""

    def __init__(self, board, name, layers):
        self.size, self.points = 0, {}
        self.shorts, self.wires, self.sheets = [], [], []
        items = [t for t in board.GetTracks() if t.GetNetname() == name]
        vias = [t for t in items if t.Type() == pcbnew.PCB_VIA_T]
        self.pads = [(p.GetParentFootprint().GetReference(), p, self.nodes(1)) for p in board.GetPads()
                     if p.GetNetname() == name]
        for depth, (layer, copper, _) in enumerate(layers):
            pads = [(p, node) for _, p, node in self.pads if p.IsOnLayer(layer)]
            self.trace(depth, copper, [t for t in items if t.Type() != pcbnew.PCB_VIA_T and t.GetLayer() == layer],
                       [v.GetPosition() for v in vias if v.IsOnLayer(layer)], pads)
            self.pour(depth, copper, pads, [
                fill for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname() == name and z.IsOnLayer(layer)
                and (fill := z.GetFilledPolysList(layer)).OutlineCount()], layer)
        for via in vias:
            at, drill = via.GetPosition(), via.GetDrillValue() / MM
            ends = [(depth, self.points[depth, at.x, at.y]) for depth in range(len(layers))
                    if (depth, at.x, at.y) in self.points]
            for (top, a), (bottom, b) in zip(ends, ends[1:]):
                self.wire(a, b, sum(copper + gap for _, copper, gap in layers[top:bottom]),
                          math.pi * (drill + PLATING) * PLATING, "via", drill, top, at)

    def nodes(self, count):
        self.size += count
        return self.size - count

    def point(self, depth, at):
        key = depth, at.x, at.y
        if key not in self.points:
            self.points[key] = self.nodes(1)
        return self.points[key]

    def wire(self, a, b, length, area, kind, width, depth, at):
        self.wires.append((a, b, area / RESISTIVITY / max(length, 1e-4), {
            "kind": kind, "width": width, "area": area, "depth": depth, "x": at.x / MM, "y": at.y / MM}))

    def trace(self, depth, copper, tracks, vias, pads):
        """Tracks, split wherever another track's end, a via or a pad's centre touches them."""
        runs = []
        for track in tracks:
            corners = [track.GetStart(), track.GetEnd()]
            if track.Type() == pcbnew.PCB_ARC_T:
                corners[1:1] = arc_points(track)
            runs += [(a, b, track.GetWidth() / MM) for a, b in zip(corners, corners[1:])]
        spots = [*(end for run in runs for end in run[:2]), *vias, *(pad.GetPosition() for pad, _ in pads)]
        spots = list({(p.x, p.y): p for p in spots}.values())
        places = np.array([(p.x, p.y) for p in spots], float).reshape(-1, 2) / MM
        for a, b, width in runs:
            start, along = np.array([a.x, a.y]) / MM, np.array([b.x - a.x, b.y - a.y]) / MM
            length = math.hypot(*along)
            if not length:
                continue
            share = np.clip((places - start) @ along / length ** 2, 0, 1)
            near = np.hypot(*(places - start - share[:, None] * along).T) < width / 2
            on = sorted((share[i], i) for i in np.flatnonzero(near))
            for (t, i), (u, j) in zip(on, on[1:]):
                self.wire(self.point(depth, spots[i]), self.point(depth, spots[j]), (u - t) * length, width * copper,
                          "track", width, depth, spots[i])
        for at in vias:
            self.point(depth, at)
        for (level, x, y), node in self.points.items():
            if level == depth:
                self.shorts += [(node, contact) for pad, contact in pads if pad.HitTest(pcbnew.VECTOR2I(x, y))]

    def pour(self, depth, copper, pads, fills, layer):
        if not fills:
            return
        boxes = [fill.BBox() for fill in fills]
        x0, y0 = min(b.GetLeft() for b in boxes) / MM, min(b.GetTop() for b in boxes) / MM
        x1, y1 = max(b.GetRight() for b in boxes) / MM, max(b.GetBottom() for b in boxes) / MM
        cell = max(0.1, math.sqrt(sum(fill.Area() for fill in fills) / MM ** 2 / CELLS))
        rows, columns = math.ceil((y1 - y0) / cell), math.ceil((x1 - x0) / cell)
        draw = lambda poly: raster(contours(poly), x0, y0, cell / FINE, (rows * FINE, columns * FINE))
        blocks = lambda mask: mask.reshape(rows, FINE, columns, FINE).sum((1, 3))
        fine = np.logical_or.reduce([draw(fill) for fill in fills])
        filled = blocks(fine)
        ys, xs = np.nonzero(filled)
        index = np.full(filled.shape, -1)
        index[ys, xs] = np.arange(len(ys)) + self.nodes(len(ys))
        half = FINE // 2
        for (a, b), lanes in zip(neighbours(index), (fine, fine.T)):
            lanes = lanes.reshape(len(lanes), -1, FINE)
            share = (lanes[:, :-1, half:].all(2) & lanes[:, 1:, :half].all(2)).reshape(-1, FINE, lanes.shape[1] - 1).mean(1)
            share = share if share.shape == a.shape else share.T
            row, column = np.nonzero(share)
            self.sheets.append((a[row, column], b[row, column], share[row, column] * copper / RESISTIVITY,
                                depth, x0 + (column + 0.5) * cell, y0 + (row + 0.5) * cell))
        for pad, contact in pads:
            covered = blocks(draw(pad.GetEffectivePolygon(layer, pcbnew.ERROR_INSIDE)) & fine)
            if covered.any():
                self.shorts += [(node, contact) for node in index[covered >= min(covered.max(), FINE * half)]]
        for (level, x, y), node in self.points.items():
            row, column = int((y / MM - y0) // cell), int((x / MM - x0) // cell)
            if level == depth and 0 <= row < rows and 0 <= column < columns and filled[row, column] >= FINE * half:
                near = np.hypot(xs - (x / MM - x0) / cell + 0.5, ys - (y / MM - y0) / cell + 0.5) < CONTACT / cell
                self.shorts += [(node, touched) for touched in {index[row, column], *index[ys[near], xs[near]]}]

    def solve(self, amps):
        """amps: the current into each part from this net. Voltages are relative to the part that carries the most."""
        wires = [np.array(column) for column in list(zip(*self.wires))[:3]] or [np.zeros(0)] * 3
        shorts = [np.array(column) for column in zip(*self.shorts)] or [np.zeros(0)] * 2
        a, b, conductance = (np.concatenate(column) for column in zip(
            wires, [*shorts, np.full(len(self.shorts), SHORT)], *(sheet[:3] for sheet in self.sheets)))
        a, b = a.astype(int), b.astype(int)
        source = max(amps, key=lambda ref: abs(amps[ref]))
        contacts = {ref: [node for owner, _, node in self.pads if owner == ref] for ref in amps}
        inflow = np.zeros(self.size)
        for ref, nodes in contacts.items():
            inflow[nodes] -= amps[ref] / max(len(nodes), 1)
        _, island = connected_components(coo_matrix((conductance, (a, b)), (self.size, self.size)), False)
        keep = island == np.bincount(island[contacts[source]]).argmax()
        self.cut_off = sorted({ref for ref, nodes in contacts.items() if not keep[nodes].any()})
        joined, order = keep[a], np.cumsum(keep) - 1
        anchor = next(node for node in contacts[source] if keep[node])
        self.volts = np.full(self.size, np.nan)
        self.volts[keep] = solve(order[a[joined]], order[b[joined]], conductance[joined], inflow[keep], order[anchor])
        self.volts -= np.nanmean(self.volts[contacts[source]])
        self.drops = {ref: float(np.nanmax(abs(self.volts[nodes]))) for ref, nodes in contacts.items() if keep[nodes].any()}
        self.runs = [run | {"amps": abs(volts * g), "watts": volts ** 2 * g} for a, b, g, run in self.wires
                     if (volts := self.volts[a] - self.volts[b]) == volts]
        return self

    def heat(self):
        """Watts made in the copper, as arrays of layer depth, x and y in mm, and watts."""
        parts = [np.array([(r["depth"], r["x"], r["y"], r["watts"]) for r in self.runs]).reshape(-1, 4).T]
        for a, b, conductance, depth, x, y in self.sheets:
            watts = np.nan_to_num((self.volts[a] - self.volts[b]) ** 2 * conductance)
            parts.append(np.array([np.full(len(x), depth), x, y, watts]))
        return np.concatenate(parts, 1)


def routed(project, load, changes, nets=None):
    """The solved circuit and the copper of every net that carries current, or of the nets named."""
    circuit = Circuit(project, load, changes)
    op, = circuit.run("op")
    board = circuit.project.load()
    layers = stack(circuit.project, board)
    on_board = {p.GetNetname(): None for p in board.GetPads()}
    solved = {}
    for net in nets or circuit.nets:
        amps = {ref: float(value[-1]) for (ref, n), value in op.amps.items() if n == net and abs(value[-1]) > 1e-6}
        if net in on_board and amps and (nets or max(map(abs, amps.values())) > MIN_AMPS):
            solved[net] = Net(board, net, layers).solve(amps)
            solved[net].amps = sum(a for a in amps.values() if a > 0)
    return circuit, op, board, layers, solved


def simulate_copper(project: str, load: str = "typical", nets: list[str] | None = None, max_rise: float = 20,
                    changes: dict | None = None) -> dict:
    """Voltage lost, current and temperature rise in the routed copper, from the currents the circuit bench finds.
    Covers every net above 10 mA, or the nets named, with their tracks, vias, pours and thermal spokes. A rail fails when
    its drop takes a part below the plan. max_rise is how much warmer than the board a track or via may run, in C, by
    IPC-2221. Fill the zones first. missing, load and changes work as in simulate_circuit; state loads for real numbers."""
    circuit, op, board, layers, solved = routed(project, load, changes, nets)
    plans, faults, report = rails(circuit), [], {}
    left, top = (v / MM for v in origin(board))
    for name, net in solved.items():
        plan = plans.get(name)
        allowed = 0.03 * abs(sum(plan) / 2) if plan else 0.1
        ref, drop = max(net.drops.items(), key=lambda item: item[1])
        report[name] = {"amps": round3(net.amps), "drop_mv": round3(drop * 1e3), "at": ref}
        if net.cut_off:
            faults.append(finding("error", "current_unrouted", f"{name} has no copper path to {', '.join(net.cut_off)}",
                                  net.cut_off, [name], fix="Finish routing the net and refill its zones."))
        reaches = abs(last(op, name)) - drop
        if drop > allowed or plan and not is_ground(name) and reaches < min(map(abs, plan)) <= abs(last(op, name)):
            low = plan and reaches < min(map(abs, plan))
            faults.append(finding("error" if low else "warning", "voltage_drop", f"{name} loses {drop * 1e3:.3g} mV on the way "
                                  f"to {ref}" + (f", leaving {reaches:.3g} V" if plan else ""), [ref], [name],
                                  fix="Widen or shorten the path, add vias where it changes layer, or pour the net."))
        worst = {}
        for run in net.runs:
            outer = run["kind"] == "track" and run["depth"] in (0, len(layers) - 1)
            run["rise"] = trace_rise(run["amps"], run["area"], outer)
            if run["rise"] > worst.get(run["kind"], {"rise": 0})["rise"]:
                worst[run["kind"]] = run | {"outer": outer}
        for kind, run in worst.items():
            at, layer = (run["x"] - left, run["y"] - top), board.GetLayerName(layers[run["depth"]][0])
            report[name][f"hottest_{kind}"] = {"amps": round3(run["amps"]), "rise_c": round3(run["rise"]),
                                               "width_mm" if kind == "track" else "drill_mm": round3(run["width"]),
                                               "at": [round(v, 2) for v in at], "layer": layer}
            if run["rise"] > max_rise:
                times = area_for(run["amps"], max_rise, run["outer"]) / run["area"]
                faults.append(finding("error" if run["rise"] > 2 * max_rise else "warning", f"{kind}_overcurrent",
                                      f"A {run['width']:.3g} mm {kind} on {name} carries {run['amps']:.3g} A and runs "
                                      f"{run['rise']:.0f} C hotter", nets=[name], at=at, layer=layer,
                                      fix=f"Widen it to {math.ceil(times * run['width'] * 20) / 20} mm or pour the net."
                                      if kind == "track" else f"Use {math.ceil(times)} vias side by side."))
    return {"nets": report, "findings": faults, "missing": circuit.missing()}
