import json
import os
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


@pytest.mark.skipif("COPPERIO_EMULATORS" not in os.environ, reason="each emulator is a large download")
@pytest.mark.parametrize("symbol,led,ground,shows_pins", [
    ("MCU_RaspberryPi:RP2040", "GPIO25", "GND", True), ("MCU_ST_STM32F1:STM32F103C8Tx", "PC13", "VSS", True),
    ("MCU_ST_STM32F4:STM32F405RGTx", "PC13", "VSS", True), ("RF_Module:ESP32-C3-WROOM-02", "IO7", "GND", False),
    ("RF_Module:ESP32-WROOM-32", "IO4", "GND", False)])
def test_every_emulator(tmp_path, symbol, led, ground, shows_pins):
    schematic(str(tmp_path), {"U1": {"symbol": symbol}, "R1": {"symbol": "Device:R", "value": "1k", "footprint": "0402"},
                              "D1": {"symbol": "Device:LED", "footprint": "0603"}},
              {"LED": [f"U1.{led}", "R1.1"], "LED_A": ["R1.2", "D1.A"], "GND": ["D1.K", f"U1.{ground}"]})
    make_firmware(str(tmp_path))
    ran = run_firmware(str(tmp_path), 3)
    assert "self-test" in ran["serial"] and "ready" in ran["serial"]
    if "RP2040" in symbol:
        (tmp_path / "firmware/src/main.cpp").write_text(
            '#include <Arduino.h>\n#include <hardware/watchdog.h>\n'
            'void setup() { Serial1.begin(115200); Serial1.println(watchdog_caused_reboot() ? "came back" : "first start");'
            ' watchdog_enable(300, false); }\nvoid loop() {}\n')
        assert run_firmware(str(tmp_path), 1)["serial"].startswith("first start\ncame back\n")
    assert not shows_pins or [line.split()[1] for line in ran["leds"]][:2] == ["on", "off"]
