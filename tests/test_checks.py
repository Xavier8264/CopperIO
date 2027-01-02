import shutil
from pathlib import Path

import pytest

from copperio import checks, circuit
from copperio.kicad import MAJOR, MM, Project, origin, pcbnew
from copperio.layout import place
from copperio.schematic import schematic
from copperio.spec import spec

BOARD = Path(__file__).parent.parent / "benchmark/board"
OFFLINE = ["erc", "drc", "fab", "circuit", "layout", "review"]


def part(value="", symbol="", **pins):
    return {"value": value, "symbol": symbol, "footprint": "", "fields": {}, "dnp": False, "pins": {
        str(i): {"name": name, "net": net, "type": kind}
        for i, (name, (net, kind)) in enumerate(pins.items(), 1)}}


def two(value, first, second):
    return part(value, a=(first, "passive"), b=(second, "passive"))


def codes(parts, spec=None):
    return [f["code"] for f in circuit.inspect(circuit.Circuit(parts, spec or {}))]


@pytest.fixture
def board(tmp_path):
    home = Project(shutil.copytree(BOARD, tmp_path / "board"))
    for path in (home.sch, home.pcb) if MAJOR != "9" else ():  # newer libraries number the USB shield SH
        path.write_text(path.read_text(encoding="utf-8").replace('"S1"', '"SH"'), encoding="utf-8")
    return home


@pytest.mark.parametrize("net,volts", [("+3V3", 3.3), ("/Main/VCC_5V", 5), ("+1.8V", 1.8), ("VBUS", 5), ("GND", 0),
                                       ("5V_EN", None), ("SDA", None), ("V", None)])
def test_voltage_from_a_net_name(net, volts):
    assert circuit.Circuit({}, {}).volts(net) == volts


def test_spec_voltage_beats_the_name():
    parts = {"J1": part(OUT=("+5V", "passive"))}
    assert circuit.Circuit(parts, {"sources": {"J1.OUT": 5.2}}).volts("+5V") == 5.2


def test_led_from_a_pin_needs_a_resistor_even_when_ground_has_others():
    led = part("RED", "Device:LED", K=("GND", "passive"), A=("LED", "passive"))
    chip = part("X", IO=("LED", "output"))
    assert codes({"D1": led, "U1": chip, "R1": two("1k", "GND", "OTHER")}) == ["led_without_resistor"]
    assert codes({"D1": led, "U1": chip, "R1": two("1k", "LED", "GND")}) == []


def test_pull_up_is_found_through_a_series_resistor():
    fet = part("AO3400A", G=("GATE", "input"), D=("LOAD", "passive"), S=("GND", "passive"))
    chip = part("X", IO=("DRIVE", "bidirectional"))
    parts = {"Q1": fet, "U1": chip, "R1": two("100", "GATE", "DRIVE")}
    assert codes(parts) == ["gate_without_pull"]
    assert codes(parts | {"R2": two("100k", "DRIVE", "GND")}) == []


def test_supply_on_ground_is_wrong_unless_the_chip_runs_below_ground():
    chip = part("X", VDD=("GND", "power_in"), GND=("+3V3", "power_in"))
    assert codes({"U1": chip}).count("supply_reversed") == 2
    assert "supply_reversed" not in codes({"U1": part("X", VDD=("GND", "power_in"), GND=("-BATT", "power_in"))})


@pytest.mark.parametrize("minus,plus,crossed", [("USB_D-", "USB_D+", []), ("USB_D+", "USB_D-", ["crossed_pair"] * 2)])
def test_usb_lines_on_pins_the_symbol_does_not_name(minus, plus, crossed):
    chip = part("ESP32-C3-MINI-1", IO18=(minus, "bidirectional"), IO19=(plus, "bidirectional"))
    assert codes({"U1": chip}) == crossed


def test_buses_need_strong_pull_ups():
    chip = lambda: part("X", VDD=("+3V3", "power_in"), SDA=("SDA", "bidirectional"))
    parts = {"U1": chip(), "U2": chip(), "C1": two("1uF", "+3V3", "GND"), "C2": two("100nF", "+3V3", "GND")}
    assert codes(parts | {"R1": two("470k", "SDA", "+3V3")}) == ["i2c_weak_pullup"]
    assert codes(parts | {"R1": two("4.7k", "SDA", "+3V3")}) == []


def test_twin_chips_on_one_bus_need_different_addresses():
    chip = lambda a0: part("INA226", SDA=("SDA", "bidirectional"), SCL=("SCL", "input"), A0=(a0, "input"))
    pulls = {"R1": two("4.7k", "SDA", "+3V3"), "R2": two("4.7k", "SCL", "+3V3")}
    assert codes(pulls | {"U1": chip("GND"), "U2": chip("+3V3")}) == []
    assert codes(pulls | {"U1": chip("GND"), "U2": chip("GND")}) == ["i2c_same_address"]


def test_a_divider_counts_at_the_voltage_it_gives():
    chip = part("X", VDD=("+3V3", "power_in"), IN=("SENSE", "input"))
    parts = {"U1": chip, "C1": two("1uF", "+3V3", "GND"), "R1": two("100k", "SENSE", "+12V")}
    assert codes(parts | {"R2": two("22k", "SENSE", "GND")}) == []
    assert codes(parts | {"R2": two("100k", "SENSE", "GND")}) == codes(parts) == ["logic_level"]


@pytest.mark.parametrize("value,found", [("SMBJ15A", []), ("SMBJ5.0A", ["clamp_too_low"])])
def test_clamp_stands_off_the_supply_it_protects(value, found):
    clamp = part(value, "Device:D_Zener", K=("12V_RAW", "passive"), A=("GND", "passive"))
    assert codes({"D1": clamp}, {"rails": {"12V_RAW": [11.4, 12.6]}}) == found


def test_each_supply_input_needs_a_small_capacitor():
    chip = part("X", VCC=("+5V", "power_in"), AVCC=("+5V", "power_in"))
    parts = {"U1": chip, "C1": two("10uF", "+5V", "GND"), "C2": two("100nF", "+5V", "GND")}
    assert codes(parts) == ["shared_decoupling"]
    assert codes(parts | {"C3": two("100nF", "+5V", "GND")}) == []


def test_regulator_needs_an_output_capacitor():
    parts = {"U1": part("X", VIN=("+5V", "power_in"), VO=("+3V3", "power_out")), "C1": two("10uF", "+5V", "GND")}
    assert codes(parts | {"C2": two("100nF", "+3V3", "GND")}) == ["regulator_output"]
    assert codes(parts | {"C2": two("22uF", "+3V3", "GND")}) == []


def test_datasheet_rules_from_the_spec(tmp_path):
    (tmp_path / "sheet.txt").write_text("The chip select input must be tied to VCC through a resistor.")
    rule = {"pin": "~{CS}", "need": "pullup", "why": "needs a pull-up", "severity": "warning", "source": "sheet.txt",
            "quote": "chip select input must be tied to VCC"}
    chips = spec(str(tmp_path), {"chips": {"U1": [rule, rule | {"pin": "CS2", "quote": "words that are not there"}]}})
    parts = {"U1": part("X", **{"~{CS}": ("CS", "input")}), "U2": part("Y", OUT=("CS", "output"))}
    assert codes(parts | {"R1": two("10k", "CS", "+3V3")}, chips) == ["chip_rule_pin"]
    assert codes({"U1": parts["U1"]}, chips) == ["chip_rule", "chip_rule_pin"]
    unsure = "; ".join(circuit.unverified(circuit.Circuit(parts, chips), chips))
    assert "not found: U1.CS2" in unsure and unsure.count("U1.") == 1 and "chips: U2" in unsure
    chips["chips"]["U1"].append(rule | {"need": "volts", "range": [2.7, 5.5], "found": True})
    assert any("does not hold the number" in line and line.endswith(": U1.~{CS} volts")
               for line in circuit.unverified(circuit.Circuit(parts, chips), chips))
    for bad in ({"need": "magic"}, {"need": "capacitor"}):
        with pytest.raises(ValueError, match="need is one of"):
            spec(str(tmp_path), {"chips": {"U1": [rule | bad]}})


@pytest.mark.parametrize("count,severity,listed", [(198, "error", 0), (199, "error", 1), (499, "warning", 1)])
def test_a_list_that_kicad_cut_short_says_so(count, severity, listed):
    found = list(checks.cut_short([{"type": "track_width", "severity": severity}] * count))
    assert [f["severity"] for f in found] == [severity] * listed


def test_many_library_notes_do_not_hide_anything():
    assert not list(checks.cut_short([{"type": "lib_footprint_issues", "severity": "warning"}] * 199))


def test_release_finds_a_track_too_thin_for_its_current(board):
    spec(str(board.dir), {"loads": {"J2.1": 1}})
    layout = board.load()
    for track in layout.GetTracks():
        if track.GetNetname() == "VBUS" and track.Type() != pcbnew.PCB_VIA_T:
            track.SetWidth(int(0.15 * MM))
    board.save(layout)
    found = checks.check(str(board.dir), only=["simulation"])
    assert "track_overcurrent" in found["by_code"] and "track_overcurrent" not in checks.check(
        str(board.dir), only=["layout"])["by_code"]


def test_pads_come_from_the_board_before_the_library(board):
    design = circuit.Circuit(board.netlist(), {})
    name = design.parts["R1"]["footprint"]
    lost = lambda drawn: [f["refs"] for f in circuit.inspect(design, board, drawn) if f["code"] == "pin_without_pad"]
    assert ["R1"] not in lost({}) and ["R1"] in lost({("R1", name): {"1"}})


def test_shared_pin_names_are_not_crossed():
    chip = part("X", **{"PB12/I2SCK1": ("SDA", "bidirectional")})
    assert "crossed_pair" not in codes({"U1": chip})


@pytest.mark.parametrize("kind,first,second,result", [
    ("solder_mask_bridge", "Pad 1 [A] of U1 on F.Cu", "Zone [GND] on F.Cu", None),
    ("solder_mask_bridge", "Pad 1 [A] of U1 on F.Cu", "Pad 2 [B] of U1 on F.Cu", "warning"),
    ("copper_edge_clearance", "Segment on Margin", "Track [A] on F.Cu", None),
    ("copper_edge_clearance", "Segment on Edge.Cuts", "Pad 1 [A] of J1 on F.Cu", "warning"),
    ("copper_edge_clearance", "Segment on Edge.Cuts", "Track [A] on F.Cu", "error"),
    ("hole_to_hole", "NPTH pad of MH1", "NPTH pad of MH1", "warning"),
    ("hole_to_hole", "PTH pad 1 [A] of J1", "PTH pad 1 [B] of J2", "error")])
def test_factory_findings_that_do_not_stop_a_board(kind, first, second, result):
    found = {"type": kind, "description": "rule 'fab limit'", "items": [{"description": first},
                                                                       {"description": second}]}
    kept = checks.concerns_fab(found, [first, second])
    assert (("warning" if checks.tolerated(found) else "error") if kept else None) == result


@pytest.mark.parametrize("other,severity", [("J1", "warning"), ("J2", "error")])
def test_a_hole_next_to_its_own_parts_pad_is_a_warning(other, severity):
    items = [{"description": text, "pos": {"x": 0, "y": 0}} for text in ("Pad A1 [GND] of J1", f"NPTH pad of {other}")]
    found = {"type": "hole_clearance", "severity": "error", "description": "Hole clearance violation", "items": items}
    assert checks.from_kicad(found, (0, 0))["severity"] == severity


def test_newer_files_and_unknown_checks_are_refused(board):
    with pytest.raises(ValueError, match="No check"):
        checks.check(str(board.dir), only=["circuits"])
    board.pcb.write_text(board.pcb.read_text().replace('(generator_version "9.0")', '(generator_version "99.0")'))
    with pytest.raises(ValueError, match="KiCad 99"):
        checks.check(str(board.dir), only=["fab"])


def test_clean_board_has_no_errors_and_factories_differ(board):
    assert checks.check(str(board.dir), only=OFFLINE)["ok"]
    result = checks.check(str(board.dir), "pcbway", only=["fab"])
    assert {f["basis"] for f in result["findings"]} <= {checks.FABS["pcbway"]["limits"]["source"]}


def test_silkscreen_counts_near_a_pad_and_not_over_a_zone(board):
    def found(x, top, bottom):
        line = (f'(gr_line (start {x} {top}) (end {x} {bottom}) (stroke (width 0.15) (type solid)) '
                '(layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000001"))')
        board.pcb.write_text(f"{drawn.rstrip()[:-1]}{line}\n)", encoding="utf-8")
        return [f["message"] for f in checks.check(str(board.dir), only=["fab"], limit=999)["findings"]
                if "Segment on F.Silkscreen" in f["message"]]
    drawn = board.pcb.read_text(encoding="utf-8")
    assert found(101, 120, 125) == []
    near, = found(108.805, 106.04, 106.58)
    assert "jlcpcb limit clearance 0.1500 mm; actual 0.1000 mm" in near and "Pad 1 [CC1] of R1" in near


def test_a_check_that_cannot_run_is_never_a_pass(board, monkeypatch):
    def broken(home):
        raise RuntimeError("no kicad-cli")
    monkeypatch.setattr(checks, "erc", broken)
    result = checks.check(str(board.dir), only=["erc"])
    assert not result["ok"] and result["by_code"] == {"not_run": 1}


def test_dismissed_findings_come_back_and_open_connections_stay(board):
    found = checks.check(str(board.dir), only=["layout"])
    first = found["findings"][0]["id"]
    checks.dismiss(str(board.dir), first, "intended")
    after = checks.check(str(board.dir), only=["layout"])
    assert first not in [f["id"] for f in after["findings"]] and after["dismissed"] == 1
    assert checks.dismiss(str(board.dir), first) == {}
    with pytest.raises(ValueError):
        checks.dismiss(str(board.dir), "unconnected_items:GND@1.0,2.0", "no")


def test_review_refuses_made_up_names_and_marks_made_up_quotes(board):
    claim = {"severity": "error", "message": "Wrong supply", "refs": ["U1"], "source": "sheet.html"}
    (board.dir / "sheet.html").write_text("<p>The output needs a <b>22 uF</b> tantalum capacitor.</p>")
    with pytest.raises(ValueError, match="U99"):
        checks.review(str(board.dir), [claim | {"refs": ["U99"]}])
    kept = checks.review(str(board.dir), [claim | {"quote": "output needs a 22 uF tantalum"},
                                          claim | {"quote": "output needs a 47 uF tantalum"}, claim])["findings"]
    assert [f["basis"] for f in kept] == ["datasheet", "unverified", "unverified"]


def test_signature_needs_a_review_and_ends_with_a_change(board, monkeypatch):
    monkeypatch.setattr(checks, "supply_chain", lambda home: [])
    path = str(board.dir)
    assert not checks.sign_off(path)["signed"]
    checks.review(path, [])
    assert checks.sign_off(path)["signed"] and checks.signed(path)
    board.pcb.write_text(board.pcb.read_text() + "\n")
    assert not checks.signed(path)


@pytest.mark.parametrize("line,wrong", [
    ({"footprint": "C:C_0402_1005Metric", "package": "0402", "description": "100nF 16V X7R"}, 0),
    ({"footprint": "C:C_0402_1005Metric", "package": "0603", "description": "100nF 16V X7R"}, 1),
    ({"footprint": "C:C_0402_1005Metric", "package": "0402", "description": "1uF 16V X7R"}, 1)])
def test_order_number_must_match_the_part(board, monkeypatch, line, wrong):
    row = {"refs": ["C4"], "value": "100nF", "lcsc": "C1525", "mpn": "X"} | line
    monkeypatch.setattr(checks, "bom", lambda path: {"lines": [row], "problems": []})
    assert len(list(checks.supply_chain(board))) == wrong


@pytest.mark.parametrize("move,code", [(0, None), (0.5, "connector_inside"), (-0.5, "connector_outside")])
def test_usb_socket_sits_where_its_drawing_wants_the_edge(board, move, code):
    layout = board.load()
    layout.FindFootprintByReference("J1").Move(pcbnew.VECTOR2I(int(move * MM), 0))
    board.save(layout)
    found = [f["code"] for f in checks.check(str(board.dir), only=["layout"])["findings"] if "J1" in f.get("refs", ())]
    assert [c for c in found if c.startswith("connector")] == ([code] if code else [])


def test_socket_without_an_edge_in_its_footprint(tmp_path):
    """CopperIO once put this one 1 mm too far in. HRO's drawing has the edge 5.79 mm from the locating holes."""
    project = str(tmp_path / "x.kicad_pro")
    parts = {"J1": {"symbol": "Connector:USB_C_Receptacle_USB2.0_16P", "value": "USB",
                    "footprint": "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12"}}
    schematic(project, parts, {"GND": ["J1.GND"]})
    put = lambda **options: place(project, {"size": [40, 30]}, {"J1": {"edge": "right"} | options}, effort=0.1)
    look = lambda: checks.check(project, only=["layout"])
    unsure = lambda: any("J1 (locating holes" in line for line in look()["unverified"])
    placed = put()
    assert placed["edge_unknown"] == ["J1"] and "connector_inside" not in look()["by_code"] and unsure()
    x, y, *_ = placed["parts"]["J1"]
    put(at=[x - 0.5, y])
    assert next(f for f in look()["findings"] if f["code"] == "connector_inside")["severity"] == "error"
    spec(project, {"edges": {"J1": {"pad": "", "mm": 5.79}}})
    assert put()["edge_unknown"] == [] and "connector_inside" not in look()["by_code"] and not unsure()
    hole = next(p for p in Project(project).load().FindFootprintByReference("J1").Pads() if not p.GetNumber())
    assert (origin(Project(project).load())[0] + 40 * MM - hole.GetPosition().x) / MM == pytest.approx(5.79, abs=0.01)
