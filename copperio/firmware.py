"""Firmware whose pins come from the schematic: write it, build it, run it on an emulated chip, flash it."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .emulator import backend, emulate
from .kicad import Project, finding, is_ground, nets_of, number

STARTERS = Path(__file__).parent / "starters"
RASPBERRY = "https://github.com/maxgerhardt/platform-raspberrypi.git"
# name in the part, chip, family, PlatformIO platform, PlatformIO board, Zephyr board
CHIPS = [
    (r"ESP32-?S2", "esp32s2", "esp", "espressif32", "esp32-s2-saola-1", "esp32s2_saola"),
    (r"ESP32-?S3", "esp32s3", "esp", "espressif32", "esp32-s3-devkitc-1", "esp32s3_devkitc/esp32s3/procpu"),
    (r"ESP32-?C3", "esp32c3", "esp", "espressif32", "esp32-c3-devkitm-1", "esp32c3_devkitm"),
    (r"ESP32-?C6", "esp32c6", "esp", "espressif32", "esp32-c6-devkitc-1", "esp32c6_devkitc/esp32c6/hpcore"),
    (r"ESP32", "esp32", "esp", "espressif32", "esp32dev", "esp32_devkitc/esp32/procpu"),
    (r"RP235\d", "rp2350", "rp2", RASPBERRY, "rpipico2", "rpi_pico2/rp2350a/m33"),
    (r"RP2040|Pico\b", "rp2040", "rp2", RASPBERRY, "rpipico", "rpi_pico"),
    (r"nRF52840", "nrf52840", "nrf", "nordicnrf52", "nrf52840_dk_adafruit", "nrf52840dk/nrf52840"),
    (r"nRF52832", "nrf52832", "nrf", "nordicnrf52", "adafruit_feather_nrf52832", "nrf52dk/nrf52832"),
    (r"SAMD21G18", "samd21g18a", "samd", "atmelsam", "zeroUSB", "arduino_zero"),
    (r"Arduino_Nano", "atmega328p", "avr", "atmelavr", "nanoatmega328", None),
    (r"ATmega32U4", "atmega32u4", "avr", "atmelavr", "leonardo", None),
    (r"ATmega(328PB?|2560|1284P|644P)", None, "avr", "atmelavr", None, None),
    (r"ATtiny(\d+)", None, "avr", "atmelavr", None, None),
    (r"STM32[A-Z]\d\w{3,}", None, "stm32", "ststm32", None, None),
]
FRAMEWORKS = {"arduino": {"esp", "rp2", "nrf", "samd", "avr", "stm32"}, "espidf": {"esp"},
              "zephyr": {"esp", "rp2", "nrf", "samd", "stm32"}, "micropython": {"esp", "rp2", "nrf", "samd", "stm32"},
              "circuitpython": {"esp", "rp2", "nrf", "samd", "stm32"}, "esphome": {"esp", "rp2"}}
# GPIO numbers of pins that a symbol may name by function only, from Espressif's datasheets.
JTAG = {"MTMS": 4, "MTDI": 5, "MTCK": 6, "MTDO": 7}
NAMED = {
    "esp32": {"SENSOR_VP": 36, "SENSOR_CAPP": 37, "SENSOR_CAPN": 38, "SENSOR_VN": 39, "TXD0": 1, "RXD0": 3, "U0TXD": 1,
              "U0RXD": 3, "MTMS": 14, "MTDI": 12, "MTCK": 13, "MTDO": 15},
    "esp32s2": {"TXD0": 43, "RXD0": 44, "USB_D-": 19, "USB_D+": 20},
    "esp32s3": {"TXD0": 43, "RXD0": 44, "U0TXD": 43, "U0RXD": 44, "USB_D-": 19, "USB_D+": 20, "MTCK": 39, "MTDO": 40,
                "MTDI": 41, "MTMS": 42, "XTAL_32K_P": 15, "XTAL_32K_N": 16},
    "esp32c3": {"U0TXD": 21, "U0RXD": 20, "XTAL_32K_P": 0, "XTAL_32K_N": 1, **JTAG},
    "esp32c6": {"TXD0": 16, "RXD0": 17, "U0TXD": 16, "U0RXD": 17, **JTAG},
}
STRAPS = {"esp32": {0, 2, 5, 12, 15}, "esp32s2": {0, 45, 46}, "esp32s3": {0, 3, 45, 46}, "esp32c3": {2, 8, 9},
          "esp32c6": {4, 5, 8, 9, 15}}
FLASH = {"esp32": range(6, 12), "esp32s2": range(27, 33), "esp32s3": range(27, 33), "esp32c3": range(12, 18),
         "esp32c6": range(24, 31)}
USB = {"esp32s2": (19, 20), "esp32s3": (19, 20), "esp32c3": (18, 19), "esp32c6": (12, 13)}
# Arduino pin numbers, from each core's own variant files.
LEONARDO = "PD2 PD3 PD1 PD0 PD4 PC6 PD7 PE6 PB4 PB5 PB6 PB7 PD6 PC7 PB3 PB1 PB2 PB0 PF7 PF6 PF5 PF4 PF1 PF0".split()
ZERO = ("PA11 PA10 PA14 PA9 PA8 PA15 PA20 PA21 PA6 PA7 PA18 PA16 PA19 PA17 PA2 PB8 PB9 PA4 PA5 PB2 PA22 PA23 PA12 PB10 "
        "PB11 PB3 PA27 PA28 PA24 PA25 PB22 PB23").split()
WIRE = {"atmega328p": ("PC4", "PC5"), "atmega328pb": ("PC4", "PC5"), "atmega32u4": ("PD1", "PD0"),
        "atmega2560": ("PD1", "PD0"), "atmega1284p": ("PC1", "PC0"), "atmega644p": ("PC1", "PC0"),
        "samd21g18a": ("PA22", "PA23")}


def port_of(chip, family, name):
    """What the chip calls a pin: 5 on Espressif and RP2, 'PB5' elsewhere, None when it is not a GPIO."""
    if family in ("esp", "rp2"):
        found = re.search(r"(?:GPIO|IO)(\d+)", name)
        return int(found[1]) if found else NAMED.get(chip, {}).get(name)
    if family == "nrf":
        found = re.search(r"P(\d)\.(\d+)", name)
        return found and f"P{found[1]}.{int(found[2])}"
    found = re.search(r"\bP([A-K])(\d+)", name) or re.match(r"([DA])(\d+)\b", name)
    return found and (f"P{found[1]}{int(found[2])}" if found[0][0] == "P" else found[0])


def written(chip, framework, port):
    """How that framework's source code writes the pin."""
    family = chip["family"]
    if family in ("esp", "rp2"):
        return {"espidf": f"GPIO_NUM_{port}", "circuitpython": f"microcontroller.pin.GPIO{port}",
                "esphome": f"GPIO{port}"}.get(framework, str(port))
    if framework == "circuitpython":
        letter, digits = (port[:2], port[3:]) if family == "nrf" else (port[:2], port[2:])
        return f"microcontroller.pin.{letter}{'_' if family == 'nrf' else ''}{int(digits):02}"
    if family == "nrf":
        return str(int(port[1]) * 32 + int(port[3:]))
    if framework == "micropython":
        return f'"{port[1:]}"' if family == "stm32" else f'"{port[:2]}{int(port[2:]):02}"'
    if port[0] != "P":
        return port.lstrip("D")
    table = {"atmega32u4": LEONARDO, "samd21g18a": ZERO}.get(chip["mcu"])
    if table:
        return str(table.index(port)) if port in table else None
    return f"PIN_{port}" if family == "avr" else port


def find_chip(parts, ref=None):
    found = []
    for name, part in parts.items():
        text = f"{part['symbol']} {part['value']} {part['footprint']} {' '.join(part['fields'].values())}"
        for pattern, mcu, family, platform, board, zephyr in CHIPS:
            match = re.search(pattern, text, re.I)
            if match and ref in (None, name) and name[0] not in "JRC":
                found.append({"ref": name, "mcu": mcu or match[0].lower(), "family": family, "platform": platform,
                              "board": board or (match[0] if family == "avr" else None), "zephyr": zephyr,
                              "text": text, "pins": len(part["pins"])})
                break
    if not found:
        raise ValueError(f"No microcontroller CopperIO can program{f' at {ref}' if ref else ''}; it knows ESP32, S2, S3, "
                         "C3, C6, RP2040, RP2350, STM32, nRF52832/840, SAMD21G18 and AVR ATmega/ATtiny")
    return max(found, key=lambda c: c["pins"])


def pio(*args, timeout=1800, check=False, protocol=None):
    try:
        done = subprocess.run([sys.executable, "-m", "platformio", *map(str, args)], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL,
                              env=os.environ | ({"PLATFORMIO_UPLOAD_PROTOCOL": protocol} if protocol else {}))
    except subprocess.TimeoutExpired as late:
        raise RuntimeError(f"PlatformIO took over {timeout} s; the first build downloads its compiler, try again") from late
    if "No module named platformio" in done.stderr:
        raise RuntimeError("PlatformIO is not installed: pip install 'copperio[firmware]'")
    if check and done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[-2000:])
    return done


def stm32_board(mcu):
    """The PlatformIO board whose chip matches the longest part of the marking, generic ones first."""
    boards = json.loads(pio("boards", "stm32", "--json-output", check=True).stdout)
    def match(board):
        same = os.path.commonprefix([board["mcu"].lower(), mcu.lower().replace("x", "")])
        return len(same), board["id"].startswith("generic"), "nucleo" in board["id"]
    best = max((b for b in boards if "arduino" in b["frameworks"]), key=match)
    if match(best)[0] < 11:
        raise ValueError(f"PlatformIO has no Arduino board with an {mcu.upper()}")
    return best


def read_hardware(parts, chip):
    """Each wired GPIO with its name, its neighbours and what it does."""
    nets = nets_of(parts)
    own = parts[chip["ref"]]["pins"]

    def across(ref, net):
        return next((p["net"] for p in parts[ref]["pins"].values() if p["net"] and p["net"] != net), "")

    def describe(net):
        """(refs met, the LED or button there and whether it is on when high) looking through one resistor."""
        refs, load = [], None
        for hop, through in [(net, None)] + [(across(r, net), r) for r, _ in nets[net] if r[0] == "R" and len(parts[r]["pins"]) == 2]:
            if not hop or through and (is_ground(hop) or len(nets[hop]) > 4):
                continue
            for ref, pin in nets[hop]:
                if ref in (chip["ref"], through) or ref in refs:
                    continue
                refs.append(ref)
                text = parts[ref]["symbol"] + parts[ref]["footprint"]
                if re.search(r"LED", text) and len(parts[ref]["pins"]) == 2:
                    anode = parts[ref]["pins"][pin]["name"].upper().startswith("A") or parts[ref]["pins"][pin]["name"] == "+"
                    load = ("led", ref, anode)
                elif re.search(r"SW_Push|Button|SW_SPST", text, re.I):
                    load = ("button", ref, not is_ground(across(ref, hop)))
        return refs, load

    def bus(net):
        words = [net.rsplit("/", 1)[-1]] + [parts[r]["pins"][p]["name"] for r, p in nets[net] if r != chip["ref"] and r[0] == "U"]
        for kind in ("SDA", "SCL"):
            if any(re.search(rf"(^|[^A-Z]){kind}\d?($|[^A-Z])", w.upper()) for w in words):
                return kind.lower()
        for kind, other in (("tx", "RXD?"), ("rx", "TXD?")):
            if re.search(rf"(^|_){kind.upper()}D?\d?$", words[0].upper()) or any(
                    re.fullmatch(other, w.upper()) for w in words[1:]):
                return kind
        return ""

    lines, names = [], set()
    for pad, pin in own.items():
        port, net = port_of(chip["mcu"], chip["family"], pin["name"]), pin["net"]
        if port is None or not net or len(nets.get(net, ())) < 2 or is_ground(net) or net.startswith("unconnected"):
            continue
        refs, load = describe(net)
        plain = net.rsplit("/", 1)[-1]
        if re.match(r"Net-\(|N\$|Net\d", plain):
            plain = load[1] if load else refs[0] if refs else pin["name"]
        name = re.sub(r"\W+", "_", plain.replace("+", "_P").replace("-", "_N") if plain[-1] in "+-" else plain).strip("_").upper()
        name = f"P{name}" if name[0].isdigit() else name
        name = f"{name}_{pad}" if name in names else name
        names.add(name)
        lines.append({"name": name, "port": port, "pad": pad, "net": net, "parts": refs, "bus": bus(net),
                      "role": load[0] if load else "", "part": load[1] if load else "",
                      "active_high": load[2] if load else None})
    return lines


def crystal(parts, chip):
    """Hz of the crystal on the chip's clock pins, None when it runs from its own oscillator."""
    clock = {p["net"] for p in parts[chip["ref"]]["pins"].values() if re.search(r"XTAL1|XIN|P[HF]0\b|OSC_IN", p["name"])}
    for ref, part in parts.items():
        if ref[0] in "YX" and clock & {p["net"] for p in part["pins"].values()} - {""}:
            return number(part["value"])
    return None


def pin_findings(chip, lines):
    found, mcu = [], chip["mcu"]
    for line in lines:
        port, name = line["port"], f"{line['net']} on {chip['ref']} pin {line['pad']}"
        refs = [chip["ref"], *line["parts"]]
        if mcu == "esp32" and isinstance(port, int) and port >= 34 and line["role"] == "led":
            found.append(finding("error", "firmware_input_only", f"{name}: GPIO{port} can only be an input, so it cannot "
                                 f"light {line['part']}", refs, fix="Move it to a GPIO below 34"))
        if port in FLASH.get(mcu, ()):
            found.append(finding("warning", "firmware_flash_pin", f"{name}: GPIO{port} runs the module's flash on most "
                                 "parts", refs, fix="Use another GPIO unless the datasheet says it is free"))
        if port in STRAPS.get(mcu, ()) and line["role"] == "led":
            found.append(finding("warning", "firmware_strap", f"{name}: GPIO{port} is read at reset to choose how the "
                                 f"chip starts, and {line['part']} pulls it", refs, fix="Use a GPIO that is not a strapping pin"))
    ports = {line["bus"]: line["port"] for line in reversed(lines) if line["bus"]}
    fixed = WIRE.get(mcu)
    if fixed and {"sda", "scl"} <= ports.keys() and (ports["sda"], ports["scl"]) != fixed:
        found.append(finding("error", "firmware_i2c_pins", f"I2C is wired to {ports['sda']} and {ports['scl']}, but the "
                             f"{mcu} has it on {fixed[0]} and {fixed[1]}", [chip["ref"]], fix="Swap or move SDA and SCL"))
    if chip["family"] == "rp2" and {"sda", "scl"} <= ports.keys() and (
            ports["sda"] % 2 or ports["scl"] % 4 != ports["sda"] % 4 + 1):
        found.append(finding("error", "firmware_i2c_pins", f"GPIO{ports['sda']} and GPIO{ports['scl']} are not an SDA and "
                             "SCL pair of one I2C block", [chip["ref"]], fix="Use an even GPIO for SDA and the next for SCL"))
    return found


def usb_wired(parts, chip):
    nets = nets_of(parts)
    return any(p["net"] and len(nets[p["net"]]) > 1 and (
        re.search(r"USB_?D[PM+-]|^D[+-]$", p["name"]) or p["name"] in ("PA11", "PA12") and "USB" in p["net"].upper()
        or port_of(chip["mcu"], chip["family"], p["name"]) in USB.get(chip["mcu"], ()) and re.search(r"USB|D[+-P]$", p["net"]))
        for p in parts[chip["ref"]]["pins"].values())


def options(hw):
    """platformio.ini lines this board needs beyond its platform, board and framework."""
    chip, lines, flags = hw["chip"], [], []
    family, mcu, uart = chip["family"], chip["mcu"], "tx" in hw["buses"]
    if family == "esp":
        size = re.search(r"-?[NH](\d+)(?:R(\d+))?", chip["text"].split("WROOM")[-1].split("MINI")[-1]) if re.search(
            "WROOM|MINI", chip["text"]) else None
        if size:
            lines += [f"board_upload.flash_size = {size[1]}MB", f"board_build.flash_size = {size[1]}MB"]
            hw["unverified"].append(f"{size[1]} MB of flash, read from the name of {chip['ref']}")
            if size[2] and mcu == "esp32s3":
                lines.append(f"board_build.arduino.memory_type = qio_{'opi' if int(size[2]) >= 8 else 'qspi'}")
                flags.append("-DBOARD_HAS_PSRAM")
        else:
            hw["unverified"].append(f"The flash size of {chip['ref']}: the usual size for its development board is assumed")
        if mcu in USB and hw["usb"] and not uart:
            flags += ["-DARDUINO_USB_CDC_ON_BOOT=1"] + ["-DARDUINO_USB_MODE=1"] * (mcu != "esp32s2")
    elif family == "avr" and "Arduino_Nano" not in chip["text"]:
        lines.append(f"board_build.f_cpu = {int(hw['hz'] or 8e6)}L")
        if chip["board"] != "leonardo":
            lines.append(f"board_hardware.oscillator = {'external' if hw['hz'] else 'internal'}")
    elif family == "stm32" and hw["usb"] and not uart:
        flags += ["-DUSBCON", "-DUSBD_USE_CDC"]
    return lines + ([f"build_flags = {' '.join(flags)}"] if flags else [])


def comment(line):
    does = {"led": f"lights when {'high' if line['active_high'] else 'low'}",
            "button": f"{'high' if line['active_high'] else 'low'} when pressed"}.get(line["role"])
    return ", ".join(filter(None, [" ".join(line["parts"]), does]))


def c_table(name, lines, row, end):
    return f"{name}[] = {{{', '.join([row(line) for line in lines] + [end])}}};"


def arduino_header(hw, say):
    family, buses = hw["chip"]["family"], hw["buses"]
    uart = {"tx", "rx"} <= buses.keys() and not hw["usb"]
    console = "Serial1" if family == "rp2" and uart else "Console" if family == "stm32" and uart else "Serial"
    wire = "Wire1" if family == "rp2" and buses.get("sda", {"port": 0})["port"] % 4 == 2 else "Wire"
    out = ["#pragma once", "#include <Arduino.h>", *["#include <Adafruit_TinyUSB.h>"] * (family == "nrf"),
           "#include <Wire.h>", "", f"#define CONSOLE {console}"]
    out += [f"#define BOARD_I2C {wire}"] * ({"sda", "scl"} <= buses.keys())
    out += ["", "namespace board {"]
    out += [f"constexpr int {p['name']}_PIN = {say(p['port'])};  // {comment(p)}" for p in hw["pins"]]
    out += ["", "struct Line { const char *part; int pin; bool active_high; };"]
    for title, role in (("LEDS", "led"), ("BUTTONS", "button")):
        out.append(c_table(f"constexpr Line {title}", [p for p in hw["pins"] if p["role"] == role], lambda p:
                           f'{{"{p["part"]}", {p["name"]}_PIN, {str(p["active_high"]).lower()}}}', "{nullptr, -1, false}"))
    setup = []
    if uart and family == "rp2":
        setup += [f"Serial1.setTX({buses['tx']['name']}_PIN);", f"Serial1.setRX({buses['rx']['name']}_PIN);"]
    pair = [f"{buses[k]['name']}_PIN" for k in ("sda", "scl") if k in buses]
    if len(pair) == 2:
        begin = {"esp": [f"Wire.begin({', '.join(pair)});"], "nrf": [f"Wire.setPins({', '.join(pair)});"]}.get(
            family, [f"{wire}.setSDA({pair[0]});", f"{wire}.setSCL({pair[1]});"] if family in ("rp2", "stm32") else [])
        setup += begin + [f"{wire}.begin();"] * (family != "esp")
    pins = f", SERIAL_8N1, {buses['rx']['name']}_PIN, {buses['tx']['name']}_PIN" if uart and family == "esp" else ""
    if console == "Console":
        out.append(f"inline Uart Console({buses['rx']['name']}_PIN, {buses['tx']['name']}_PIN);")
        out[out.index("#define CONSOLE Console")] = "#define CONSOLE board::Console"
    out += ["", "inline void begin() {", *(f"  {line}" for line in setup if line.startswith("Serial1")),
            f"  CONSOLE.begin(115200{pins});", *(f"  {line}" for line in setup if not line.startswith("Serial1")),
            "  for (const Line *l = LEDS; l->part; l++) {", "    pinMode(l->pin, OUTPUT);",
            "    digitalWrite(l->pin, !l->active_high);", "  }",
            "  for (const Line *l = BUTTONS; l->part; l++) pinMode(l->pin, l->active_high ? INPUT : INPUT_PULLUP);", "}",
            "}  // namespace board", ""]
    return "\n".join(out)


def espidf_header(hw, say):
    out = ["#pragma once", "#include <stdbool.h>", '#include "driver/gpio.h"', ""]
    out += [f"#define {p['name']}_PIN {say(p['port'])}  // {comment(p)}" for p in hw["pins"]]
    if {"sda", "scl"} <= hw["buses"].keys():
        out += ["", f"#define BOARD_SDA {hw['buses']['sda']['name']}_PIN", f"#define BOARD_SCL {hw['buses']['scl']['name']}_PIN"]
    out += ["", "typedef struct { const char *part; gpio_num_t pin; bool active_high; } board_line_t;"]
    for title, role in (("LEDS", "led"), ("BUTTONS", "button")):
        out.append(c_table(f"static const board_line_t BOARD_{title}", [p for p in hw["pins"] if p["role"] == role], lambda p:
                           f'{{"{p["part"]}", {p["name"]}_PIN, {str(p["active_high"]).lower()}}}', "{0}"))
    return "\n".join([*out, ""])


def zephyr_overlay(hw):
    family = hw["chip"]["family"]

    def spec(p):
        port, high = p["port"], p["active_high"] is not False
        node, pin = ((f"gpio{port // 32}" if family == "esp" else "gpio0", port % 32) if isinstance(port, int) else
                     (f"gpio{port[1]}", port[3:]) if family == "nrf" else
                     (f"{'gpio' if family == 'stm32' else 'port'}{port[1].lower()}", port[2:]))
        flags = "GPIO_ACTIVE_HIGH" if high else "GPIO_ACTIVE_LOW" + " | GPIO_PULL_UP" * (p["role"] == "button")
        return f"<&{node} {pin} ({flags})>"
    out = ["/ {", "\tzephyr,user {"]
    out += [f"\t\t{p['name'].lower().replace('_', '-')}-gpios = {spec(p)};" for p in hw["pins"]] + ["\t};"]
    for title, role, kind in (("board-leds", "led", "gpio-leds"), ("board-buttons", "button", "gpio-keys")):
        rows = [f'\t\t{p["part"].lower()} {{ gpios = {spec(p)}; label = "{p["part"]}"; }};' for p in hw["pins"] if p["role"] == role]
        if rows:
            out += [f"\t{title} {{", f'\t\tcompatible = "{kind}";', *rows, "\t};"]
    return "\n".join([*out, "};", ""])


def python_header(hw, say):
    circuit = hw["framework"] == "circuitpython"
    out = ["import microcontroller", ""] if circuit else []
    out += [f"{p['name']}_PIN = {say(p['port'])}  # {comment(p)}" for p in hw["pins"]] + [""]
    for title, role in (("LEDS", "led"), ("BUTTONS", "button")):
        rows = [f'("{p["part"]}", {p["name"]}_PIN, {p["active_high"]})' for p in hw["pins"] if p["role"] == role]
        out.append(f"{title} = [{', '.join(rows)}]")
    buses = hw["buses"]
    pair = f"({buses['sda']['name']}_PIN, {buses['scl']['name']}_PIN)" if {"sda", "scl"} <= buses.keys() else None
    out.append(f"I2C = {pair}")
    return "\n".join([*out, ""])


def esphome_yaml(hw, say):
    chip, name = hw["chip"], re.sub(r"[^a-z0-9-]+", "-", hw["name"].lower()).strip("-")
    out = ["esphome:", f"  name: {name}", ""]
    out += [f"esp32:\n  variant: {chip['mcu']}\n  framework:\n    type: esp-idf" if chip["family"] == "esp" else
            f"rp2040:\n  board: {chip['board']}", "", "logger:", ""]
    if {"sda", "scl"} <= hw["buses"].keys():
        out += ["i2c:", f"  sda: {say(hw['buses']['sda']['port'])}", f"  scl: {say(hw['buses']['scl']['port'])}", "  scan: true", ""]
    rows = {"led": [], "button": []}
    for p in hw["pins"]:
        pin = [f"      number: {say(p['port'])}", f"      inverted: {str(not p['active_high']).lower()}"]
        if p["role"] == "led":
            rows["led"] += ["  - platform: gpio", f"    name: {p['part']}", "    pin:", *pin]
        elif p["role"] == "button":
            rows["button"] += ["  - platform: gpio", f"    name: {p['part']}", "    pin:", *pin,
                               "      mode:", "        input: true", f"        pullup: {str(not p['active_high']).lower()}"]
    for title, role in (("switch", "led"), ("binary_sensor", "button")):
        out += [f"{title}:", *rows[role], ""] if rows[role] else []
    return "\n".join(out)


def emulated(hw):
    """Whether run_firmware can run this chip and framework."""
    return backend(hw["chip"]["mcu"]) and hw["framework"] in ("arduino", *["espidf"] * (hw["chip"]["family"] == "esp"))


def write_board(folder, hw):
    """The files that follow the board, rewritten every time."""
    def say(port):
        return written(hw["chip"], hw["framework"], port)
    note = f"Written by CopperIO from {hw['name']}; rewritten when the board changes, so put your code elsewhere."
    framework, chip = hw["framework"], hw["chip"]
    ini = ["[env:board]", f"platform = {chip['platform']}", f"board = {chip['board']}", f"framework = {framework}",
           "monitor_speed = 115200", *(["board_build.core = earlephilhower"] if chip["family"] == "rp2" else []), *options(hw), ""]
    if emulated(hw):
        ini += ["[env:emulator]", "extends = env:board", "build_flags = ${env:board.build_flags} -DEMULATED",
                *(["board_build.flash_mode = dio"] if chip["family"] == "esp" else []), ""]
    files = {
        "arduino": lambda: {"platformio.ini": "\n".join(ini), "include/hardware.h": f"// {note}\n{arduino_header(hw, say)}"},
        "espidf": lambda: {"platformio.ini": "\n".join(ini), "include/hardware.h": f"// {note}\n{espidf_header(hw, say)}"},
        "zephyr": lambda: {"app.overlay": f"/* {note} */\n{zephyr_overlay(hw)}"},
        "micropython": lambda: {"hardware.py": f"# {note}\n{python_header(hw, say)}"},
        "circuitpython": lambda: {"hardware.py": f"# {note}\n{python_header(hw, say)}"},
        "esphome": lambda: {f"{hw['name']}.yaml": f"# {note}\n{esphome_yaml(hw, say)}"},
    }[framework]()
    if framework == "arduino" and chip["family"] == "stm32":
        files["src/emulated.cpp"] = (f"// {note}\n#ifdef EMULATED\n#include <Arduino.h>\n"
                                     'extern "C" void SystemClock_Config(void) {}\n#endif\n')
    for name, text in {**files, "hardware.json": json.dumps(hw, indent=1)}.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")


CALLS = re.compile(r"\b(?:pinMode|digitalWrite|digitalRead|analogRead|analogWrite|attachInterrupt|ledcAttach|"
                   r"gpio_set_level|gpio_get_level|gpio_set_direction|Pin|DigitalInOut)\s*\(\s*([\w.]+)\s*(?:,\s*([\w.]+))?")


def code_findings(folder, hw):
    """Pins the code uses that the board does not wire, or wires to something else."""
    wired = {str(written(hw["chip"], hw["framework"], p["port"])): p for p in hw["pins"]}
    texts = {path: path.read_text(encoding="utf-8", errors="replace") for path in sorted(folder.rglob("*"))
             if path.suffix in (".c", ".cpp", ".h", ".ino", ".py") and ".pio" not in path.parts}
    constants = {}
    for text in texts.values():
        constants |= dict(re.findall(r"#define\s+(\w+)\s+([\w.]+)", text))
        constants |= dict(re.findall(r"(?:const|constexpr)\s+[\w ]*?(\w+)\s*=\s*([\w.]+)\s*;", text))
        constants |= dict(re.findall(r"^(\w+)\s*=\s*([\w.]+)\s*(?:#.*)?$", text, re.M))
    found = []
    for path, text in texts.items():
        for row, code in enumerate(text.splitlines(), 1):
            for name, mode in CALLS.findall(re.sub(r"//.*", "", code)):
                pin = constants.get(name, name)
                known = pin.isdigit() or re.fullmatch(r"(PIN_)?P[A-K]\d+|GPIO_NUM_\d+|A\d+", pin)
                where = f"{path.relative_to(folder)}:{row}"
                if known and pin not in wired:
                    found.append(finding("warning", "firmware_unwired_pin", f"{where} uses pin {pin}, which goes nowhere on "
                                         "the board", fix="Use a name from the board's pin list"))
                elif pin in wired and wired[pin]["role"] == "button" and mode.startswith("OUTPUT"):
                    found.append(finding("error", "firmware_drives_button", f"{where} drives pin {pin}, which {wired[pin]['part']} "
                                         "shorts when pressed", [wired[pin]["part"]], fix="Make it an input"))
    return found


def make_firmware(project: str, framework: str | None = None, chip: str | None = None, board: str | None = None,
                  source: str | None = None) -> dict:
    """Start or refresh the firmware project in <project>/firmware from the board's own wiring.

    The pin file (include/hardware.h, hardware.py, app.overlay or the .yaml) names every wired pin after its net and is
    rewritten each time; run this again when the board changes. The program beside it is written once, as a self-test
    that lights each LED, scans I2C (not when emulated) and reports buttons, and is yours to change. Pins the
    code uses are checked against the board.
    framework: arduino (default), espidf, zephyr, micropython, circuitpython or esphome. Changing it starts afresh and
    keeps the old project as firmware-<framework>. chip: which part, when there are several processors.
    board: a PlatformIO board id (Zephyr board for zephyr) instead of the one chosen for the chip.
    source: folder of a PlatformIO project to bring in; it keeps its own platformio.ini."""
    home = Project(project)
    folder, parts = home.dir / "firmware", home.netlist()
    saved = folder / "hardware.json"
    before = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
    framework = framework or before.get("framework", "arduino")
    if framework not in FRAMEWORKS:
        raise ValueError(f"framework must be one of {', '.join(FRAMEWORKS)}")
    chip = find_chip(parts, chip or before.get("chip", {}).get("ref"))
    if chip["family"] not in FRAMEWORKS[framework]:
        raise ValueError(f"{framework} does not run on the {chip['mcu']}")
    lines = read_hardware(parts, chip)
    hw = {"name": home.name, "framework": framework, "chip": chip, "hz": crystal(parts, chip),
          "usb": usb_wired(parts, chip), "buses": {p["bus"]: p for p in reversed(lines) if p["bus"]}, "pins": lines,
          "unverified": [f"{p['name']} is taken as I2C or serial from its name" for p in lines if p["bus"]]}
    if board:
        chip["board"] = chip["zephyr"] = board
    elif chip["family"] == "stm32" and framework in ("arduino", "zephyr"):
        found = stm32_board(chip["mcu"])
        chip["board"], chip["mcu"] = found["id"], found["mcu"].lower()
        hw["unverified"].append(f"Clock setup comes from PlatformIO's {found['id']}, not from this board's crystal")
        chip["zephyr"] = found["id"] if found["id"].startswith("nucleo") else None
    if framework == "zephyr" and not chip["zephyr"]:
        raise ValueError("Give board: the Zephyr board closest to yours")
    findings = pin_findings(chip, lines)
    missing = [p for p in lines if written(chip, framework, p["port"]) is None]
    findings += [finding("warning", "firmware_no_number", f"{p['net']}: the {framework} core has no number for {p['port']}",
                         [chip["ref"]]) for p in missing]
    hw["pins"] = [p for p in lines if p not in missing]
    if before and before["framework"] != framework:
        folder.rename(home.dir / f"firmware-{before['framework']}")
        if (home.dir / f"firmware-{framework}").exists():
            (home.dir / f"firmware-{framework}").rename(folder)
    if source:
        shutil.copytree(Path(source).expanduser(), folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".pio", ".git"))
    own_ini = (folder / "platformio.ini").read_text(encoding="utf-8") if source else None
    write_board(folder, hw)
    if own_ini:
        (folder / "platformio.ini").write_text(own_ini, encoding="utf-8")
    else:
        starter = STARTERS / framework
        for path in (p for p in starter.rglob("*") if p.is_file()):
            target = folder / path.relative_to(starter)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, target)
    findings += code_findings(folder, hw)
    pins = {p["name"]: f"{p['port']} (pin {p['pad']}): {comment(p)}" for p in hw["pins"]}
    return {"folder": str(folder), "framework": framework, "chip": f"{chip['ref']} {chip['mcu']}",
            "board": chip["zephyr"] if framework == "zephyr" else chip["board"], "crystal_hz": hw["hz"], "pins": pins,
            "findings": findings, "unverified": hw["unverified"],
            "next": {"zephyr": f"build_firmware, or west build -b {chip['zephyr']} {folder}",
                     "esphome": f"build_firmware to check it, then esphome run {folder / home.name}.yaml",
                     "micropython": "copy the .py files to the chip", "circuitpython": "copy the .py files to CIRCUITPY"}.get(
                         framework, "build_firmware, then run_firmware or flash_firmware")}


def opened(project):
    home = Project(project)
    folder = home.dir / "firmware"
    if not (folder / "hardware.json").exists():
        raise FileNotFoundError(f"{folder} has no firmware yet; run make_firmware first")
    return folder, json.loads((folder / "hardware.json").read_text(encoding="utf-8"))


def environment(folder, wanted):
    names = re.findall(r"^\[env:(.+?)\]", (folder / "platformio.ini").read_text(encoding="utf-8"), re.M)
    return wanted if wanted in names else names[0]


def build_firmware(project: str, emulator: bool = False) -> dict:
    """Compile the firmware, or check the Python and ESPHome kinds. Compiler errors come back as findings with file and
    line. The first build of a chip family downloads its compiler and can take several minutes.
    emulator: build the variant run_firmware uses."""
    folder, hw = opened(project)
    findings = code_findings(folder, hw)
    if hw["framework"] in ("micropython", "circuitpython"):
        for path in sorted(folder.glob("**/*.py")):
            try:
                compile(path.read_text(encoding="utf-8"), path.name, "exec")
            except SyntaxError as wrong:
                findings.append(finding("error", "firmware_compile", f"{path.name}:{wrong.lineno}: {wrong.msg}"))
        return {"findings": findings, "unverified": ["Only the syntax was checked; nothing was run"]}
    if hw["framework"] in ("zephyr", "esphome"):
        command = (["west", "build", "-p", "auto", "-b", hw["chip"]["zephyr"], str(folder), "-d", str(folder / ".build")]
                   if hw["framework"] == "zephyr" else ["esphome", "config", str(folder / f"{hw['name']}.yaml")])
        if not shutil.which(command[0]):
            raise RuntimeError(f"{command[0]} is not installed; run this where it is: {' '.join(command)}")
        done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        build = folder / ".build/zephyr"
    else:
        env = environment(folder, "emulator" if emulator else "board")
        done = pio("run", "-d", folder, "-e", env)
        build = folder / ".pio/build" / env
    text = done.stdout + done.stderr
    errors = list(dict.fromkeys(re.findall(r"^(\S+?:\d+(?::\d+)?: (?:fatal )?error: .+|.*undefined reference to .+)$", text, re.M)))
    findings += [finding("error", "firmware_compile", line) for line in errors[:20]]
    if done.returncode and not errors:
        findings.append(finding("error", "firmware_build", text.strip()[-1500:]))
    used = {kind.lower(): f"{int(a):,} of {int(b):,} bytes" for kind, a, b in
            re.findall(r"^(RAM|Flash):.*used (\d+) bytes from (\d+)", text, re.M)}
    files = [] if done.returncode else sorted(str(p) for s in ("bin", "hex", "elf", "uf2") for p in build.glob(f"*.{s}"))
    return {"findings": findings, **used, "files": files}


def run_firmware(project: str, seconds: float = 5, press: dict | None = None) -> dict:
    """Build the firmware and run it on an emulated chip: ATmega, ESP32, ESP32-C3, RP2040, STM32F1 and STM32F4 with
    Arduino, and the ESP32s with ESP-IDF. Gives the text it prints and when each LED changes. Only the processor is
    emulated: sensors and other parts on the board do not answer.
    press: {"SW1": [from, to]} holds a button between those seconds."""
    folder, hw = opened(project)
    if not emulated(hw):
        raise ValueError(f"CopperIO cannot emulate {hw['framework']} firmware on the {hw['chip']['mcu']}. It runs Arduino firmware "
                         "for ATmega, ESP32, ESP32-C3, RP2040, STM32F1 and STM32F4, and ESP-IDF on those two ESP32s")
    built = build_firmware(project, emulator=True)
    if any(f["code"] in ("firmware_compile", "firmware_build") for f in built["findings"]):
        return built
    env = environment(folder, "emulator")
    serial, changes, notes = emulate(hw, folder / ".pio/build" / env, seconds, press or {})
    return {"findings": built["findings"], "serial": serial[-8000:],
            "leds": [f"{part} {'on' if on else 'off'}{'' if at is None else f' at {at:.3f} s'}" for at, part, on in changes][:200],
            "unverified": [*notes, "Sensors and other parts were not emulated"]}


def flash_firmware(project: str, port: str | None = None, protocol: str | None = None, listen: float = 5) -> dict:
    """Put the firmware on the real board over USB or a programmer, then read what it prints.
    port: serial port, else the one found. protocol: a PlatformIO upload_protocol such as stlink, dfu, usbasp or picotool.
    listen: seconds of serial output to return."""
    folder, _ = opened(project)
    env = environment(folder, "board")
    done = pio("run", "-d", folder, "-e", env, "-t", "upload", *(["--upload-port", port] if port else []), protocol=protocol)
    if done.returncode:
        return {"findings": [finding("error", "firmware_upload", (done.stdout + done.stderr).strip()[-1500:])]}
    import serial
    from serial.tools.list_ports import comports
    port = port or next((p.device for p in comports() if p.vid), None)
    if not port or not listen:
        return {"findings": [], "serial": ""}
    with serial.Serial(port, 115200, timeout=listen) as line:
        return {"findings": [], "port": port, "serial": line.read(8000).decode(errors="replace")}


TOOLS = [make_firmware, build_firmware, run_firmware, flash_firmware]
