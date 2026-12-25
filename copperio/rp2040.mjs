// node rp2040.mjs <package folder> <bootrom.ts> <firmware.bin> <seconds> <presses>, run by emulator.py
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const [home, bootrom, firmware, seconds, inputs] = process.argv.slice(2);
const { ConsoleLogger, LogLevel, Simulator, USBCDC } = createRequire(`${home}/`)("rp2040js");
const sim = new Simulator();
const chip = sim.rp2040;
const now = () => sim.clock.nanos / 1e9;
const say = (event) => console.log(JSON.stringify(event));
chip.loadBootrom(new Uint32Array(readFileSync(bootrom, "utf8").match(/0x[0-9a-f]{8}/gi).map(Number)));
chip.logger = new ConsoleLogger(LogLevel.Error, false);
chip.flash.set(readFileSync(firmware));
for (const uart of chip.uart) uart.onByte = (byte) => say({ text: String.fromCharCode(byte) });
new USBCDC(chip.usbCtrl).onSerialData = (bytes) => say({ text: String.fromCharCode(...bytes) });
chip.gpio.forEach((pin, port) => pin.addListener((state) => state < 2 && say({ at: now(), port, high: state === 1 })));
const presses = JSON.parse(inputs);
const drive = () => presses.forEach(({ port, idle, from, to }) =>
  chip.gpio[port].setInputValue(now() >= from && now() < to ? !idle : idle));
drive();
chip.core.PC = 0x10000000;
sim.execute();
setInterval(() => (drive(), now() >= seconds && process.exit(0)), 1);
