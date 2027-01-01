import json
import math

import numpy as np
import pytest

from copperio.kicad import Project
from copperio.sim import electrical, ngspice
from copperio.sim.circuit import Circuit, fixed_volts, rail_volts


def part(value, pins, symbol="", footprint="", **fields):
    """pins: 'NAME:type=NET ...', numbered from 1."""
    numbered = {}
    for i, text in enumerate(pins.split(), 1):
        name, _, net = text.rpartition("=")
        name, _, kind = name.partition(":")
        numbered[str(i)] = {"net": net, "name": name, "type": kind or "passive"}
    return {"value": value, "footprint": footprint, "symbol": symbol, "fields": fields, "dnp": False, "pins": numbered}


@pytest.fixture
def board(tmp_path, monkeypatch):
    def make(netlist, /, **spec):
        monkeypatch.setattr(Project, "netlist", lambda self: netlist)
        (tmp_path / "copperio.json").write_text(json.dumps(spec))
        return str(tmp_path)
    return make


def codes(result):
    return sorted(f["code"] for f in result["findings"])


J5V = part("Conn", "=+5V =GND")
LDO = "Regulator_Linear:AMS1117-3.3"


def ldo(source="+5V", value="AMS1117-3.3"):
    return part(value, f"GND:power_in=GND VO:power_out=+3V3 VI:power_in={source}", LDO)


def load(net="+3V3"):
    return part("MCU", f"VDD:power_in={net} GND:power_in=GND PB0:bidirectional=OUT")


@pytest.mark.parametrize("net,volts", [("+3V3", 3.3), ("/pwr/VCC_1V8", 1.8), ("+12V", 12), ("-12V", -12), ("+3.3V", 3.3),
                                       ("VBUS", 5), ("3V3_EN", None), ("Net-(U1-5V)", None), ("SDA", None), ("+5V", 5), ("P3V3", 3.3)])
def test_rail_volts(net, volts):
    assert rail_volts(net) == volts


@pytest.mark.parametrize("name,volts", [("AMS1117-3.3", 3.3), ("L7805", 5), ("LM7912", -12), ("MCP1700-3302E", 3.3),
                                        ("TLV75533PDBV", 3.3), ("AP2112K-1.8", 1.8), ("LM2596S-5", 5), ("LP5907", None)])
def test_fixed_volts(name, volts):
    assert fixed_volts(name, None) == volts


def test_divider_and_heat(board):
    parts = {"J1": J5V, "R1": part("1k", "=+5V =MID"), "R2": part("4k", "=MID =GND")}
    circuit = Circuit(board(parts))
    op, = circuit.run("op")
    assert op.volts["MID"][0] == pytest.approx(4, rel=1e-3)
    assert op.watts["R2"][0] == pytest.approx(4e-3, rel=1e-3)
    assert sum(op.watts.values())[0] == pytest.approx(0, abs=1e-6)


def test_shunt_is_a_resistor_and_unknown_parts_are_named(board):
    parts = {"J1": J5V, "RS1": part("1k", "=+5V =MID", "Device:R"), "R2": part("4k", "=MID =GND"),
             "ZZ1": part("?", "=MID =GND")}
    circuit = Circuit(board(parts))
    assert float(circuit.run("op")[0].volts["MID"][-1]) == pytest.approx(4, rel=1e-3)
    assert any(line.startswith("ZZ1: left out") for line in circuit.unverified())


def test_fuse_smaller_than_the_load_opens(board):
    fused = lambda value: {"J1": J5V, "F1": part(value, "=+5V =OUT", "Device:Fuse"), "R1": part("25", "=OUT =GND", "", "2512")}
    assert "fuse_opens" in codes(electrical.simulate_circuit(board(fused("100mA"))))
    assert "fuse_opens" not in codes(electrical.simulate_circuit(board(fused("500mA"))))


def test_transient_that_stopped_early_is_not_a_result():
    vectors = {"x": np.array([0, 1e-4])}
    assert ngspice.finished("tran 0.01m 20m", vectors) is None
    assert ngspice.finished("tran 0.01m 0.1m", vectors) is vectors


def test_chip_with_its_own_regulator_still_drives_its_outputs(board):
    chip = part("MCU", "VDD:power_in=+3V3 VCORE:power_out=+1V1 GND:power_in=GND PB0:bidirectional=GATE", "")
    parts = {"J1": part("Conn", "=+3V3 =GND"), "U1": chip, "R1": part("100", "=+3V3 =LOAD", "Device:R"),
             "R2": part("100k", "=GATE =GND", "Device:R"), "Q1": part("NMOS", "G=GATE D=LOAD S=GND")}
    spec = {"sources": {"J1.1": 3.3}, "parts": {"Q1": {"rds_on": 0.05, "vgs": 3, "vth": 1}},
            "regulators": {"U1": {"input": "VDD", "output": "VCORE", "volts": 1.1, "dropout": 0.3}}}
    circuit = Circuit(board(parts, **spec), "full")
    assert float(circuit.run("op")[0].volts["LOAD"][-1]) < 0.1


def test_rc_start_and_response(board):
    parts = {"J1": J5V, "R1": part("1k", "=+5V =MID"), "C1": part("1uF", "=MID =GND")}
    path = board(parts)
    trace = electrical.simulate_circuit(path, test="response", nets=["MID"])["trace"]
    for hertz, gain in zip(trace["x"], trace["MID"]):
        assert gain == pytest.approx(1 / math.hypot(1, 2 * math.pi * hertz * 1e-3), rel=0.01, abs=1e-5)
    trace = electrical.simulate_circuit(path, nets=["MID"], milliseconds=10)["trace"]
    for ms, volts in zip(trace["x"], trace["MID"]):
        t = ms * 1e3
        expect = 5 * (t - 1 + math.exp(-t)) if t < 1 else 5 * (1 - (math.e - 1) * math.exp(-t))
        assert volts == pytest.approx(expect, abs=0.01)


def test_ldo_board_is_clean_and_asks(board):
    parts = {"J1": J5V, "U1": ldo(), "U2": load(), "C1": part("10uF 16V", "=+3V3 =GND")}
    result = electrical.simulate_circuit(board(parts))
    assert codes(result) == [] and [m["key"] for m in result["missing"]] == ["sources.J1.1", "loads.U2.VDD"]
    assert result["rails"]["+3V3"]["volts"] == pytest.approx(3.3)
    power = electrical.simulate_power(board(parts, sources={"J1.1": 5}, loads={"U2.VDD": {"typical": 0.1, "full": 0.4}}),
                                      load="full")
    assert power["hottest"]["U1"] == pytest.approx(0.4 * (5 - 0.02 - 3.3), rel=1e-3)
    assert power["missing"] == []
    regulator, = power["sources"]["J1 +5V"]["feeds"]
    assert regulator["makes"]["+3V3"][0]["part"] == "U2"


def test_loads_on_two_pins_of_one_rail_add_up(board):
    parts = {"J1": J5V, "U1": ldo(), "U2": part("MCU", "VDD:power_in=+3V3 VDDA:power_in=+3V3 GND:power_in=GND")}
    path = board(parts, sources={"J1.1": 5}, loads={"U2.VDD": 0.02, "U2.VDDA": 0.01})
    regulator, = electrical.simulate_power(path)["sources"]["J1 +5V"]["feeds"]
    assert regulator["makes"]["+3V3"][0]["amps"] == pytest.approx(0.03, rel=0.01)


def test_sagging_ldo_and_its_fix(board):
    parts = {"J1": part("Conn", "=VBATT =GND"), "U1": ldo("VBATT"), "U2": load()}
    path = board(parts, sources={"J1.1": 3.7}, loads={"U2.VDD": 0.3})
    result = electrical.simulate_circuit(path)
    assert codes(result) == ["rail_off_plan"]
    assert result["rails"]["+3V3"]["volts"] == pytest.approx(3.7 - 0.015 - 1.1, abs=0.01)
    assert codes(electrical.simulate_circuit(path, changes=result["findings"][0]["try"])) == []


def test_mos_ldo_holds_at_light_load(board):
    parts = {"J1": part("Conn", "=VBATT =GND"), "U1": ldo("VBATT", "AP2112K-3.3"), "U2": load()}
    assert codes(electrical.simulate_circuit(board(parts, sources={"J1.1": 3.4}, loads={"U2.VDD": 0.05}))) == []


def buck(r_top="31.6k"):
    return {"J1": part("Conn", "=+12V =GND"),
            "U1": part("TPS54331", "BOOT=B VIN:power_in=+12V EN=EN SS=SS VSENSE=FB COMP=C GND:power_in=GND PH=SW"),
            "L1": part("6.8uH", "=SW =+3V3"), "C1": part("47uF", "=+3V3 =GND"),
            "R1": part(r_top, "=+3V3 =FB"), "R2": part("10k", "=FB =GND"), "U2": load()}


def test_buck_regulates_through_its_divider(board):
    spec = {"sources": {"J1.1": 12}, "loads": {"U2.VDD": 1}, "regulators": {"U1": {"efficiency": 0.9}}}
    path = board(buck(), **spec)
    result = electrical.simulate_circuit(path)
    assert codes(result) == ["enable_floating"] and result["missing"] == []
    assert result["rails"]["+3V3"]["volts"] == pytest.approx(0.8 * 4.16, rel=2e-3)
    amps = result["sources"]["J1 +12V"]["amps"]
    assert amps == pytest.approx((3.328 + 0.05) / 0.9 / 12, rel=0.01)
    assert "rail_off_plan" in codes(electrical.simulate_circuit(board(buck("52.3k"), **spec)))


def boost(sync):
    pins = "VIN:power_in=VBATT SW=SW FB=FB GND:power_in=GND" + (" VOUT:power_out=+5V" if sync else "")
    parts = {"BT1": part("LiPo", "+=VBATT -=GND"), "U1": part("TPS61023" if sync else "MT3608", pins),
             "L1": part("1uH", "=VBATT =SW"), "C1": part("22uF", "=+5V =GND"), "U2": load("+5V"),
             "R1": part("732k", "=+5V =FB"), "R2": part("100k", "=FB =GND")}
    return parts if sync else parts | {"D1": part("SS34", "K=+5V A=SW", "Device:D_Schottky")}


@pytest.mark.parametrize("sync,volts", [(True, 0.595 * 8.32), (False, 0.6 * 8.32)])
def test_boost_and_battery_life(board, sync, volts):
    path = board(boost(sync), sources={"BT1.1": {"volts": 3.7, "full": 4.2, "empty": 3.0}}, battery_mah=2000,
                 loads={"U2.VDD": 0.2}, regulators={"U1": {"efficiency": 0.9}})
    result = electrical.simulate_circuit(path)
    assert codes(result) == [] and result["rails"]["+5V"]["volts"] == pytest.approx(volts, rel=3e-3)
    assert result["sources"]["BT1 VBATT"]["amps"] == pytest.approx(volts * 0.2 / 0.9 / 3.67, rel=0.02)
    power = electrical.simulate_power(path)
    assert power["battery"]["hours"] == pytest.approx(2 / (volts * 0.2 / 0.9 / 3.56), rel=0.03)
    assert power["hottest"]["U2"] == pytest.approx(volts * 0.2, rel=0.01)


@pytest.mark.parametrize("second,circuit,power", [
    (None, [], []), (3.0, [], ["battery_life_unknown"]),
    (2.4, ["sources_fight"], ["battery_life_unknown", "sources_fight"])])
def test_battery_sharing_its_rail_with_another_source(board, second, circuit, power):
    parts = {"BT1": part("CR2032", "=VBAT =GND"), "R1": part("100", "=VBAT =GND"), "J1": part("Conn", "=VBAT =GND")}
    path = board(parts, sources={"BT1.1": {"volts": 3.0, "ohms": 0.4, "full": 3.2, "empty": 1.8}, "J1.1": second},
                 battery_mah=1000)
    assert codes(electrical.simulate_circuit(path)) == circuit
    result = electrical.simulate_power(path)
    assert codes(result) == power and ("battery" in result) == (second is None)
    if second:
        unplug = next(f["try"] for f in result["findings"] if f["code"] == "battery_life_unknown")
        result = electrical.simulate_power(path, changes=unplug)
    assert result["battery"]["average_amps"] == pytest.approx(0.0249, rel=2e-3)
    assert result["battery"]["hours"] == pytest.approx(40.16, rel=1e-3)


def test_charging_and_negative_sources_do_not_fight(board):
    parts = {"J1": J5V, "R1": part("10", "=+5V =VBAT", "Device:R", "2512"), "BT1": part("LiPo", "=VBAT =GND"),
             "J2": part("Conn", "=-12V =GND"), "R2": part("1k", "=-12V =GND")}
    path = board(parts, sources={"J1.1": 5, "BT1.1": {"volts": 3.7, "full": 4.2, "empty": 3.0}, "J2.1": -12})
    assert codes(electrical.simulate_circuit(path)) == []
    assert codes(electrical.simulate_power(path)) == ["battery_life_unknown"]


@pytest.mark.parametrize("second,most,found", [(None, 1, []), (None, 0.1, ["regulator_overload"]), (-12.5, 1, ["sources_fight"] * 2)])
def test_negative_regulator(board, second, most, found):
    parts = {"J1": part("Conn", "=-15V =GND"), "U1": part("LM7912", "GND:power_in=GND VI:power_in=-15V VO:power_out=-12V"),
             "R1": part("100", "=-12V =GND", "", "2512"), "J2": part("Conn", "=-12V =GND")}
    path = board(parts, sources={"J1.1": -15, "J2.1": second}, regulators={"U1": {"max": most, "dropout": 1.1}},
                 parts={"R1": {"watts": 2}})
    assert codes(electrical.simulate_circuit(path)) == codes(electrical.simulate_power(path)) == found


@pytest.mark.parametrize("sign,chip", [(1, "LM7812"), (-1, "LM7912")])
def test_advice_when_a_rail_misses_its_plan(board, sign, chip):
    rail = "+12V" if sign > 0 else "-12V"
    parts = {"J1": part("Conn", "=VIN =GND"), "R1": part("1k", f"={rail} =GND"),
             "U1": part(chip, f"GND:power_in=GND VI:power_in=VIN VO:power_out={rail} EN:input=EN")}
    spec = {"sources": {"J1.1": 13 * sign}, "regulators": {"U1": {"dropout": 2, "enable_volts": -50}}}
    path = board(parts, **spec)
    fault, = electrical.simulate_circuit(path)["findings"][:1]
    assert f"needs {14 * sign} V in and gets {13 * sign} V" in fault["message"]
    assert fault["try"] == {"sources": {"J1.1": 14.1 * sign}}
    assert "rail_off_plan" not in codes(electrical.simulate_circuit(path, changes=fault["try"]))
    off = electrical.simulate_circuit(path, changes={"sources": {"J1.1": 15 * sign}, "regulators": {"U1": {"enable_volts": 50}}})
    assert "Check that U1 is enabled and supplied." in [f["fix"] for f in off["findings"]]


def test_one_chip_with_two_outputs(board):
    parts = {"J1": J5V, "U1": part("PMIC", "IN:power_in=+5V SW1=SW1 LDO:power_out=+1V8 GND:power_in=GND"),
             "L1": part("1uH", "=SW1 =+3V3"), "U2": load(), "U3": load("+1V8")}
    outputs = [{"input": "IN", "output": "SW1", "volts": 3.3, "efficiency": 0.9},
               {"input": "IN", "output": "LDO", "volts": 1.8, "dropout": 0.2}]
    power = electrical.simulate_power(board(parts, regulators={"U1": outputs}, loads={"U2.VDD": 1, "U3.VDD": 0.1}))
    assert codes(power) == []
    assert power["sources"]["J1 +5V"]["amps"] == pytest.approx(3.35 / 0.9 / 4.96 + 0.1, rel=0.01)


def test_led_fault_and_its_fix(board):
    parts = {"J1": J5V, "R1": part("47", "=+5V =A", footprint="R_0402_1005Metric"),
             "D1": part("RED", "K=GND A=A", "Device:LED")}
    path = board(parts)
    result = electrical.simulate_circuit(path)
    assert codes(result) == ["led_overcurrent", "resistor_overload"]
    assert codes(electrical.simulate_circuit(path, changes=result["findings"][0]["try"])) == []


def test_full_load_switches_transistor_on(board):
    parts = {"J1": J5V, "U1": ldo(), "U2": load(), "R1": part("100", "=OUT =G"), "R2": part("10k", "=G =GND"),
             "Q1": part("AO3400", "G=G S=GND D=DRAIN", "Transistor_FET:Q_NMOS_GSD"), "K1": part("Relay", "=+5V =DRAIN")}
    path = board(parts, loads={"U2.VDD": 0.01}, parts={"Q1": {"rds_on": 0.05, "vgs": 3.3}, "K1": {"ohms": 5}})
    assert electrical.simulate_power(path)["sources"]["J1 +5V"]["amps"] == pytest.approx(0.0103, abs=5e-4)
    full = electrical.simulate_power(path, load="full")
    assert full["sources"]["J1 +5V"]["amps"] == pytest.approx(1.0, abs=0.02)
    assert full["hottest"]["Q1"] == pytest.approx(0.05, rel=0.1)


@pytest.mark.parametrize("ref,value,number", [("C1", "CC0402_4.7UF_6.3V_20%_X5R", 4.7e-6), ("R1", "R0402_330R_1%", 330),
                                              ("R1", "R0603_4K7_5%", 4700), ("R1", "Treble", None)])
def test_values_inside_library_names(board, ref, value, number):
    found = Circuit(board({"J1": J5V, ref: part(value, "=+5V =GND")}))
    assert found.value(ref, found.parts[ref]) == (number and pytest.approx(number))


def test_capacitor_pin_and_dead_rail(board):
    parts = {"J1": J5V, "C1": part("10uF/4V", "=+5V =GND"), "U1": ldo(), "U2": load(), "R1": part("4k7", "=+5V =OUT"),
             "U3": load("+1V8")}
    assert codes(electrical.simulate_circuit(board(parts))) == ["capacitor_overvoltage", "pin_overvoltage", "rail_off_plan"]


def test_op_amp_gain_and_bandwidth(board):
    parts = {"J1": J5V, "U1": part("MCP6001", "=OUT V-:power_in=GND +:input=IN -:input=FB V+:power_in=+5V"),
             "R1": part("9k", "=OUT =FB"), "R2": part("1k", "=FB =GND"), "R3": part("49k", "=+5V =IN"),
             "R4": part("1k", "=IN =GND")}
    path = board(parts, parts={"U1": {"gbw_hz": 1e6}})
    assert electrical.simulate_circuit(path, nets=["OUT"])["nets"]["OUT"] == pytest.approx(1.0, rel=2e-3)
    trace = electrical.simulate_circuit(path, test="response", nets=["OUT"])["trace"]
    for hertz, gain in zip(trace["x"], trace["OUT"]):
        assert gain == pytest.approx(0.2 / math.hypot(1, hertz / 1e5), rel=0.03, abs=1e-3)


def test_maker_model(board, tmp_path):
    (tmp_path / "x.lib").write_text(".subckt HALF in out gnd\nE1 out gnd in gnd 0.5\n.ends\n")
    parts = {"J1": J5V, "R1": part("1k", "=OUT =GND"),
             "U1": part("HALF", "=GND =OUT =+5V", **{"Sim.Library": "x.lib", "Sim.Name": "HALF", "Sim.Pins": "1=gnd 2=out 3=in"})}
    assert electrical.simulate_circuit(board(parts), nets=["OUT"])["nets"]["OUT"] == pytest.approx(2.5, rel=1e-3)


def test_unverified_numbers_are_named(board):
    parts = {"J1": J5V, "U1": ldo(), "U2": load(), "D1": part("RED", "K=GND A=OUT", "Device:LED")}
    path = board(parts, sources={"J1.1": 5}, loads={"U2.VDD": 0.1}, evidence={"loads.U2.VDD": "the user"})
    named = electrical.simulate_circuit(path)["unverified"]
    assert "sources.J1.1: stated without evidence" in named and "vf = 2: assumed for D1" in named
    assert not any("loads.U2" in line for line in named)
    with pytest.raises(ValueError, match="U9"):
        electrical.simulate_circuit(path, changes={"regulators": {"U9": {}}})


def test_operating_point_that_does_not_converge_is_reached_in_time():
    """A 12 V buck to 4.96 V behind a reverse-polarity FET, cut down from a board whose rails all read 0 V."""
    lines = """
Vss ss 0 dc 1 pwl(0 0 1m 1)
.options savecurrents rshunt=1e10 itl1=500 method=gear
R9 n11 n9 0.05
B11 x11 0 V=(0.5+0.5*tanh(20*(v(n10)-1)))*(max(v(n10),0)*0.5*(1+tanh(1000*(4.96*v(ss)-v(n11)))))
V10s x11 n9 0
B13 n10 0 I=i(V10s)*v(n9)/(0.9*max(v(n10),1))
C37 n11 0 47u
R96 n38 n39 0.05
.model q99 pmos(vto=-1.5 kp=25.641)
M100 n38 n74 n10 n10 q99 w=1 l=1
V148 p 0 dc 12 pwl(0 0 1m 12)
R149 p n39 0.05
B161 n11 0 I=0.01*tanh(v(n11)/0.3)""".splitlines()[1:]
    op, = ngspice.run(lines, ["op"])
    assert op["v(n10)"][0] == pytest.approx(12, abs=0.1) and op["v(n11)"][0] == pytest.approx(4.96, abs=0.01)


def test_soft_started_supply_solves(board):
    """A P-channel FET held off by a PNP until its supply is back; ngspice gave up when both started switched on."""
    fet = lambda d, g, s: part("AO4407A", f"D={d} G={g} S={s}", "Transistor_FET:IRF7404", Description="P-Channel MOSFET")
    parts = {
        "J1": part("Conn", "=12V_IN =GND"), "Q1": fet("12V_IN", "GND", "+12V"), "Q2": fet("VM", "GATE", "+12V"),
        "Q3": part("SS8550", "B=BASE E=+12V C=GATE", Description="PNP"),
        "R1": part("100k", "=GATE =GND"), "R2": part("10k", "=BASE =+12V"), "R3": part("4.7k", "=+12V =BASE"),
        "U1": part("Buck", "VIN:power_in=+12V SW:power_out=SW GND:power_in=GND"), "L1": part("10uH", "=SW =+5V", "Device:L"),
        "D1": part("SS54", "K=SW A=GND", "Device:D_Schottky"),
        "U2": part("AP2112K-3.3", "VIN:power_in=+5V GND:power_in=GND VOUT:power_out=+3V3"),
        "U3": part("MCU", "VDD:power_in=+3V3 VREG_VIN:power_in=+3V3 VREG_VOUT:power_out=+1V1 GND:power_in=GND"),
        "J2": part("Conn", "=VM =GND"), "J3": part("Conn", "=+5V =GND")}
    rails = electrical.simulate_circuit(
        board(parts, sources={"J1.1": {"volts": 12, "amps": 5}}, loads={"J2.1": 0.4, "J3.1": 2.5, "U3.VDD": 0.03},
              parts={"Q1": {"rds_on": 0.013}, "Q2": {"rds_on": 0.013}}, rails={"VM": [11, 12.6]},
              regulators={"U1": {"input": "VIN", "output": "SW", "volts": 4.96, "max": 5, "efficiency": 0.9},
                          "U2": {"input": "VIN", "output": "VOUT", "volts": 3.3, "dropout": 0.4, "max": 0.6},
                          "U3": {"input": "VREG_VIN", "output": "VREG_VOUT", "volts": 1.1, "dropout": 0.3, "max": 0.1}}),
        milliseconds=5)["rails"]
    assert rails["VM"]["volts"] == pytest.approx(11.9, abs=0.2) and rails["+5V"]["volts"] == pytest.approx(4.96, abs=0.02)


@pytest.mark.parametrize("kind,gate,rail", [("NMOS", "+5V", "GND"), ("PMOS", "GND", "+5V")])
def test_transistor_passes_on_the_current_it_takes(board, kind, gate, rail):
    other = "+5V" if rail == "GND" else "GND"
    circuit = Circuit(board({"J1": J5V, "Q1": part(kind, f"D=OUT G={gate} S={rail}"), "R1": part("100", f"=OUT ={other}")}))
    op, = circuit.run("op")
    assert electrical.flow(op, "Q1", "OUT") == pytest.approx(-electrical.flow(op, "R1", "OUT"), rel=0.1)
    assert abs(electrical.flow(op, "R1", "OUT")) > 0.04


@pytest.mark.parametrize("farads,found", [("100u", []), ("10000u", ["rail_never_settles"])])
def test_slow_rail_gets_a_longer_look(board, farads, found):
    parts = {"J1": J5V, "R1": part("100", "=+5V =VSLOW"), "C1": part(farads, "=VSLOW =GND")}
    result = electrical.simulate_circuit(board(parts, rails={"VSLOW": [4.9, 5.1]}))
    assert codes(result) == found
    assert found or 20 < result["rails"]["VSLOW"]["settles_ms"] < 100
