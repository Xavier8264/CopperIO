import math

import numpy as np
import pytest
from test_sim_copper import Board

from copperio.kicad import Project, pcbnew
from copperio.sim import heat
from copperio.sim.field import stack


@pytest.fixture
def build(tmp_path):
    def make(width, height, *pours, vias=()):
        board = Board(tmp_path, width, height)
        for layer, x, y, w, h in pours:
            board.zone("P", (x, y), (x + w, y), (x + w, y + h), (x, y + h), layer=layer)
        for x, y in vias:
            board.via("P", x, y)
        project = Project(board.save())
        loaded = project.load()
        return loaded, stack(project, loaded)
    return make


def at(*spots):
    return np.array(spots, float).T


def shed(maps, area, air):
    return sum(np.nansum(face * heat.film(face, air, math.sqrt(area), way))
               for face, way in ((maps[0], "up"), (maps[-1], "down")))


def test_every_watt_leaves_the_board(build):
    board, layers = build(50, 40, (pcbnew.F_Cu, 1, 1, 20, 20))
    cells, maps = heat.temperatures(board, layers, at((0, 10, 10, 0.7), (1, 30, 30, 0.3)), 25)
    assert shed(maps, 2000, 25) * cells.size ** 2 == pytest.approx(1, rel=0.01)


def test_strip_matches_the_fin_equation(build, monkeypatch):
    """Heat into one end of a copper-clad strip: rise = P * cosh(m * (L - x)) / (k * A * m * sinh(m * L)).
    KiCad keeps the pours 0.5 mm from the edge, so 9 mm of the 10 is copper."""
    monkeypatch.setattr(heat, "film", lambda rise, *_: np.full_like(rise, 10e-6))
    board, layers = build(100, 10, (pcbnew.F_Cu, 0, 0, 100, 10), (pcbnew.B_Cu, 0, 0, 100, 10))
    cells, maps = heat.temperatures(board, layers, at(*((d, 0.3, y + 0.5, 0.05) for d in (0, 1) for y in range(10))), 25)
    along = 9 * 2 * 0.035 * 0.385 + 10 * 1.51 * 0.81e-3
    m = math.sqrt(10 * 20e-6 / along)
    middle = maps[0].shape[0] // 2
    for column in (1, 50, 150, 240):
        x = cells.centre(middle, column)[0]
        expect = math.cosh(m * (100 - x)) / (along * m * math.sinh(m * 100))
        assert maps[0][middle, column] == pytest.approx(expect, rel=0.03)


@pytest.mark.parametrize("top,back,theta", [(2500, 2500, 55), (225, 2500, 65), (100, 2500, 80)])
def test_sot223_against_the_ams1117_datasheet(build, top, back, theta):
    """Table 1 of the AMS1117 datasheet: junction to ambient on a 2500 mm2 board, 15 C/W of it junction to tab."""
    side = math.sqrt(top)
    board, layers = build(50, 50, (pcbnew.F_Cu, 25 - side / 2, 25 - side / 2, side, side), (pcbnew.B_Cu, 0, 0, 50, 50))
    spots = [(0, 23.2 + i * 0.4, 24.2 + j * 0.4, 1 / 45) for i in range(9) for j in range(5)]
    _, maps = heat.temperatures(board, layers, at(*spots), 25)
    assert 15 + np.nanmax(maps) == pytest.approx(theta, rel=0.2)


def test_vias_carry_heat_down(build):
    pours = [(pcbnew.F_Cu, 20, 20, 5, 5), (pcbnew.B_Cu, 0, 0, 45, 45)]
    peak = [np.nanmax(heat.temperatures(*build(45, 45, *pours, vias=v), at((0, 22.5, 22.5, 1)), 25)[1])
            for v in ((), [(21 + i, 21 + j) for i in range(4) for j in range(4)])]
    assert peak[1] < 0.8 * peak[0]


def test_heat_enters_inside_rotated_pads(tmp_path):
    board = Board(tmp_path)
    board.part("U1", ("P", 30, 20, 6, 1))
    footprint = board.board.GetFootprints()[0]
    pad = footprint.Pads()[0]
    pad.SetOrientation(pcbnew.EDA_ANGLE(30, pcbnew.DEGREES_T))
    rows = heat.contacts(board.board, [(pcbnew.F_Cu, 0.035, 1.5)])["U1"]
    assert rows[3].sum() == pytest.approx(1)
    assert all(pad.HitTest(pcbnew.VECTOR2I_MM(float(x), float(y))) for x, y in rows[1:3].T)


def test_case_and_air():
    assert heat.inside_case(0, 25, (80, 60, 30)) == pytest.approx(25, abs=0.1)
    warm = heat.inside_case(2, 25, (80, 60, 30))
    assert 25 < heat.inside_case(1, 25, (80, 60, 30)) < warm < 60
    assert heat.film(20, 25, 50, "up", flow=2) > heat.film(20, 25, 50, "up")


def test_whole_board(tmp_path):
    board = Board(tmp_path, 40, 40)
    board.part("J1", ("P", 5, 20, 2, 2), ("GND", 5, 30, 2, 2))
    board.part("U2", ("P", 30, 20, 2, 2), ("GND", 30, 25, 2, 2))
    board.track("P", 1, (5, 20), (30, 20))
    board.zone("GND", (0, 0), (40, 0), (40, 40), (0, 40))
    path = board.save(sources={"J1.1": 5}, loads={"U2.1": 0.4}, parts={"U2": {"theta_jb": 20, "max_c": 60}})
    result = heat.simulate_heat(path)
    assert result["watts"] == pytest.approx(2, rel=0.02) and result["watts_in_copper"] < 0.02
    part, = result["parts"]
    assert part["junction_c"] == pytest.approx(part["board_c"] + 40, abs=1)
    assert {f["code"] for f in result["findings"]} == {"part_too_hot"} | ({"board_too_hot"} if part["board_c"] > 85 else set())
    assert heat.simulate_heat(path, changes={"parts": {"U2": {"watts": 0.5}}})["watts"] == pytest.approx(0.5, rel=0.05)
    assert heat.simulate_heat(path, picture_only=True).read_bytes()[:4] == b"\x89PNG"
