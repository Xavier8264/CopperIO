"""Mistakes in what connects to what: buses, enables, clocks, feedback and connectors."""
import json
import re
from pathlib import Path

from .kicad import child, children, finding, is_ground, number, parse

VREF = {name: about["vref"] for name, about in json.loads(
    (Path(__file__).parent / "sim/regulators.json").read_text(encoding="utf-8")).items() if "vref" in about}
PROTECTION = re.compile(r"TVS|ESD|USBLC|SM[ABF]J?\d|SM712|SRV05|TPD\d|PRTR|RCLAMP|SP05|ZENER|VARISTOR", re.I)
SWITCH = r"SW\d?|LX\d?|PH|PHASE"
RESETS = r"N?RE?SE?TN?|N?RST|SHDN|SHUTDOWN|SD"


def pin_functions(home):
    """The alternate functions that the schematic's symbols give each pin: {symbol: {pin: names}}."""
    found = {}
    for path in home.dir.glob("**/*.kicad_sch"):
        text = path.read_text(encoding="utf-8")
        for symbol in children(child(parse(text), "lib_symbols", []), "symbol") if "(alternate " in text else ():
            found[str(symbol[1])] = {str(child(pin, "number")[1]): {str(a[1]) for a in children(pin, "alternate")}
                                     for unit in children(symbol, "symbol") for pin in children(unit, "pin")}
    return found


def offers(c, ref, pin, pattern):
    """Whether one of the pin's functions ends in the pattern."""
    names = (*c.functions.get(c.parts[ref]["symbol"], {}).get(pin, ()), *c.roles(ref, pin))
    return any(re.search(rf"(^|[_-])({pattern})$", name) for name in names)


def misplaced_signals(c):
    """A bus line on a pin of the chip that cannot carry it, while another pin can."""
    for net, nodes in c.nets.items():
        word = re.search(r"(?:^|[^A-Z])(SCK|MISO|MOSI|SDA|SCL|SWDIO|SWCLK)$", net.upper())
        for ref, pin in nodes if word else ():
            pins = c.parts[ref]["pins"]
            able = [p for p in pins if offers(c, ref, p, word[1])]
            if able and pin not in able:
                yield finding("warning", "wrong_pin", f"{net} is on {ref} {pins[pin]['name']}, but its {word[1]} is on "
                              f"{', '.join(sorted(pins[p]['name'] for p in able))}", [ref], [net],
                              fix="Move it, unless the program drives this line itself")


def crossed_uart(c):
    for net, nodes in c.nets.items():
        for ref, pin in nodes if re.search("TX|RX|UART", net.upper()) else ():
            sends, listens = offers(c, ref, pin, r"U?S?ART\d+_TX"), offers(c, ref, pin, r"U?S?ART\d+_RX")
            others = [n for n in nodes if n[0] != ref and c.kind(n[0]) == "U"]
            kind = "output" if sends else "input"
            if sends != listens and {c.pin(n)["type"] for n in others} == {kind}:
                yield finding("error", "uart_crossed", f"{net} joins an {kind} of {ref} to another {kind}",
                              [ref, *(n[0] for n in others)], [net], fix="Swap the two lines at one end")


def bus_lines(c):
    """The two nets of every RS-485 or CAN transceiver."""
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        pins = {p["name"].upper(): p["net"] for p in c.parts[ref]["pins"].values()}
        for one, other, sign in (("A", "B", "DE"), ("CANH", "CANL", "CANH")):
            if {one, other, sign} <= pins.keys():
                yield ref, (pins[one], pins[other])


def bus_termination(c):
    for ref, (one, other) in bus_lines(c):
        for r in (r for r, far in c.across(one, "R") if far == other):
            ohms = number(c.parts[r]["value"])
            if ohms is not None and not 50 <= ohms <= 150:
                yield finding("warning", "bus_termination", f"{r} terminates the bus of {ref} with "
                              f"{c.parts[r]['value']}; the cable needs about 120 ohm", [r, ref], [one, other])


def surges(c):
    buses = {net: ref for ref, nets in bus_lines(c) for net in nets}
    for ref in filter(lambda r: c.kind(r) == "J", c.parts):
        part = c.parts[ref]
        usb = "USB" in (part["symbol"] + part["footprint"]).upper()
        nets = {p["net"] for p in part["pins"].values() if p["net"] in buses
                or usb and re.match(r"VBUS|D[+-PNM]", p["name"].upper())}
        guards = (c.parts[r] for net in nets for r, _ in c.nets.get(net, ()))
        if nets and not any(PROTECTION.search(f"{p['symbol']} {p['value']} {p['footprint']}") for p in guards):
            yield finding("warning", "no_surge_protection", f"The lines of connector {ref} have no surge protection",
                          [ref], sorted(nets), fix="Add a TVS diode or an ESD array beside the connector")


def switched_off(c):
    """Enables and resets tied to the level that keeps the chip off."""
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        for pin in c.parts[ref]["pins"].values():
            name = re.sub(r"[~{}#/]|_N$", "", pin["name"].upper())
            low = name != pin["name"].upper() or name.startswith("N")
            grounded, high = is_ground(pin["net"]), c.is_supply(pin["net"])
            if re.fullmatch(r"(CHIP_)?EN\d?|ENABLE|DE", name) and (high if low else grounded) or (
                    low and grounded and re.fullmatch(RESETS, name)):
                yield finding("warning", "switched_off", f"{ref} {pin['name']} is tied to {pin['net']}, which keeps it "
                              "off", [ref], [pin["net"]], fix="Tie it to the other level, or confirm this is meant")


def converters(c):
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        pins = c.parts[ref]["pins"].values()
        switched = {p["net"] for p in pins if re.fullmatch(SWITCH, p["name"].upper())}
        for coil, net in (found for switch in switched for found in c.across(switch, "L")):
            text, sizes = c.parts[coil]["value"], [number(c.parts[r]["value"]) for r in c.capacitors(net)]
            if re.search(r"\dm?[mu]?H", text) and (number(text) or 0) > 4.7e-4:
                yield finding("warning", "inductor_value", f"{coil} is {text}, far above what {ref} is likely to use",
                              [coil, ref], [net], fix="Most need 0.47 to 100 uH; see the datasheet")
            if None not in sizes and sum(sizes) < 2e-6:
                yield finding("warning", "regulator_output", f"{net} has only {sum(sizes) * 1e6:.2g} uF beside {ref}'s "
                              "inductor", [ref, coil], [net], fix="Fit the capacitor the datasheet asks for, often "
                              "10 to 22 uF")
        vref = next((v for name, v in VREF.items() if re.search(name, c.chip(ref))), None)
        for net in {p["net"] for p in pins if p["name"].upper() in ("FB", "VFB")} if vref else ():
            legs = [(number(c.parts[r]["value"]), far, r) for r, far in c.across(net, "R")]
            bottom = [ohms for ohms, far, _ in legs if is_ground(far)]
            for ohms, far, r in legs:
                if c.volts(far) and ohms and len(bottom) == 1 and bottom[0]:
                    made = vref * (1 + ohms / bottom[0])
                    if abs(made - c.volts(far)) > 0.05 * c.volts(far):
                        yield finding("error", "feedback_voltage", f"{r} sets {ref}'s output to {made:.2f} V, not "
                                      f"{c.volts(far):g} V", [ref, r], [net, far])


def positive_feedback(c):
    for ref, part in c.parts.items():
        pins = {p["name"]: p["net"] for p in part["pins"].values()}
        outputs = [p["net"] for p in part["pins"].values() if p["type"] == "output"]
        if len(outputs) == 1 and pins.get("+") == outputs[0] != pins.get("-") and "Comparator" not in part["symbol"]:
            yield finding("error", "positive_feedback", f"The output of {ref} feeds its + input, so it latches", [ref],
                          outputs, fix="Swap the two inputs")


def crystal_pins(c):
    """A crystal on the pins of an oscillator made for another frequency range."""
    for crystal, ends in c.crystals().items():
        hertz = number(c.parts[crystal]["value"])
        for net in ends if hertz else ():
            for ref, pin in c.nets[net]:
                if offers(c, ref, pin, "OSC32_(IN|OUT)" if hertz > 1e5 else "OSC_(IN|OUT)"):
                    yield finding("error", "crystal_pins", f"{crystal} is {c.parts[crystal]['value']}, but "
                                  f"{ref} {c.pin((ref, pin))['name']} belongs to the "
                                  f"{'32 kHz' if hertz > 1e5 else 'fast'} oscillator", [crystal, ref], [net])


def shorted_switches(c):
    for ref in filter(lambda r: c.kind(r) == "SW", c.parts):
        nets = {p["net"] for p in c.parts[ref]["pins"].values()}
        if len(nets) == 2 and any(map(is_ground, nets)) and any(map(c.is_supply, nets)):
            yield finding("error", "switch_shorts_supply", f"{ref} shorts {' to '.join(sorted(nets))} when closed",
                          [ref], sorted(nets))


def thermistors(c):
    for ref in c.parts:
        nets = {p["net"] for p in c.parts[ref]["pins"].values()}
        if re.match(r"TH\d|NTC|RT\d", ref) and len(nets) == 2 and any(map(is_ground, nets)):
            net = next(n for n in nets if not is_ground(n))
            if len(c.nets[net]) > 1 and not c.on(net, "R") and not c.is_supply(net):
                yield finding("warning", "thermistor_divider", f"Thermistor {ref} has no resistor to divide against, "
                              f"so {net} does not follow the temperature", [ref], [net], fix="Add a resistor to the "
                              "supply unless the chip feeds the thermistor a current")


RULES = [misplaced_signals, crossed_uart, bus_termination, surges, switched_off, converters, positive_feedback,
         crystal_pins, shorted_switches, thermistors]
