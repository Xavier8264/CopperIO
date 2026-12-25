import json
import shutil

import pcbnew
import pytest
from test_fab import project  # noqa: F401

from copperio import drawing, history, importer
from copperio.kicad import Project, edges

EAGLE = """<eagle><drawing><schematic><libraries><library name="lib"><symbols>
<symbol name="R"><wire x1="-2.54" y1="0" x2="2.54" y2="0"/><pin name="A" x="-5.08" y="0" length="short"/>
<pin name="B" x="5.08" y="0" length="short" rot="R180"/></symbol>
<symbol name="GND"><pin name="GND" x="0" y="0" direction="sup"/></symbol></symbols>
<devicesets><deviceset name="RES"><gates><gate name="G" symbol="R" x="0" y="0"/></gates><devices>
<device name="" package="0603"><connects><connect gate="G" pin="A" pad="1"/><connect gate="G" pin="B" pad="2 3"/>
</connects><technologies><technology name=""><attribute name="MPN" value="RC0603"/></technology></technologies></device>
</devices></deviceset><deviceset name="GND"><gates><gate name="1" symbol="GND" x="0" y="0"/></gates>
<devices><device name=""/></devices></deviceset></devicesets></library></libraries>
<parts><part name="R1" library="lib" deviceset="RES" device="" value="10k"/>
<part name="R2" library="lib" deviceset="RES" device="" value="1k"/>
<part name="SUPPLY1" library="lib" deviceset="GND" device=""/></parts>
<sheets><sheet><plain><text x="0" y="30">two
lines</text></plain><instances><instance part="R1" gate="G" x="0" y="0"/>
<instance part="R2" gate="G" x="20.32" y="5.08" rot="MR90"/><instance part="SUPPLY1" gate="1" x="20.32" y="10.16"/>
</instances><nets>
<net name="OUT"><segment><wire x1="5.08" y1="0" x2="20.32" y2="0"/><pinref part="R1" gate="G" pin="B"/>
<pinref part="R2" gate="G" pin="A"/></segment></net>
<net name="GND"><segment><pinref part="R2" gate="G" pin="B"/><pinref part="SUPPLY1" gate="1" pin="GND"/></segment></net>
</nets></sheet></sheets></schematic></drawing></eagle>"""


def easyeda_part(ref, x, y, pins):
    drawn = "".join(f"#@$P~show~0~{n}~{px}~{py}~0~g~0^^{px}~{py}^^M {px} {py} h {10 if px < x else -10}~#880000"
                    f"^^1~0~0~0~{name}~start~~~#0^^1~0~0~0~{n}~end~~~#0" for n, name, px, py in pins)
    return (f"LIB~{x}~{y}~package`R0603`Supplier Part`C25804`~~0~g#@$T~N~{x}~{y}~0~#0~Arial~~~~~comment~10K~1~start~g~0~"
            f"#@$T~P~{x}~{y}~0~#0~Arial~~~~~comment~{ref}~1~start~g~0~{drawn}")


def records(kind, *rest):
    return [dict(RECORD="1", LIBREFERENCE="RES", CURRENTPARTID="1"),
            dict(RECORD="34", OWNERINDEX="0", TEXT=kind),
            dict(RECORD="41", OWNERINDEX="0", NAME="Manufacturer Part Number", TEXT="RC0603"),
            dict(RECORD="2", OWNERINDEX="0", OWNERPARTID="1", DESIGNATOR="1", NAME="A", PINCONGLOMERATE="2",
                 PINLENGTH="10", **{"LOCATION.X": "20", "LOCATION.Y": "50"}),
            dict(RECORD="2", OWNERINDEX="0", OWNERPARTID="1", DESIGNATOR="2", NAME="B", PINCONGLOMERATE="0",
                 PINLENGTH="10", **{"LOCATION.X": "40", "LOCATION.Y": "50"}), *rest]


def netlist(sheets, folder):
    drawing.Writer(sheets, folder, "demo", "imported").write()
    return Project(folder / "demo.kicad_sch").netlist()


def test_eagle_schematic(tmp_path):
    source = tmp_path / "in.sch"
    source.write_text(EAGLE)
    parts = netlist(drawing.read_eagle(source), tmp_path)
    assert parts.keys() == {"R1", "R2"} and parts["R1"]["fields"]["MPN"] == "RC0603"
    assert {parts["R1"]["pins"][n]["net"] for n in "23"} == {parts["R2"]["pins"]["1"]["net"]} == {"OUT"}
    assert parts["R2"]["pins"]["2"]["net"] == "GND"


def test_easyeda_schematic(tmp_path):
    shapes = [easyeda_part("R1", 100, 100, [(1, "A", 80, 100), (2, "B", 120, 100)]),
              easyeda_part("R2", 200, 100, [(1, "A", 180, 100), (2, "B", 220, 100)]),
              "W~120 100 180 100~#0~1~0~none~g~0", "W~150 100 150 150~#0~1~0~none~g~0",
              "N~150~150~0~#0~MID~g~start~150~150~Arial~7pt~0", "O~80~100~g~M 0 0~#0~0"]
    parts = netlist(drawing.read_easyeda({"schematics": [{"title": "One", "dataStr": {"shape": shapes}}]}), tmp_path)
    assert parts["R1"]["pins"]["2"]["net"] == parts["R2"]["pins"]["1"]["net"] == "MID"
    assert parts["R1"]["fields"]["LCSC"] == "C25804"


def test_altium_sheets_join_through_ports(tmp_path, monkeypatch):
    spot = lambda x, y: {"LOCATION.X": str(x), "LOCATION.Y": str(y)}
    entry = [dict(RECORD="15", XSIZE="50", YSIZE="50", **spot(100, 100)),
             dict(RECORD="33", OWNERINDEX="5", TEXT="child.SchDoc"),
             dict(RECORD="16", OWNERINDEX="5", NAME="SIG", DISTANCEFROMTOP="5"),
             dict(RECORD="27", LOCATIONCOUNT="2", X1="50", Y1="50", X2="100", Y2="50")]
    port = [dict(RECORD="18", NAME="SIG", WIDTH="30", **spot(50, 50)), dict(RECORD="17", TEXT="GND", **spot(10, 50))]
    pages = {"top.SchDoc": records("R1", *entry), "child.SchDoc": records("R2", *port)}
    monkeypatch.setattr(drawing, "altium_records", lambda path: pages[path.name])
    parts = netlist(drawing.read_altium([tmp_path / name for name in pages]), tmp_path)
    assert parts["R1"]["pins"]["2"]["net"] == parts["R2"]["pins"]["2"]["net"]
    assert parts["R2"]["pins"]["1"]["net"] == "GND" and parts["R1"]["fields"]["MPN"] == "RC0603"


def test_overlines():
    assert drawing.altium_text("R\\S\\T\\_N") == "~{RST}_N"
    assert drawing.altium_text("\\RST") == "~{RST}"


def test_kicad_project_comes_across_untouched(project, tmp_path):
    archive = shutil.make_archive(str(tmp_path.parent / f"{tmp_path.name}-board"), "zip", project.dir)
    found = importer.import_design([archive], str(tmp_path / "copy"))
    assert (tmp_path / "copy/demo.kicad_pcb").read_bytes() == project.pcb.read_bytes()
    assert found["stage"] == "routed" and found["open_connections"] == 0 and not found["schematic"]
    assert history.versions(found["project"])[0]["label"] == "Imported demo.kicad_pcb"
    with pytest.raises(ValueError):
        importer.import_design([archive], str(tmp_path / "copy"))


def test_gap_in_the_outline_is_joined(project, tmp_path):
    board = project.load()
    edge = next(d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts)
    corners = [edge.GetStart(), pcbnew.VECTOR2I(edge.GetEnd().x, edge.GetStart().y), edge.GetEnd()]
    board.Delete(edge)
    corners.append(pcbnew.VECTOR2I(corners[0].x, corners[2].y))
    drawing_points = [(p.x, p.y) for p in corners] + [(corners[0].x, corners[0].y + 100000)]
    for a, b in zip(drawing_points, drawing_points[1:]):
        line = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_SEGMENT)
        line.SetStart(pcbnew.VECTOR2I(*a))
        line.SetEnd(pcbnew.VECTOR2I(*b))
        line.SetLayer(pcbnew.Edge_Cuts)
        board.Add(line)
    project.save(board)
    assert not edges(project.load()).OutlineCount()
    found = importer.import_design([str(project.dir)], str(tmp_path / "copy"), close=True)
    assert found["unverified"][0] == "joined a 0.10 mm gap in the outline"
    assert edges(Project(found["project"]).load()).OutlineCount() == 1


def test_unknown_files_are_refused(tmp_path):
    (tmp_path / "notes.json").write_text(json.dumps({"a": 1}))
    with pytest.raises(ValueError, match="No board found"):
        importer.import_design([str(tmp_path)], str(tmp_path / "out"))
