import json
from pathlib import Path

import pytest
from PIL import Image

from copperio.case import DEFAULTS, Case, make_case, view_case
from copperio.kicad import MM, Project, pcbnew
from copperio.layout import place
from copperio.schematic import schematic

b = pytest.importorskip("build123d")
SENSOR = json.loads((Path(__file__).parents[1] / "examples/sensor.json").read_text())


@pytest.fixture(scope="module")
def board(tmp_path_factory):
    project = str(tmp_path_factory.mktemp("cased") / "sensor.kicad_pro")
    schematic(project, **SENSOR)
    place(project, {"size": [45, 32], "corner": 2, "holes": [{"x": x, "y": y, "drill": 2.2} for x in (3, 42) for y in (3, 29)]},
          {"J1": {"edge": "left"}}, {})
    return project


def codes(project, **changes):
    case = Case(Project(project), DEFAULTS | changes)
    return {f["code"] for f in case.check() if f["code"] != "case_no_model"}


def test_case_fits_the_board_and_reads_back(board):
    made = make_case(board, {"vents": ["lid"]})
    assert [f for f in made["findings"] if f["severity"] == "error" or f["code"] == "case_thin"] == []
    assert made["openings"]["J1"]["side"] == 180 and len(made["screws"]) == 4
    folder = Project(board).out / "case"
    base = b.import_step(folder / "base.step")
    assert len(base.solids()) == 1 and base.is_valid
    assert base.volume == pytest.approx(b.Mesher().read(folder / "base.stl")[0].volume, rel=0.01)
    assert make_case(board)["settings"]["vents"] == ["lid"]


def test_faults_are_found(board):
    assert "case_collision" in codes(board, above=1)
    assert "case_thin" in codes(board, wall=1)
    assert "case_solid" in codes(board, features=[{"op": "add", "shape": "box", "size": [2, 2, 2], "at": [80, 0, 0]}])


def test_recessed_usb_connector_blocks_the_plug(board):
    home = Project(board)
    loaded = home.load()
    port = loaded.FindFootprintByReference("J1")
    port.Move(pcbnew.VECTOR2I(5 * MM, 0))
    recessed = home.dir / "recessed" / "recessed.kicad_pcb"
    recessed.parent.mkdir()
    pcbnew.SaveBoard(str(recessed), loaded)
    assert "case_plug" in codes(str(recessed))


def test_two_plates_and_a_picture(board):
    made = make_case(board, {"style": "sheets"})
    assert {"base.dxf", "lid.dxf"} <= {Path(f).name for f in made["files"]}
    make_case(board, {"style": None})
    assert min(Image.open(view_case(board, "section")).convert("L").getextrema()) < 100
