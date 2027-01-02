import json
import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from copperio import checks, steps
from copperio.improve import improve, places
from copperio.kicad import FABS, MM, Project, board_netlist, distance, origin, pcbnew, point, run
from copperio.layout import arrange, courtyard, lift_copper, place
from copperio.pairs import offset
from copperio.placer import _spread
from copperio.router import Router, route, thermal_vias
from copperio.schematic import schematic
from copperio.server import run_tool
from copperio.silkscreen import silkscreen
from copperio.spec import record, spec

SENSOR = json.loads((Path(__file__).parents[1] / "examples/sensor.json").read_text())
PLAN = json.loads((Path(__file__).parents[1] / "examples/sensor-plan.json").read_text())
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10"><path d="M0 0H20V10H0Z M5 2H15V8H5Z"/></svg>'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(checks, "supply_chain", lambda home: [])


def kicad_drc(home):
    report = home.dir / "drc.json"
    run("pcb", "drc", "--severity-all", "--schematic-parity", "--format", "json", "-o", report, home.pcb)
    return json.loads(report.read_text())


@pytest.fixture(scope="module")
def sensor(tmp_path_factory):
    project = str(tmp_path_factory.mktemp("sensor") / "sensor.kicad_pro")
    drawn = schematic(project, **SENSOR)
    placed = place(project, {"size": [45, 32], "corner": 2, "holes": [{"x": 3, "y": 3, "drill": 2.2}]},
                   {"J1": {"edge": "left"}, "J2": {"edge": "right"}}, {"VBUS": 0.5})
    return project, drawn, placed, route(project, seconds=60)


def test_design_passes_kicads_own_checks(sensor):
    project, drawn, placed, routed = sensor
    report = kicad_drc(Project(project))
    assert drawn["open_pins"] == [] and placed["overlaps"] == [] and routed["open"] == {}
    assert report["unconnected_items"] == [] and report["schematic_parity"] == []
    assert [v for v in report["violations"] if v["severity"] == "error" or v["type"] == "via_dangling"] == []


def test_parts_sit_by_the_pin_they_serve(sensor):
    assert all(float(text.split()[0]) < 4 for text in sensor[2]["near"].values())


def test_the_same_design_is_placed_the_same_way(tmp_path):
    spots = []
    for name in ("a", "b"):
        project = str(tmp_path / name / "x.kicad_pro")
        schematic(project, **SENSOR)
        spots.append(place(project, {"size": [45, 32]}, effort=0.1)["parts"])
    assert spots[0] == spots[1]


def test_required_width_is_kept_away_from_pins(sensor):
    board = Project(sensor[0]).load()
    lengths = {}
    for track in board.GetTracks():
        if track.GetNetname() == "VBUS" and track.Type() != pcbnew.PCB_VIA_T:
            lengths[track.GetWidth()] = lengths.get(track.GetWidth(), 0) + track.GetLength()
    assert max(lengths, key=lengths.get) == 500000


def test_moving_a_part_lifts_only_its_copper(sensor, tmp_path):
    home = Project(sensor[0])
    before = {n: sum(t.GetNetname() == n for t in home.load().GetTracks()) for n in ("LED_A", "CC1")}
    copy = tmp_path / "sensor.kicad_pro"
    for path in (home.pro, home.pcb, home.sch):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    x, y, *_ = place(str(copy))["parts"]["D1"]
    place(str(copy), parts={"D1": {"at": [x, y + 0.5]}})
    after = [t.GetNetname() for t in Project(copy).load().GetTracks()]
    assert before["LED_A"] and "LED_A" not in after and after.count("CC1") == before["CC1"]
    assert improve(str(copy), minutes=0.7)["improved"]["open"] == 0


def test_improving_moves_only_small_loose_parts_and_never_makes_it_worse(sensor, tmp_path):
    home = Project(shutil.copytree(Project(sensor[0]).dir, tmp_path / "copy"))
    place(str(home.pro), parts={"R4": {"lock": True}})
    before = places(home.load())
    result = improve(str(home.pro), minutes=0.7, keep=["R6"])
    after, report = places(home.load()), kicad_drc(home)
    moved = {ref for ref in after if after[ref] != before[ref]}
    assert moved == result["moved"].keys()
    assert all(ref[0] in "RC" for ref in moved) and not moved & {"R4", "R6"}
    assert list(result["improved"].values()) <= list(result["routed"].values())
    assert report["unconnected_items"] == [] and not [v for v in report["violations"] if v["severity"] == "error"]


def test_improving_leaves_an_approved_placement_alone(sensor, tmp_path):
    home = Project(shutil.copytree(Project(sensor[0]).dir, tmp_path / "copy"))
    spec(str(home.pro), {"brief": "sensor"})
    seen = {"contents": steps.contents(home, "placement"), "by": "the user"}
    record(str(home.pro), {"approved": {"placement": seen}})
    assert improve(str(home.pro), minutes=0.4)["moved"] == {} and steps.standing(home, "placement") == "approved"


def test_parts_beside_one_that_is_not_fitted_can_be_nudged(sensor, tmp_path):
    home = Project(shutil.copytree(Project(sensor[0]).dir, tmp_path / "copy"))
    board = home.load()
    parts = {ref: {"fields": dict(p["fields"]), "pins": p["pins"]} for ref, p in board_netlist(board).items() if ref != "J2"}
    parts["R4"]["fields"]["Near"] = "J2.1"  # improve judges the board without J2 when J2 is marked do not populate
    arrange(board, parts, {"R4": 3}, 0.3, 0.05, 1.0, [1])
    assert distance(board.FindFootprintByReference("R4").GetPosition(),
                    home.load().FindFootprintByReference("R4").GetPosition()) <= 1.5


def test_crowding_counts_copper_beyond_the_room_and_undoes_cleanly():
    load, room = np.zeros((4, 4)), np.full((4, 4), 1.0)
    assert _spread(load, room, 2.0, 0.0, 0.0, 8.0, 8.0, 16.0) == 0
    worse = _spread(load, room, 2.0, 2.0, 2.0, 4.0, 4.0, 3.0)
    assert worse == pytest.approx(9 / 4) and _spread(load, room, 2.0, 2.0, 2.0, 4.0, 4.0, -3.0) == pytest.approx(-worse)


def test_new_part_lifts_the_copper_it_lands_on(sensor):
    board = Project(sensor[0]).load()
    under = next(t for t in board.GetTracks() if t.GetNetname() == "CC1" and t.GetLayer() == pcbnew.F_Cu)
    part = board.FindFootprintByReference("D1")
    part.Move(under.GetStart() - next(iter(part.Pads())).GetPosition())
    before = [t.GetNetname() for t in board.GetTracks()]
    lift_copper(board, set(), {"D1"})
    after = [t.GetNetname() for t in board.GetTracks()]
    assert after.count("CC1") < before.count("CC1") and after.count("+3V3") > 0


def test_rewired_pad_lifts_its_old_track(sensor):
    board = Project(sensor[0]).load()
    part = board.FindFootprintByReference("D1")
    pad = next(p for p in part.Pads() if p.GetNetname() == "LED_A")
    count = lambda: [t.GetNetname() for t in board.GetTracks()].count("LED_A")
    before = count()
    lift_copper(board, set(), {"D1"})
    assert count() == before
    pad.SetNet(board.FindNet("CC1"))
    lift_copper(board, set(), {"D1"})
    assert count() < before


def test_logo_and_text_print_clear_of_pads(sensor, tmp_path):
    (tmp_path / "logo.svg").write_text(SVG)
    result = silkscreen(sensor[0], [{"text": "v1", "at": [40, 29]}], {"svg": str(tmp_path / "logo.svg"),
                                                                    "at": [15, 10], "width": 12})
    assert result["printed"] == 2 and result["off_the_board"] == []
    assert not [v for v in kicad_drc(Project(sensor[0]))["violations"] if v["severity"] == "error"]


def test_printing_again_replaces_what_was_printed(sensor, tmp_path):
    home = Project(shutil.copytree(Project(sensor[0]).dir, tmp_path / "copy"))
    for words in ("first", "second"):
        silkscreen(str(home.pro), [{"text": words, "at": [40, 29]}])
    assert [d.Cast().GetText() for d in home.load().GetDrawings() if isinstance(d.Cast(), pcbnew.PCB_TEXT)] == ["second"]


def test_every_piece_of_a_logo_is_still_there_after_saving(sensor, tmp_path):
    home = Project(shutil.copytree(Project(sensor[0]).dir, tmp_path / "copy"))
    (tmp_path / "bars.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 6 4">'
                                       '<path d="M0 0H6V0.2H0Z M0 1H6V1.2H0Z M0 2H6V2.2H0Z"/></svg>')
    board = home.load()
    for shape in list(board.GetFootprints()):
        board.Delete(shape)  # nothing to keep clear of
    home.save(board)
    silkscreen(str(home.pro), logo={"svg": str(tmp_path / "bars.svg"), "at": [15, 10], "width": 6})
    printed = [d.Cast().GetPolyShape() for d in home.load().GetDrawings() if d.GetLayer() == pcbnew.F_SilkS]
    assert sum(p.Area() for p in printed) / MM ** 2 == pytest.approx(3.6, rel=0.02)


def test_copied_parts_that_share_ids_stay_connected(sensor, tmp_path):
    text = Path(sensor[0]).with_suffix(".kicad_pcb").read_text(encoding="utf-8")
    pads = re.findall(r'\(pad .*?\(uuid "([^"]+)"\)', text, re.S)
    for pad in pads:
        text = text.replace(pad, pads[0])
    (tmp_path / "board.kicad_pcb").write_text(text, encoding="utf-8")
    board = pcbnew.LoadBoard(str(tmp_path / "board.kicad_pcb"))
    board.BuildConnectivity()
    assert board.GetConnectivity().GetUnconnectedCount(False) == 0


def test_schematic_refuses_what_a_part_does_not_have(tmp_path):
    parts = {"R1": {"symbol": "Device:R", "value": "1k", "footprint": "0402"}}
    for nets in ({"A": ["R1.3"]}, {"A": ["R9.1"]}, {"A": ["R1.1"], "B": ["R1.1"]}):
        with pytest.raises(ValueError):
            schematic(str(tmp_path / "x.kicad_pro"), parts, nets)
    with pytest.raises(ValueError):
        schematic(str(tmp_path / "x.kicad_pro"), {"U1": {"symbol": "Device:NoSuchPart"}}, {})


def test_merge_changes_one_part_and_keeps_the_rest(tmp_path):
    project = str(tmp_path / "x.kicad_pro")
    schematic(project, **SENSOR)
    schematic(project, {"R6": {"value": "2k"}, "R4": None}, {}, merge=True)
    parts = Project(project).netlist()
    assert parts["R6"]["value"] == "2k" and "R4" not in parts and len(parts) == len(SENSOR["parts"]) - 1
    assert parts["U2"]["pins"]["7"]["net"] == "XTAL1"
    schematic(project, {}, {}, no_connect=["U2.7"], merge=True)
    assert Project(project).netlist()["U2"]["pins"]["7"]["type"].endswith("no_connect")


def test_merge_does_not_hide_a_pin_left_open_by_mistake(tmp_path):
    project = str(tmp_path / "x.kicad_pro")
    schematic(project, **SENSOR | {"nets": {n: [p for p in pins if p != "U2.7"] for n, pins in SENSOR["nets"].items()}})
    found = schematic(project, {"R6": {"value": "2k"}}, {}, merge=True)
    assert any(pin.startswith("U2.7 ") for pin in found["open_pins"])


def test_each_step_waits_for_the_one_before(tmp_path):
    project = str(tmp_path / "x.kicad_pro")
    record(project, {"plan": PLAN})
    with pytest.raises(PermissionError):
        steps.allow("schematic", project)
    assert steps.approve(project, "plan")["approved"]
    steps.allow("schematic", project)
    schematic(project, **SENSOR)
    with pytest.raises(PermissionError):
        steps.allow("place", project)
    assert steps.approve(project, "schematic")["approved"]
    schematic(project, {"R6": {"value": "2k"}}, {}, merge=True)
    assert steps.status(project)["steps"]["schematic"] == "changed since approval"
    with pytest.raises(ValueError):
        spec(project, {"approved": {}})


def test_a_step_with_errors_cannot_be_approved(tmp_path):
    project = str(tmp_path / "x.kicad_pro")
    record(project, {"plan": PLAN})
    steps.approve(project, "plan")
    schematic(project, SENSOR["parts"], SENSOR["nets"], powered=["VBUS", "GND"])
    result = steps.approve(project, "schematic")
    assert not result["approved"] and result["findings"]


def test_autopilot_stops_at_an_error(tmp_path):
    project = str(tmp_path / "x.kicad_pro")
    steps.approve(project, "autopilot")
    record(project, {"plan": PLAN})
    with pytest.raises(PermissionError, match="plan"):
        steps.allow("schematic", project)
    steps.approve(project, "plan")
    schematic(project, SENSOR["parts"], SENSOR["nets"], powered=["VBUS", "GND"])
    with pytest.raises(PermissionError, match="has errors"):
        steps.allow("place", project)
    schematic(project, **SENSOR)
    steps.allow("place", project)
    assert steps.status(project)["steps"]["schematic"] == "approved"


def test_tools_without_a_project_run():
    assert run_tool("search_library", {"query": "AMS1117-3.3"})


def test_pair_offset_keeps_its_distance_round_a_corner():
    line = [[0, 0], [10, 0], [20, 10]]
    left, right = offset(line, 1), offset(line, -1)
    assert left[0].tolist() == [0, 1] and right[0].tolist() == [0, -1]
    assert abs(left[1][0] - 10 + 0.4142) < 1e-3


def test_pour_can_fill_part_of_a_layer(sensor, tmp_path):
    home = Project(sensor[0])
    copy = tmp_path / "sensor.kicad_pro"
    for path in (home.pro, home.pcb, home.sch):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    corner = [[25, 10], [40, 10], [40, 28], [25, 28]]
    place(str(copy), pours={"GND": ["F.Cu", "B.Cu"], "+3V3": {"B.Cu": corner}})
    board = Project(copy).load()
    area = {z.GetNetname(): z.GetFilledPolysList(pcbnew.B_Cu) for z in board.Zones() if z.IsOnLayer(pcbnew.B_Cu)}
    left, top = origin(board)
    boxes = {net: fill.BBox() for net, fill in area.items()}
    assert boxes["+3V3"].GetLeft() >= left + 25 * MM and boxes["+3V3"].GetBottom() <= top + 28 * MM
    filled = {z.GetNetname(): z.CalculateFilledArea() for z in board.Zones() if z.IsOnLayer(pcbnew.B_Cu)}
    assert boxes["GND"].GetWidth() > 40 * MM and filled["+3V3"] > 50 * MM ** 2


def test_no_cooling_vias_where_a_footprint_has_its_own(sensor):
    board, counts = Project(sensor[0]).load(), []
    for holes in (0, 1):
        shape = pcbnew.FOOTPRINT(board)
        for drill in [0] + [0.3] * holes:
            pad = pcbnew.PAD(shape)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH if drill else pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pcbnew.PAD.PTHMask() if drill else pcbnew.PAD.SMDMask())
            pad.SetSize(pcbnew.VECTOR2I_MM(*[0.5 if drill else 3] * 2))
            pad.SetDrillSize(pcbnew.VECTOR2I_MM(drill, drill))
            pad.SetNet(board.FindNet("GND"))
            shape.Add(pad)
        shape.SetPosition(point(board, 100 + 50 * holes, 100))
        board.Add(shape)
        before = len(board.GetTracks())
        thermal_vias(Router(board, FABS["jlcpcb"], 1.0), {board.FindNet("GND").GetNetCode()})
        counts.append(len(board.GetTracks()) - before)
    assert counts[0] and not counts[1]


def test_joined_pads_of_a_net_tie_are_reached(tmp_path):
    project = str(tmp_path / "tie.kicad_pro")
    parts = {"R1": {"symbol": "Device:R", "value": "10m", "footprint": "0805"},
             "NT1": {"symbol": "Device:NetTie_2", "value": "tie", "footprint": "NetTie:NetTie-2_SMD_Pad0.5mm"},
             "R2": {"symbol": "Device:R", "value": "1k", "footprint": "0402"}}
    schematic(project, parts, {"LOAD": ["R1.1", "NT1.1"], "SENSE": ["NT1.2", "R2.1"]}, ["R1.2", "R2.2"])
    place(project, {"size": [20, 15]}, {})
    assert route(project, seconds=20)["open"] == {}


def test_keepouts_block_copper_and_parts(tmp_path):
    project = str(tmp_path / "keepout.kicad_pro")
    parts = {ref: {"symbol": "Device:R", "value": "1k", "footprint": "0805"} for ref in ("R1", "R2")}
    schematic(project, parts, {"MID": ["R1.2", "R2.1"]}, ["R1.1", "R2.2"])
    place(project, {"size": [20, 20], "keepouts": [[0, 0, 20, 12]]}, pours={"MID": ["F.Cu"]}, effort=0.1)
    board = pcbnew.LoadBoard(str(Project(project).pcb))
    area, = [z for z in board.Zones() if z.GetIsRuleArea()]
    pour, = [z for z in board.Zones() if not z.GetIsRuleArea()]
    edge = point(board, 0, 12).y
    assert area.GetDoNotAllowTracks() and area.GetDoNotAllowVias() and area.GetDoNotAllowFootprints()
    assert pour.GetFilledPolysList(pcbnew.F_Cu).BBox().GetTop() >= edge
    assert all(courtyard(part).GetTop() >= edge for part in board.GetFootprints())
