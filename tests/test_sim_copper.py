import json
import math

import pytest

from copperio.kicad import MM, fill_zones, pcbnew
from copperio.sim import copper

RHO = copper.RESISTIVITY


class Board:
    """A two-layer board with pads as one-pad footprints: J1.1 feeds 'P', U2.1 draws from it, both share GND."""

    def __init__(self, folder, width=60, height=40):
        self.path, self.board, self.nets = folder / "b.kicad_pcb", pcbnew.BOARD(), {}
        edge = pcbnew.PCB_SHAPE(self.board, pcbnew.SHAPE_T_RECT)
        edge.SetStart(pcbnew.VECTOR2I(0, 0))
        edge.SetEnd(pcbnew.VECTOR2I_MM(width, height))
        edge.SetLayer(pcbnew.Edge_Cuts)
        self.board.Add(edge)
        self.folder = folder

    def net(self, name):
        if name not in self.nets:
            self.nets[name] = pcbnew.NETINFO_ITEM(self.board, name)
            self.board.Add(self.nets[name])
        return self.nets[name]

    def part(self, ref, *pads):
        """pads: (net, x, y, width, height)"""
        shape = pcbnew.FOOTPRINT(self.board)
        shape.SetReference(ref)
        shape.SetPosition(pcbnew.VECTOR2I_MM(*map(float, pads[0][1:3])))
        self.board.Add(shape)
        for number, (net, x, y, w, h) in enumerate(pads, 1):
            pad = pcbnew.PAD(shape)
            pad.SetNumber(str(number))
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pcbnew.PAD.SMDMask())
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.VECTOR2I_MM(float(w), float(h)))
            pad.SetPosition(pcbnew.VECTOR2I_MM(float(x), float(y)))
            pad.SetNet(self.net(net))
            shape.Add(pad)

    def track(self, net, width, *points, layer=pcbnew.F_Cu):
        for a, b in zip(points, points[1:]):
            track = pcbnew.PCB_TRACK(self.board)
            track.SetStart(pcbnew.VECTOR2I_MM(*map(float, a)))
            track.SetEnd(pcbnew.VECTOR2I_MM(*map(float, b)))
            track.SetWidth(int(width * MM))
            track.SetLayer(layer)
            track.SetNet(self.net(net))
            self.board.Add(track)

    def arc(self, net, width, *points):
        arc = pcbnew.PCB_ARC(self.board)
        for place, point in zip((arc.SetStart, arc.SetMid, arc.SetEnd), points):
            place(pcbnew.VECTOR2I_MM(*map(float, point)))
        arc.SetWidth(int(width * MM))
        arc.SetLayer(pcbnew.F_Cu)
        arc.SetNet(self.net(net))
        self.board.Add(arc)

    def via(self, net, x, y, drill=0.3):
        via = pcbnew.PCB_VIA(self.board)
        via.SetPosition(pcbnew.VECTOR2I_MM(float(x), float(y)))
        via.SetDrill(int(drill * MM))
        via.SetWidth(int(2 * drill * MM))
        via.SetNet(self.net(net))
        self.board.Add(via)

    def zone(self, net, *corners, layer=pcbnew.F_Cu, solid=True):
        zone = pcbnew.ZONE(self.board)
        zone.SetLayer(layer)
        zone.SetNet(self.net(net))
        zone.Outline().NewOutline()
        for x, y in corners:
            zone.Outline().Append(int(x * MM), int(y * MM))
        zone.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL if solid else pcbnew.ZONE_CONNECTION_THERMAL)
        self.board.Add(zone)

    def save(self, **spec):
        pcbnew.SaveBoard(str(self.path), self.board, True)
        loaded = pcbnew.LoadBoard(str(self.path))
        fill_zones(loaded)
        pcbnew.SaveBoard(str(self.path), loaded, True)
        (self.folder / "copperio.json").write_text(json.dumps(
            {"sources": {"J1.1": 5}, "loads": {"U2.1": 1}, "rails": {"P": [4.8, 5.2]}} | spec))
        return str(self.path)


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path)


def ends(board, size=1):
    board.part("J1", ("P", 5, 20, size, size), ("GND", 5, 30, 1, 1))
    board.part("U2", ("P", 55, 20, size, size), ("GND", 55, 30, 1, 1))


def solve(board, **spec):
    result = copper.simulate_copper(board.save(**spec), nets=["P"])
    return result["nets"]["P"]["drop_mv"] / 1e3, result


def test_track_resistance_rise_and_fix(board):
    ends(board)
    board.track("P", 0.3, (5, 20), (30, 20), (55, 20))
    drop, result = solve(board)
    assert drop == pytest.approx(RHO * 50 / (0.3 * 0.035), rel=1e-3)
    assert result["nets"]["P"]["hottest_track"]["rise_c"] == pytest.approx(10, abs=0.3)
    assert result["findings"] == []
    codes = {f["code"]: f for f in solve(board, loads={"U2.1": 3})[1]["findings"]}
    assert codes["voltage_drop"]["severity"] == "error"
    assert "Widen it to 0.9 mm" in codes["track_overcurrent"]["fix"]


def test_parallel_tracks_tee_and_vias(board):
    ends(board)
    board.track("P", 0.5, (5, 20), (55, 20))
    board.track("P", 0.5, (15, 20), (15, 25), (45, 25), (45, 20))
    drop, _ = solve(board)
    unit = RHO / (0.5 * 0.035)
    assert drop == pytest.approx(unit * (20 + 30 * 40 / 70), rel=2e-3)


def test_vias_carry_current_between_layers(board):
    ends(board)
    board.track("P", 1, (5, 20), (20, 20))
    board.track("P", 1, (20, 20), (40, 20), layer=pcbnew.B_Cu)
    board.track("P", 1, (40, 20), (55, 20))
    board.via("P", 20, 20)
    board.via("P", 40, 20)
    drop, result = solve(board)
    barrel = RHO * (0.035 + 1.51) / (math.pi * 0.32 * 0.02)
    assert drop == pytest.approx(RHO * 50 / 0.035 + 2 * barrel, rel=2e-3)
    assert result["nets"]["P"]["hottest_via"]["amps"] == pytest.approx(1, rel=1e-3)


def test_arc_length(board):
    ends(board)
    board.track("P", 0.5, (5, 20), (20, 20))
    board.arc("P", 0.5, (20, 20), (30, 10), (40, 20))
    board.track("P", 0.5, (40, 20), (55, 20))
    assert solve(board)[0] == pytest.approx(RHO * (30 + 10 * math.pi) / (0.5 * 0.035), rel=3e-3)


@pytest.mark.parametrize("angle", [0, 30, 45])
def test_pour_strip_at_any_angle(board, angle):
    """A 4 mm strip fed across its full width by bar pads has R = rho * L / (w * t)."""
    turn = complex(math.cos(math.radians(angle)), math.sin(math.radians(angle)))
    at = lambda x, y: ((30 + 20j) + complex(x, y) * turn)
    corners = [at(x, y) for x, y in ((-15, -2), (15, -2), (15, 2), (-15, 2))]
    board.part("J1", ("P", at(-14, 0).real, at(-14, 0).imag, 1, 4), ("GND", 5, 38, 1, 1))
    board.part("U2", ("P", at(14, 0).real, at(14, 0).imag, 1, 4), ("GND", 55, 38, 1, 1))
    for footprint in board.board.GetFootprints():
        next(iter(footprint.Pads())).SetOrientation(pcbnew.EDA_ANGLE(-angle, pcbnew.DEGREES_T))
    board.zone("P", *((c.real, c.imag) for c in corners))
    assert solve(board)[0] == pytest.approx(RHO * 27 / (4 * 0.035), rel=0.03)


def test_unrouted_net_is_an_error(board):
    ends(board)
    board.track("P", 0.5, (5, 20), (30, 20))
    _, result = solve(board)
    assert [f["code"] for f in result["findings"]] == ["current_unrouted"]


def test_source_pad_that_no_copper_touches_is_unrouted(board):
    ends(board)
    board.track("P", 0.5, (20, 20), (55, 20))
    _, result = solve(board)
    assert [f["code"] for f in result["findings"]] == ["current_unrouted"]
