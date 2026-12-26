"""Run built firmware on an emulated chip, without the board."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

BOOTROM = "https://raw.githubusercontent.com/wokwi/rp2040js/f51207d8992266da29100434d5bd8d0aee61146d/demo/bootrom.ts"
RENODE = {"stm32f1": "stm32f103", "stm32f4": "stm32f4"}
CACHE = Path(os.environ.get("COPPERIO_CACHE", Path.home() / ".cache/copperio"))


def package(name):
    """Folder of a PlatformIO tool, installed the first time."""
    from .firmware import pio
    root = Path(os.environ.get("PLATFORMIO_CORE_DIR", Path.home() / ".platformio")) / "packages" / name
    if not root.is_dir():
        pio("pkg", "install", "-g", "-t", f"platformio/{name}", check=True)
    return root


# Windows can only interrupt every program of a console at once, so this runs the emulator in a console of its own.
WINDOWS = """import os, signal, subprocess, sys
signal.signal(signal.SIGINT, signal.SIG_IGN)
running = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stdout)
try:
    running.wait(float(sys.argv[1]))
except subprocess.TimeoutExpired:
    os.kill(0, signal.CTRL_C_EVENT)
    try:
        running.wait(5)
    except subprocess.TimeoutExpired:
        running.kill()
    sys.exit(99)"""


def capture(command, limit, folder):
    """Output of a program stopped after limit seconds, and whether it was."""
    path, command = folder / "console.txt", list(map(str, command))
    with path.open("wb") as out:
        plain = {"stdout": out, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "cwd": folder}
        if os.name == "nt":
            done = subprocess.run([sys.executable, "-c", WINDOWS, str(limit), *command], **plain,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
            stopped = done.returncode == 99
        else:
            running = subprocess.Popen(command, **plain)
            try:
                running.wait(limit)
                stopped = False
            except subprocess.TimeoutExpired:
                running.send_signal(signal.SIGINT)
                try:
                    running.wait(5)
                except subprocess.TimeoutExpired:
                    running.kill()
                    running.wait()
                stopped = True
    return path.read_text(encoding="utf-8", errors="replace"), stopped


def avr(hw, build, seconds, inputs, folder):
    def port(name):
        return ord(name[1]) - ord("A"), int(name[2:])
    command = [package("tool-simavr") / "bin/simavr", "-m", hw["chip"]["mcu"], "-f", int(hw["hz"] or 8e6)]
    for pin in (p for p in hw["pins"] if p["role"] == "led"):
        letter, bit = port(pin["port"])
        command += ["-at", f"{pin['part']}=trace@0x{0x22 + 3 * letter:x}/0x{1 << bit:x}"]
    command += ["-at", f"serial=ioirq@uar{int('u' in hw['chip']['mcu'])}/1"]
    rows = ["$timescale 1ns $end", "$scope module logic $end"]
    marks = [chr(33 + i) for i in range(len(inputs))]
    rows += [f"$var wire 1 {m} iog{i['port'][1]}_{port(i['port'])[1]} $end" for m, i in zip(marks, inputs)]
    rows += ["$upscope $end", "$enddefinitions $end", "$dumpvars", *(f"{int(i['idle'])}{m}" for m, i in zip(marks, inputs)), "$end"]
    events = sorted((round(t * 1e9), level, m) for m, i in zip(marks, inputs)
                    for t, level in ((0, i["idle"]), (i["from"], not i["idle"]), (i["to"], i["idle"]), (1e6, i["idle"])))
    rows += [f"#{max(t, 1000)}\n{int(level)}{m}" for t, level, m in events]
    (folder / "in.vcd").write_text("\n".join(rows) + "\n")
    command += ["-i", "in.vcd"] * bool(inputs) + ["-o", "out.vcd", build / "firmware.elf"]
    capture(command, seconds, folder)
    trace = (folder / "out.vcd").read_text() if (folder / "out.vcd").exists() else ""
    serial = "".join(chr(int(byte, 2)) for byte in re.findall(r"^b([01]+) ", trace, re.M))
    names = dict(re.findall(r"\$var wire +1 (\S) (\S+)", trace))
    levels, now = [], 0
    for line in trace.splitlines():
        if line.startswith("#"):
            now = int(line[1:]) / 1e9
        elif line[1:] in names and line[0] in "01":
            levels.append((now, names[line[1:]], line[0] == "1"))
    return serial, levels, []


def espressif(hw, build, seconds, inputs, folder):
    mcu = hw["chip"]["mcu"]
    name = "qemu-system-xtensa" if mcu == "esp32" else "qemu-system-riscv32"
    program = shutil.which(name, path=os.pathsep.join(filter(None, (os.environ.get("COPPERIO_QEMU"), os.environ["PATH"]))))
    if not program:
        raise RuntimeError(f"{name} is not installed. Take Espressif's build from https://github.com/espressif/qemu/releases "
                           "and put its bin folder on PATH or in COPPERIO_QEMU")
    size = (build / "bootloader.bin").read_bytes()[3] >> 4
    flash = bytearray(b"\xff" * (1 << 20 + size))
    for at, part in ((0x1000 if mcu == "esp32" else 0, "bootloader"), (0x8000, "partitions"), (0x10000, "firmware")):
        data = (build / f"{part}.bin").read_bytes()
        flash[at:at + len(data)] = data
    (folder / "flash.bin").write_bytes(flash)
    text, _ = capture([program, "-nographic", "-machine", mcu, "-icount", "3",
                       "-drive", "file=flash.bin,if=mtd,format=raw"], seconds + 6, folder)
    serial = re.split(r"entry 0x\w+\r?\n", text)[-1]
    return re.sub(r"qemu-system.*", "", serial), [], [
        "This emulator does not show pins and reads unpressed buttons with a pull-up as pressed",
        *(["press was not applied"] if any(
            i["from"] < i["to"] for i in inputs) else [])]


def raspberry(hw, build, seconds, inputs, folder):
    if not shutil.which("node"):
        raise RuntimeError("The RP2040 emulator needs Node.js 18 or later")
    home = CACHE / "rp2040js"
    if not (home / "node_modules/rp2040js").is_dir():
        home.mkdir(parents=True, exist_ok=True)
        subprocess.run([shutil.which("npm"), "install", "--prefix", str(home), "rp2040js@1.4.4"], check=True, capture_output=True)
    if not (home / "bootrom.ts").exists():
        with urllib.request.urlopen(BOOTROM, timeout=30) as reply:
            (home / "bootrom.ts").write_bytes(reply.read())
    text, stopped = capture(["node", Path(__file__).with_name("rp2040.mjs"), home, home / "bootrom.ts", build / "firmware.bin",
                             seconds, json.dumps(inputs)], 30 + 10 * seconds, folder)
    events = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    names = {p["port"]: p["part"] for p in hw["pins"] if p["role"] == "led"}
    levels = [(e["at"], names[e["port"]], e["high"]) for e in events if e.get("port") in names]
    return "".join(e.get("text", "") for e in events), levels, ["It ran out of time"] if stopped else []


def renode(hw, build, seconds, inputs, folder):
    root, leds = package("tool-renode"), [p for p in hw["pins"] if p["role"] == "led"]
    base = RENODE[hw["chip"]["mcu"][:7]]
    program = root / ("bin/Renode.exe" if os.name == "nt" else "renode")
    here, firmware = (str(p).replace(" ", "\\ ") for p in (folder, build / "firmware.elf"))
    wiring = [f'using "platforms/cpus/{base}.repl"', "", "dwt: Miscellaneous.DWT @ sysbus 0xE0001000", "    frequency: 16000000", ""]
    for p in leds:
        port, bit = f"gpioPort{p['port'][1]}", p["port"][2:]
        wiring += [f"{p['part']}: Miscellaneous.LED @ {port} {bit}", "", f"{port}:", f"    {bit} -> {p['part']}@0", ""]
    (folder / "board.repl").write_text("\n".join(wiring))
    uarts = ("usart1", "usart2", "usart3", *(("uart4", "uart5") if base == "stm32f4" else ()))
    script = ["mach create", f"machine LoadPlatformDescription @{here}/board.repl", f"sysbus LoadELF @{firmware}"]
    script += [f"sysbus.{u} CreateFileBackend @{here}/{u}.txt true" for u in uarts]
    script += [f"logLevel -1 sysbus.gpioPort{p['port'][1]}.{p['part']}" for p in leds]
    events = sorted([(0, i["port"], i["idle"]) for i in inputs] + [e for i in inputs if i["from"] < i["to"] for e in (
        (i["from"], i["port"], not i["idle"]), (i["to"], i["port"], i["idle"]))])
    now = 0
    for at, port, level in [*events, (seconds, None, None)]:
        if at > now:
            script.append(f'emulation RunFor "{at - now:g}"')
            now = at
        if port:
            script.append(f"sysbus.gpioPort{port[1]} OnGPIO {port[2:]} {str(level).lower()}")
    (folder / "run.resc").write_text("\n".join([*script, "quit", ""]))
    text, stopped = capture([program, "--disable-xwt", "-p", "-P", "0", "-e", f"include @{here}/run.resc"],
                            20 + 8 * seconds, folder)
    serial = "".join((folder / f"{u}.txt").read_text(errors="replace") for u in uarts if (folder / f"{u}.txt").exists())
    if "machine-0" not in text:
        raise RuntimeError(f"Renode did not run the firmware: {text[-1500:]}")
    levels = [(None, part, on == "True") for part, on in re.findall(r"\.(\w+): LED state changed to (\w+)", text)]
    return serial, levels, ["The clock setup is skipped, as the emulator does not model it", *(
        ["It ran out of time; the emulated I2C stalls when nothing answers"] if stopped else [])]


def backend(mcu):
    if mcu.startswith(("atmega", "attiny")):
        return avr
    return {"esp32": espressif, "esp32c3": espressif, "rp2040": raspberry}.get(mcu) or (renode if mcu[:7] in RENODE else None)


def emulate(hw, build, seconds, press):
    """(serial text, [(seconds or None, LED, lit)], notes)."""
    inputs = []
    for p in (p for p in hw["pins"] if p["role"] == "button"):
        start, end = press.get(p["part"], (0, 0))
        inputs.append({"port": p["port"], "idle": not p["active_high"], "from": start, "to": end})
    unknown = set(press) - {p["part"] for p in hw["pins"] if p["role"] == "button"}
    if unknown:
        raise ValueError(f"No button {', '.join(sorted(unknown))} on {hw['chip']['ref']}")
    with tempfile.TemporaryDirectory() as folder:
        serial, levels, notes = backend(hw["chip"]["mcu"])(hw, build.resolve(), seconds, inputs, Path(folder))
    high = {p["part"]: p["active_high"] for p in hw["pins"] if p["role"] == "led"}
    lit, changes = {}, []
    for at, part, level in levels:
        if (on := level == high[part]) != lit.get(part, False):
            lit[part] = on
            changes.append((at, part, on))
    return serial.replace("\r", ""), changes, notes
