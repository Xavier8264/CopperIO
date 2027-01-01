import csv
import json
import zipfile

import pytest

from copperio import fab, parts
from copperio.kicad import FABS, Project, fill_zones, outline, pcbnew, run
from copperio.layout import place
from copperio.parts import footprint
from copperio.schematic import schematic
from copperio.sim import electrical

UNSIGNED = "the board is not signed off; approve the release step"


def mm(x, y):
    return pcbnew.VECTOR2I_MM(float(x), float(y))


@pytest.fixture
def project(tmp_path):
    """A 40 x 30 mm board: R1 on top wired to D1 underneath through a via, over a ground pour."""
    home = Project(tmp_path / "demo.kicad_pcb")
    board = pcbnew.CreateEmptyBoard()
    nets = {name: pcbnew.NETINFO_ITEM(board, name) for name in ("LED", "GND")}
    for net in nets.values():
        board.Add(net)
    edge = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_RECT)
    edge.SetStart(mm(100, 100))
    edge.SetEnd(mm(140, 130))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(50000)
    board.Add(edge)
    for ref, name, at, pads in (("R1", "Resistor_SMD:R_0603_1608Metric", (110, 110), {"1": "GND", "2": "LED"}),
                                ("D1", "LED_SMD:LED_0603_1608Metric", (120, 115), {"1": "GND", "2": "LED"})):
        part = footprint(name)
        part.SetReference(ref)
        part.SetValue(ref)
        part.SetPosition(mm(*at))
        board.Add(part)
        for pad in part.Pads():
            pad.SetNet(nets[pads[pad.GetNumber()]])
    led = board.FindFootprintByReference("D1")
    led.Flip(led.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    led.SetOrientationDegrees(90)
    start, end = (board.FindFootprintByReference(r).FindPadByNumber("2").GetPosition() for r in ("R1", "D1"))
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(pcbnew.VECTOR2I(end.x, start.y))
    via.SetDrill(300000)
    via.SetWidth(600000)
    via.SetNet(nets["LED"])
    board.Add(via)
    for a, b, layer in ((start, via.GetPosition(), pcbnew.F_Cu), (via.GetPosition(), end, pcbnew.B_Cu)):
        track = pcbnew.PCB_TRACK(board)
        track.SetStart(a)
        track.SetEnd(b)
        track.SetLayer(layer)
        track.SetWidth(250000)
        track.SetNet(nets["LED"])
        board.Add(track)
    for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
        zone = pcbnew.ZONE(board)
        zone.SetLayer(layer)
        zone.SetNet(nets["GND"])
        zone.AddPolygon(pcbnew.VECTOR_VECTOR2I([mm(101, 101), mm(139, 101), mm(139, 129), mm(101, 129)]))
        board.Add(zone)
    stitch = pcbnew.PCB_VIA(board)
    stitch.SetPosition(mm(105, 125))
    stitch.SetDrill(300000)
    stitch.SetWidth(600000)
    stitch.SetNet(nets["GND"])
    board.Add(stitch)
    home.save(board)
    board = home.load()
    fill_zones(board)
    home.save(board)
    return home


def rows(path):
    with open(path, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def errors(pcb, report):
    run("pcb", "drc", "--severity-error", "--format", "json", "-o", report, pcb)
    found = json.loads(report.read_text())
    return [v["type"] for v in found["violations"]] + found["unconnected_items"]


@pytest.mark.parametrize("hole,problems", [(0.2, 0), (0.1, 1)])
def test_only_holes_the_factory_cannot_drill_are_reported(hole, problems):
    facts = {"smallest_track_mm": 0.2, "smallest_hole_mm": hole, "layers": 4}
    assert len(fab.beyond(FABS["jlcpcb"], facts)) == problems


def test_factory_zip_is_complete(project):
    found = fab.export_factory(str(project.dir))
    assert found["draft_because"] == [UNSIGNED] and found["factory_cannot_make"] == []
    assert found["order_as"]["size_mm"] == pytest.approx([40, 30], abs=0.1)
    assert found["parts_without_LCSC"] == ["R1", "D1"] or found["parts_without_LCSC"] == ["D1", "R1"]
    names = set(zipfile.ZipFile(found["zip"]).namelist())
    kinds = {name.rsplit(".", 1)[-1] for name in names}
    assert {"gtl", "gbl", "gts", "gbs", "gto", "gbo", "gm1", "drl", "xml", "ipc", "pdf", "step", "glb",
            "dxf"} <= kinds
    assert {"fab/bom.csv", "fab/cpl.csv", "fab/gerbers.zip", "fab/product/kicad.zip"} <= names


def test_hand_soldered_part_is_simulated_but_not_ordered(tmp_path):
    project = str(tmp_path / "remote.kicad_pro")
    (tmp_path / "copperio.json").write_text(json.dumps(
        {"sources": {"BT1.1": {"volts": 3.0, "ohms": 0.4, "full": 3.2, "empty": 1.8}}}))
    header = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
    circuit = {"BT1": {"symbol": "Device:Battery_Cell", "value": "2xAAA", "footprint": header},
               "J1": {"symbol": "Connector_Generic:Conn_01x02", "value": "Out", "footprint": header},
               "R1": {"symbol": "Device:R", "value": "100", "footprint": "0603"}}
    benches = (electrical.simulate_power, electrical.simulate_circuit)
    schematic(project, circuit, {"VBAT": ["BT1.1", "J1.1", "R1.1"], "GND": ["BT1.2", "J1.2", "R1.2"]})
    placed = [bench(project) for bench in benches]
    schematic(project, {"BT1": {"hand": True}}, {}, merge=True)
    assert [bench(project) for bench in benches] == placed
    place(project, {"size": [40, 30]})
    found = fab.export_factory(project)
    assert [line["refs"] for line in found["buy_and_solder_by_hand"]] == ["BT1"]
    assert {row["Designator"] for row in rows(tmp_path / "output/fab/cpl.csv")} == {"J1", "R1"}
    assert {row["Designator"] for row in rows(tmp_path / "output/fab/bom.csv")} == {"J1", "R1"}
    with pytest.raises(ValueError, match="BT1 is both hand"):
        schematic(project, {"BT1": {"dnp": True}}, {}, merge=True)
    schematic(project, {"BT1": {"hand": False, "dnp": True}}, {}, merge=True)
    for bench in benches:
        with pytest.raises(ValueError, match=r"BT1 is marked do not place \(dnp\)"):
            bench(project)


def test_signed_board_is_no_draft(project, monkeypatch):
    monkeypatch.setattr(fab, "signed", lambda path: True)
    found = fab.export_factory(str(project.dir))
    assert found["draft_because"] == [] and "DRAFT" not in found["zip"]


def test_placements_follow_each_factory(project):
    fab.export_factory(str(project.dir), "jlcpcb")
    led = {row["Designator"]: row for row in rows(project.out / "fab/cpl.csv")}["D1"]
    assert (led["Mid X"], led["Mid Y"], led["Layer"], led["Rotation"]) == ("120.0", "-115.0", "Bottom", "90.0")


def test_jlcpcb_turns_parts_to_its_own_drawing(project, monkeypatch):
    """The library draws R1 a quarter turn off and 0.3 mm from its middle, and D1 like KiCad."""
    ours = {ref: [(pad.GetNumber(), complex(pad.GetPosition().x, -pad.GetPosition().y) / 1e6)
                  for pad in footprint(name).Pads()]
            for ref, name in (("R1", "Resistor_SMD:R_0603_1608Metric"), ("D1", "LED_SMD:LED_0603_1608Metric"))}
    drawings = {"R1": [([number], spot * 1j + 0.3) for number, spot in ours["R1"]],
                "D1": [([number], spot) for number, spot in ours["D1"]]}
    monkeypatch.setattr(Project, "netlist", lambda home: {ref: {"fields": {"LCSC": ref}} for ref in ours})
    monkeypatch.setattr(fab, "library_pads", drawings.get)
    board = project.load()
    found, unsure = fab.placements(project, board, "jlcpcb")
    assert not unsure and found == [["D1", 120, -115, "Bottom", 90], ["R1", 110, -109.7, "Top", 270]]
    drawings["D1"] = [(["A" + number], spot) for number, spot in ours["D1"]]
    drawings["R1"] = []
    found, unsure = fab.placements(project, board, "jlcpcb")
    assert found[1][4] == 0 and [text.split(": ")[1] for text in unsure] == ["R1", "D1"]


def test_jlcpcb_diode_goes_by_polarity_not_number(project, monkeypatch):
    """KiCad's pad 1 is the cathode; this library drawing numbers the anode 1."""
    board = project.load()
    pads = list(board.FindFootprintByReference("D1").Pads())
    for pad, pole in zip(pads, "KA"):
        pad.SetPinFunction(pole)
    drawn = [complex(p.GetPosition().x, -p.GetPosition().y) / 1e6 for p in footprint("LED_SMD:LED_0603_1608Metric").Pads()]
    monkeypatch.setattr(Project, "netlist", lambda home: {"D1": {"fields": {"LCSC": "C2286"}}})
    monkeypatch.setattr(fab, "library_pads", lambda code: [(["2", "K"], drawn[0]), (["1", "A"], drawn[1])])
    found, _ = fab.placements(project, board, "jlcpcb")
    assert dict((row[0], row[4]) for row in found)["D1"] == 90


def test_library_names_the_poles_of_a_diode(monkeypatch):
    pin = lambda number, name: f"P~show~0~{number}^^0^^M^^1~0~0~0~{name}^^1~0~0~0~{number}^^0^^0"
    drawn = {"head": {"x": 0, "y": 0}, "shape": ["PAD~RECT~-3~0~1~1~1~~2", "PAD~RECT~3~0~1~1~1~~1"]}
    monkeypatch.setattr(parts, "fetch", lambda url: {"result": {
        "dataStr": {"shape": [pin(1, "+"), pin(2, "-")]}, "packageDetail": {"dataStr": drawn}}})
    assert [names for names, _ in parts.library_pads("C1")] == [["2", "K"], ["1", "A"]]


def test_open_connection_makes_a_draft(project):
    board = project.load()
    board.Delete(next(t for t in board.GetTracks() if t.GetLayer() == pcbnew.B_Cu))
    project.save(board)
    found = fab.export_factory(str(project.dir))
    assert found["zip"].endswith("-DRAFT.zip") and "1 connections are not routed" in found["draft_because"]


@pytest.mark.parametrize("method", ["mousebites", "vscore"])
def test_panel(project, method):
    found = fab.panelize(str(project.dir), 2, 3, method)
    panel = pcbnew.LoadBoard(found["board"])
    assert outline(panel).OutlineCount() == 1
    assert errors(found["board"], project.out / "panel.json") == []
    refs = [row["Designator"] for row in rows(project.out / "panel/cpl.csv")]
    assert len(refs) == len(set(refs)) == 12
    listed = [ref for row in rows(project.out / "panel/bom.csv") for ref in row["Designator"].split(",")]
    assert sorted(listed) == sorted(refs)


def test_pictures(project):
    for what in ("3d", "copper"):
        assert fab.view(str(project.dir), what, "bottom").stat().st_size > 5000
