import copy
import json
from pathlib import Path

import pytest

from copperio import checks, steps
from copperio.circuit import Circuit
from copperio.kicad import Project
from copperio.plan import TOPICS, inspect, plan
from copperio.schematic import schematic
from copperio.spec import spec

EXAMPLES = Path(__file__).parents[1] / "examples"
SENSOR, PLAN = (json.loads((EXAMPLES / name).read_text()) for name in ("sensor.json", "sensor-plan.json"))
NOT_TESTED = "no check can test it"


def part(block, symbol="", value="", **pins):
    return {"value": value, "symbol": symbol, "footprint": "", "fields": {"Block": block}, "dnp": False, "pins": {
        str(i): {"name": name, "net": net, "type": kind} for i, (name, (net, kind)) in enumerate(pins.items(), 1)}}


def wire(block, symbol, value, a, b):
    return part(block, symbol, value, a=(a, "passive"), b=(b, "passive"))


MOTORS = {
    "J1": part("Supply", plus=("+12V", "passive"), minus=("GND", "passive")),
    "JP1": wire("E-stop", "", "", "+12V", "VM"),
    "U1": part("Motor 1", VM=("VM", "power_in"), GND=("GND", "power_in"), STEP=("STEP1", "input")),
    "U2": part("Motor 2", VM=("VM", "power_in"), GND=("GND", "power_in"), STEP=("STEP2", "input")),
    "R1": wire("Motor 2", "Device:R", "10k", "STEP2", "GND"),
    "U3": part("Brain", VDD=("+12V", "power_in"), GND=("GND", "power_in"), A=("STEP1", "output"), B=("STEP2", "output"))}
MOTOR_PLAN = {
    "brief": "Two motors",
    "boxes": {"Supply": {"does": "12 V comes in"}, "E-stop": {"does": "Cuts the motors"}, "Brain": {"does": "Thinks"},
              "Motors": {"does": "Turn", "areas": ["Motor 1", "Motor 2"]}},
    "links": [{"from": "Supply", "to": "E-stop", "power": "12 V"}, {"from": "E-stop", "to": "Motors", "power": "12 V"},
              {"from": "Supply", "to": "Brain", "power": "12 V"}, {"from": "Brain", "to": "Motors", "signal": "steps"}],
    "behavior": [{"says": "The E-stop cuts only the motors.",
                  "without": ["E-stop"], "off": ["Motors"], "on": ["Brain"]}]}


@pytest.fixture
def departures(tmp_path, monkeypatch):
    def run(change=lambda parts: None, planned=MOTOR_PLAN):
        parts, unsure = copy.deepcopy(MOTORS), []
        change(parts)
        monkeypatch.setattr(Project, "netlist", lambda self: parts)
        facts = {"plan": planned, "sources": {"J1.plus": 12}, "closed": ["JP1"],
                 "loads": {"U1.VM": 1, "U2.VM": 1, "U3.VDD": 0.1}}
        (tmp_path / "copperio.json").write_text(json.dumps(facts))
        home = Project(tmp_path)
        return [f["code"] for f in inspect(home, Circuit(parts, home.spec), unsure)]
    return run


def rewire(ref, pin, net):
    return lambda parts: parts[ref]["pins"][pin].update(net=net)


@pytest.mark.parametrize("change,codes", [
    (lambda parts: None, []),
    (rewire("U2", "1", "+12V"), ["plan_behavior"]),
    (lambda parts: parts.update(R9=wire("E-stop", "Device:R", "0", "+12V", "VM")), ["plan_behavior"]),
    (rewire("U2", "3", "NOWHERE"), ["plan_link"]),
    (lambda parts: parts.update(U9=part("Radio", VDD=("+12V", "power_in"))), ["plan_extra"]),
    (lambda parts: parts["JP1"]["fields"].update(Block="Supply"), ["plan_missing", "plan_link", "plan_link", "plan_behavior"]),
])
def test_a_design_that_leaves_the_plan_is_found(departures, change, codes):
    found = departures(change)
    assert set(found) == set(codes)


def test_a_planned_voltage_must_be_the_one_drawn(departures):
    links = [link | ({"power": "24 V"} if link["to"] == "Brain" else {}) for link in MOTOR_PLAN["links"]]
    assert departures(planned=MOTOR_PLAN | {"links": links}) == ["plan_link"]


def test_a_plan_is_drawn_and_says_what_is_still_open(tmp_path):
    project = str(tmp_path)
    assert len([gap for gap in plan(project)["to_settle"] if gap.startswith("Ask the user")]) == len(TOPICS)
    draft = plan(project, **PLAN)
    assert draft["to_settle"] == [] and any(g.startswith("Light: ") for g in draft["guesses"])
    assert not any("Runs the board" in g for g in draft["guesses"])
    page = Path(draft["page"]).read_text(encoding="utf-8")
    assert page.count("<rect") == 4 and page.count("marker-end") == 4 and "our guess" in page
    plan(project, questions={"place": {"ask": "Where <does> it live?"}})
    assert plan(project)["to_settle"] == ["Not answered: Where <does> it live?"]
    assert "Where &lt;does&gt; it live?" in Path(draft["page"]).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="not finished"):
        steps.approve(project, "plan")


@pytest.mark.parametrize("change,problem", [
    ({"links": [{"from": "Power", "to": "Moon", "signal": "x"}]}, "no box Moon"),
    ({"links": [{"from": "Power", "to": "Light"}]}, "either power or signal"),
    ({"boxes": {"Lamp": {"does": "x", "areas": ["Light"]}}}, "share the area")])
def test_a_plan_that_makes_no_sense_is_refused(tmp_path, change, problem):
    with pytest.raises(ValueError, match=problem):
        plan(str(tmp_path), **PLAN | change | ({"boxes": PLAN["boxes"] | change["boxes"]} if "boxes" in change else {}))


def test_an_approved_plan_binds_the_schematic(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "supply_chain", lambda home: [])
    project = str(tmp_path / "x.kicad_pro")
    plan(project, **PLAN)
    assert "Our guess: Light" in steps.question(project, "plan")
    assert steps.approve(project, "plan")["approved"]
    spec(project, {"sources": {"J1.VBUS": 5}, "loads": {"U2.VCC": 0.01, "U3.VDD": 0.001}})
    schematic(project, **SENSOR)
    found = checks.check(project, only=["schematic"])
    assert found["ok"] and sum(NOT_TESTED in line for line in found["unverified"]) == 1
    buzzer = {"R7": {"symbol": "Device:R", "value": "1k", "footprint": "0402", "block": "Buzzer"}}
    schematic(project, buzzer, {"BEEP": ["U2.1", "R7.1"], "GND2": ["R7.2"]}, merge=True)
    refused = steps.approve(project, "schematic")
    assert not refused["approved"] and {"plan_extra"} <= {f["code"] for f in refused["findings"]}
    with pytest.raises(ValueError, match="cannot be dismissed"):
        checks.dismiss(project, next(f["id"] for f in refused["findings"] if f["code"] == "plan_extra"), "fine")
    revised = plan(project, boxes={"Buzzer": {"does": "Beeps when it freezes", "by": "the user"}})
    assert revised["changed_since_approval"] == ["Added: Buzzer: Beeps when it freezes"]
    with pytest.raises(ValueError, match="Approve plan first"):
        steps.approve(project, "schematic")
    with pytest.raises(ValueError, match="own tools"):
        spec(project, {"plan": {}})
