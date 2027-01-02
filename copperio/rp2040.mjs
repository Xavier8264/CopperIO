// node rp2040.mjs <package folder> <bootrom.ts> <firmware.bin> <seconds> <presses>, run by emulator.py
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const [home, bootrom, firmware, seconds, inputs] = process.argv.slice(2);
const { ConsoleLogger, LogLevel, Simulator, USBCDC } = createRequire(`${home}/`)("rp2040js");
const rom = new Uint32Array(readFileSync(bootrom, "utf8").match(/0x[0-9a-f]{8}/gi).map(Number));
const presses = JSON.parse(inputs);
const say = (event) => console.log(JSON.stringify(event));
let sim, before = 0;
const now = () => before + sim.clock.nanos / 1e9;
const drive = () => presses.forEach(({ port, idle, from, to }) =>
  sim.rp2040.gpio[port].setInputValue(now() >= from && now() < to ? !idle : idle));

function start(flash, reason) {
  sim = new Simulator();
  const chip = sim.rp2040;
  chip.loadBootrom(rom);
  chip.logger = new ConsoleLogger(LogLevel.Error, false);
  chip.flash.set(flash);
  for (const uart of chip.uart) uart.onByte = (byte) => say({ text: String.fromCharCode(byte) });
  new USBCDC(chip.usbCtrl).onSerialData = (bytes) => say({ text: String.fromCharCode(...bytes) });
  chip.gpio.forEach((pin, port) => pin.addListener((state) => state < 2 && say({ at: now(), port, high: state === 1 })));
  const watchdog = chip.peripherals[0x40058];
  watchdog.reason = reason;
  watchdog.onWatchdogTrigger = () => {
    watchdog.alarm.enable = false; // else it fires forever without time moving on
    sim.stop();
    const at = now(), why = watchdog.reason;
    setTimeout(() => { before = at; start(chip.flash, why); });
  };
  drive();
  chip.core.PC = 0x10000000;
  sim.execute();
}
start(readFileSync(firmware), 0);
setInterval(() => (drive(), now() >= seconds && process.exit(0)), 1);
