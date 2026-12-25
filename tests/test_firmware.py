import json
from pathlib import Path

import pytest

from copperio.firmware import build_firmware, make_firmware, run_firmware
from copperio.schematic import schematic

SENSOR = json.loads((Path(__file__).parents[1] / "examples/sensor.json").read_text())


def drawn(folder, swap=()):
    nets = {name: list(pins) for name, pins in SENSOR["nets"].items()}
    for net, old, new in swap:
        nets[net][nets[net].index(old)] = new
    schematic(str(folder), SENSOR["parts"], nets)
    return str(folder)


def codes(result):
    return {f["code"] for f in result["findings"]}


def test_pins_come_from_the_wiring(tmp_path):
    made = make_firmware(drawn(tmp_path))
    header = (tmp_path / "firmware/include/hardware.h").read_text()
    assert "LED_PIN = PIN_PD2" in header and '{"D1", LED_PIN, true}' in header
    assert made["crystal_hz"] == 8e6 and made["findings"] == []


def test_wiring_and_code_faults_are_found(tmp_path):
    project = drawn(tmp_path, [("SDA", "U2.27", "U2.28"), ("SCL", "U2.28", "U2.27")])
    assert "firmware_i2c_pins" in codes(make_firmware(project))
    code = tmp_path / "firmware/src/main.cpp"
    code.write_text("#include <Arduino.h>\nvoid setup() { pinMode(PIN_PB1, OUTPUT); }\nvoid loop() {}\n")
    assert "firmware_unwired_pin" in codes(make_firmware(project))
    assert code.read_text().startswith("#include <Arduino.h>")


def test_changing_framework_keeps_the_old_program(tmp_path):
    project = drawn(tmp_path)
    make_firmware(project)
    with pytest.raises(ValueError, match="does not run on"):
        make_firmware(project, "espidf")
    imported = tmp_path / "elsewhere"
    (imported / "src").mkdir(parents=True)
    (imported / "platformio.ini").write_text("[env:mine]\n")
    (imported / "src/main.cpp").write_text("// mine\n")
    make_firmware(project, source=str(imported))
    assert (tmp_path / "firmware/platformio.ini").read_text() == "[env:mine]\n"
    assert (tmp_path / "firmware/src/main.cpp").read_text() == "// mine\n"


def test_program_runs_on_an_emulated_chip(tmp_path):
    pytest.importorskip("platformio")
    project = drawn(tmp_path)
    make_firmware(project)
    ran = run_firmware(project, 3)
    assert "self-test" in ran["serial"] and "ready" in ran["serial"]
    assert [line.split(" at ")[0] for line in ran["leds"]] == ["D1 on", "D1 off"]
    (tmp_path / "firmware/src/main.cpp").write_text("void setup() { nothing(); }\nvoid loop() {}\n")
    assert "firmware_compile" in codes(build_firmware(project))
