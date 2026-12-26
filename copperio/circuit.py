"""Circuit mistakes that ERC cannot see, found in the netlist."""
import json
import re
from pathlib import Path

from .evidence import proven
from .kicad import child, children, finding, is_ground, nets_of, number, parse, pins_named
from .parts import footprint

CHIPS = json.loads((Path(__file__).parent / "chips.json").read_text(encoding="utf-8"))
VOLTAGE = re.compile(r"(?:VCC|VDD|V)?_?\+?(\d+)(?:V(\d+)|\.(\d+)V?|V)(?:A|D|_?(?:AON|SYS|IN|OUT|USB|BUS|REG|MCU|IO))?")
SUPPLY = re.compile(r"\+.*|(V_?(CC|DD|BAT|IN|SYS|BUS|USB)|AVCC|AVDD|DVDD|IOVDD|USB_?VBUS)\w*")
CROSSED = [({"SDA", "SDI"}, {"SCL", "SCK", "SCLK"}), ({"D+", "DP"}, {"D-", "DM", "DN"}), ({"CANH"}, {"CANL"}),
           ({"MISO"}, {"MOSI"})]
OUTPUTS = {"output", "bidirectional", "tri_state"}
ANALOG = re.compile("AVCC|AVDD|VDDA|VCCA")
NEEDS = {"ground": None, "driven": None, "open": None, "pullup": None, "pulldown": None, "capacitor": "least",
         "resistor": "ohms", "volts": "range"}
PROTECTION = re.compile(r"TVS|ESD|USBLC|SM[ABF]J?\d|SRV05|TPD\d|PRTR|RCLAMP|SP05|ZENER|VARISTOR", re.I)


class Circuit:
    def __init__(self, parts, spec):
        self.parts = {ref: part for ref, part in parts.items() if not part["dnp"]}
        self.nets = nets_of(self.parts)
        self.told = {ref: rules for ref, rules in spec.get("chips", {}).items() if ref in self.parts}
        self.known = {}
        for pin, volts in spec.get("sources", {}).items():
            self.name_voltage(*pin.split(".", 1), volts.get("volts") if isinstance(volts, dict) else volts)
        for ref, outputs in spec.get("regulators", {}).items():
            for regulator in outputs if isinstance(outputs, list) else [outputs]:
                self.name_voltage(ref, regulator.get("output", ""), regulator.get("volts"))

    def name_voltage(self, ref, pin, volts):
        pins = self.parts.get(ref, {}).get("pins", {})
        self.known |= {pins[n]["net"]: volts for n in pins_named(pins, str(pin)) if volts}

    def kind(self, ref):
        """R, C, L, D, Q, Y, J or U, whatever prefix the designer used."""
        prefix = re.match(r"[A-Z]*", ref)[0]
        return {"RN": "R", "FB": "L", "LED": "D", "X": "Y", "P": "J", "CN": "J", "USB": "J", "IC": "U",
                "JP": "SW", "SB": "SW", "S": "SW"}.get(prefix, prefix)

    def volts(self, net):
        if net in self.known:
            return self.known[net]
        name = net.rsplit("/", 1)[-1].upper()
        if is_ground(net):
            return 0
        match = VOLTAGE.fullmatch(name)
        if match:
            return float(f"{match[1]}.{match[2] or match[3] or 0}")
        return 5 if re.fullmatch(r"(USB_?)?VBUS|VUSB", name) else None

    def is_supply(self, net):
        if is_ground(net):
            return False
        return bool(self.volts(net)) or bool(SUPPLY.fullmatch(net.rsplit("/", 1)[-1].upper()))

    def pin(self, node):
        return self.parts[node[0]]["pins"][node[1]]

    def chip(self, ref):
        return f"{self.parts[ref]['symbol'].split(':')[-1]} {self.parts[ref]['value']}"

    def rules(self, ref):
        """What the chip's datasheet asks for, as (rule, pin numbers): CopperIO's own and those in the spec."""
        pins = self.parts[ref]["pins"]
        own = [(rule, [n for n, p in pins.items() if re.fullmatch(rule["pin"], p["name"])]) for rule in CHIPS
               if self.kind(ref) == "U" and re.search(rule["chip"], self.chip(ref), re.I)]
        return own + [(rule, pins_named(pins, rule["pin"])) for rule in self.told.get(ref, ())]

    def roles(self, ref, pin):
        """Fixed functions that a chip's pin has but its symbol may not name."""
        return [rule["role"] for rule, pins in self.rules(ref) if "role" in rule and pin in pins]

    def on(self, net, kind):
        return list(dict.fromkeys(ref for ref, _ in self.nets.get(net, ()) if self.kind(ref) == kind))

    def across(self, net, kind):
        """(ref, net on the other side) for every part of a kind that touches a net."""
        return [(ref, other) for ref in self.on(net, kind)
                for other in {p["net"] for p in self.parts[ref]["pins"].values()} - {net}]

    def reach(self, net):
        """Nets joined to this one through resistors, without passing through a supply or ground."""
        found, queue = {net}, [net]
        while queue:
            here = queue.pop()
            if here != net and (is_ground(here) or self.is_supply(here)):
                continue
            fresh = {other for _, other in self.across(here, "R")} - found
            found |= fresh
            queue += fresh
        return found - {net}

    def pulled(self, net, up=True):
        return any(self.is_supply(n) if up else is_ground(n) for n in self.reach(net) | {net})

    def supplies(self, ref):
        """Known voltages on a chip's power pins."""
        return {v for p in self.parts[ref]["pins"].values()
                if p["type"].startswith("power_in") and (v := self.volts(p["net"]))}

    def capacitors(self, net):
        """Capacitors from this net to ground, or to a net that some chip has on its ground pin."""
        return [ref for ref, other in self.across(net, "C")
                if is_ground(other) or any(self.pin(node)["name"] == "GND" for node in self.nets[other])]

    def crystals(self):
        """The two signal nets of every crystal; oscillators with a supply pin are left out."""
        found = {}
        for ref in filter(lambda r: self.kind(r) == "Y", self.parts):
            pins = [p for p in self.parts[ref]["pins"].values() if not is_ground(p["net"])]
            ends = sorted({p["net"] for p in pins if not p["net"].startswith("unconnected-")})
            if len(ends) == 2 and all(p["type"] == "passive" for p in pins) and not any(map(self.is_supply, ends)):
                found[ref] = ends
        return found

    def describe(self, node, net):
        ref, pin = node
        part = self.parts[ref]
        if len(part["pins"]) == 2:
            far = [p["net"] for n, p in part["pins"].items() if n != pin]
            return f"{ref} {part['value']} to {far[0]}"
        return f"{ref}.{pin} {part['pins'][pin]['name']}".rstrip()


def crossed_pairs(c):
    """A line named for one signal of a pair on a pin named for the other."""
    for net in c.nets:
        names = [net.rsplit("/", 1)[-1], *(c.pin(n)["name"] for n in c.nets[net]),
                 *(role for ref, pin in c.nets[net] for role in c.roles(ref, pin))]
        words = {word.rstrip("0123456789") for name in names for word in re.findall(r"[A-Z0-9]+[+-]?", name.upper())}
        for one, other in CROSSED:
            if words & one and words & other:
                yield finding("warning", "crossed_pair", f"{net} joins {'/'.join(sorted(words & one))} to "
                              f"{'/'.join(sorted(words & other))}; the two lines may be swapped",
                              dict(c.nets[net]), [net])


def regulator_voltage(c):
    """A fixed regulator whose part number states another voltage than the rail it feeds."""
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        part = c.parts[ref]
        stated = re.search(r"-(\d\.\d)$", part["value"])
        for net in {p["net"] for p in part["pins"].values() if p["type"] == "power_out"}:
            volts = c.volts(net)
            if stated and volts and abs(volts - float(stated[1])) > 0.05 * volts:
                yield finding("error", "regulator_voltage", f"{ref} {part['value']} feeds {net}", [ref], [net])


def supply_pins(c):
    """Pins whose own name contradicts the net they are on."""
    for ref, part in c.parts.items():
        returns = {p["net"] for p in part["pins"].values() if p["name"].upper() in ("GND", "AGND", "DGND", "PGND")}
        shifted = any(not is_ground(net) and not c.is_supply(net) for net in returns)
        for pin in part["pins"].values():
            net = pin["net"]
            if is_ground(net) and not shifted and re.fullmatch(
                    r"\+?(VCC|VDD|VBUS|VBAT|3V3|5V)", pin["name"].upper()) or net in returns and c.is_supply(net):
                yield finding("error", "supply_reversed", f"{ref} {pin['name']} is on {net}", [ref], [net])
        fed = {p["net"] for p in part["pins"].values() if p["type"] == "power_out"}
        for net in fed & {p["net"] for p in part["pins"].values() if re.fullmatch("VIN?|IN", p["name"].upper())}:
            yield finding("error", "regulator_loop", f"The input and output of {ref} are both on {net}", [ref], [net])


def polarity(part):
    """Nets on the anode and cathode of a two-pin diode, or None."""
    ends = {p["name"]: p["net"] for p in part["pins"].values()}
    return (ends["A"], ends["K"]) if ends.keys() == {"A", "K"} else None


def supply_capacitors(c):
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        wanted = {}
        for number_, pin in c.parts[ref]["pins"].items():
            if pin["type"] in ("power_in", "power_out") and pin["name"] != "FB" and pin["net"] and not is_ground(
                    pin["net"]):
                wanted.setdefault(pin["net"], []).append(pin["name"] or number_)
        for net, names in wanted.items():
            if not c.capacitors(net) and not c.on(net, "L") and not net.startswith("unconnected-"):
                yield finding("warning", "no_decoupling", f"{ref} {'/'.join(dict.fromkeys(names))} on {net} has no "
                              "capacitor to ground", [ref], [net],
                              fix="Add the datasheet's value, often 100 nF, at the pin")


def shared_capacitors(c):
    """Every chip needs a small capacitor of its own, and another where it has a separate analog supply."""
    for net, nodes in c.nets.items():
        users = {(node[0], bool(ANALOG.search(c.pin(node)["name"].upper()))) for node in nodes if not is_ground(net)
                 and c.kind(node[0]) == "U" and c.pin(node)["type"] == "power_in"
                 and not any(p["type"] == "power_out" for p in c.parts[node[0]]["pins"].values())}
        small = [r for r in c.capacitors(net) if (number(c.parts[r]["value"]) or 0) <= 1e-6]
        if 0 < len(small) < len(users):
            refs = sorted({ref for ref, _ in users})
            yield finding("warning", "shared_decoupling", f"{net} has {len(small)} capacitors of 1 uF or less for "
                          f"{len(users)} supply inputs", refs, [net], fix="Give each its own, often 100 nF, at the pin")


def regulator_output(c):
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        pins = c.parts[ref]["pins"].values()
        if not any(re.fullmatch("VIN?|IN", p["name"].upper()) for p in pins):
            continue
        for net in {p["net"] for p in pins if p["type"] == "power_out"}:
            sizes = [number(c.parts[r]["value"]) for r in c.capacitors(net)]
            if sizes and None not in sizes and sum(sizes) < 4.7e-7 and not c.on(net, "L"):
                yield finding("warning", "regulator_output", f"{ref} has only {sum(sizes) * 1e6:.2g} uF on its output "
                              f"{net}, so it may oscillate", [ref], [net], fix="Fit the output capacitor its datasheet "
                              "asks for, often 1 to 22 uF")


def grounded_reference(c):
    for ref in filter(lambda r: c.kind(r) == "U", c.parts):
        for pin in c.parts[ref]["pins"].values():
            if re.fullmatch(r"AREF|VREF\+?|(V?REF|VREF_)OUT", pin["name"].upper()) and is_ground(pin["net"]):
                yield finding("error", "reference_grounded", f"{ref} {pin['name']} is a voltage reference tied to "
                              f"{pin['net']}", [ref], [pin["net"]])


def transistor_gates(c):
    for ref in filter(lambda r: c.kind(r) == "Q", c.parts):
        pins = c.parts[ref]["pins"].values()
        source = {p["net"] for p in pins if p["name"].startswith("S")}
        drain = {p["net"] for p in pins if p["name"].startswith("D")}
        if any(map(is_ground, drain)) and not any(map(is_ground, source)):
            yield finding("warning", "transistor_backwards", f"{ref} has its drain on ground, so an N-channel part "
                          "conducts through its body diode at all times", [ref], source)
        for gate in {p["net"] for p in pins if re.fullmatch(r"G\d?", p["name"])}:
            nets = c.reach(gate) | {gate}
            others = [node for net in nets if not is_ground(net) and not c.is_supply(net)
                      for node in c.nets.get(net, ()) if node[0] != ref and c.kind(node[0]) not in ("R", "C")]
            held = nets & source or any(is_ground(n) or c.is_supply(n) for n in nets)
            if not others and not held:
                yield finding("error", "floating_gate", f"Nothing drives the gate of {ref}", [ref], [gate])
            elif not held and not any(c.pin(node)["type"] in ("output", "power_out") for node in others):
                yield finding("warning", "gate_without_pull", f"The gate of {ref} floats until its driver starts",
                              [ref], [gate], fix="Add a resistor from gate to source, for example 100k")


def i2c(c):
    for net, nodes in c.nets.items():
        named = re.search(r"(^|[^A-Z])(SDA|SCL)\d?$", net.upper()) or any(
            re.search(r"\b(SDA|SCL)\b", c.pin(n)["name"].upper()) for n in nodes)
        users = [n[0] for n in nodes if c.kind(n[0]) in ("U", "J")]
        if named and not re.search("SPI|MOSI|MISO|SCL?K", net.upper()) and len(set(users)) > 1 and not c.pulled(net):
            yield finding("warning", "i2c_without_pullup", f"I2C line {net} has no pull-up resistor", users, [net],
                          fix="Add 2.2k to 10k to the bus supply")
        ohms = [number(c.parts[r]["value"]) for r, far in c.across(net, "R") if c.is_supply(far)]
        rise = 0.8473 * 1e-11 * len(set(users)) / sum(1 / r for r in ohms) if ohms and all(ohms) else 0
        if named and rise > 1e-6:
            yield finding("warning", "i2c_weak_pullup", f"The pull-up on {net} is too weak: it rises in "
                          f"{rise * 1e6:.1f} us or more, and I2C allows 1 us", users, [net], fix="Use 2.2k to 10k")


def usb_c(c):
    for ref, part in c.parts.items():
        cc = {p["name"]: p["net"] for p in part["pins"].values() if p["name"] in ("CC1", "CC2")}
        if c.kind(ref) != "J" or len(cc) < 2:
            continue
        if cc["CC1"] == cc["CC2"]:
            yield finding("error", "usb_c_cc_joined", f"CC1 and CC2 of {ref} are joined; e-marked cables give no power",
                          [ref], [cc["CC1"]], fix="Give each CC pin its own 5.1k to ground")
            continue
        for name, net in cc.items():
            grounded = [r for r, far in c.across(net, "R") if is_ground(far)]
            values = [number(c.parts[r]["value"]) or 0 for r in grounded]
            if grounded and not any(4590 <= v <= 5610 for v in values):
                yield finding("error", "usb_c_cc_value", f"{ref} {name} needs 5.1k to ground, not "
                              f"{c.parts[grounded[0]]['value']}", [ref, *grounded], [net])
            elif not grounded and not c.on(net, "U") and not c.pulled(net):
                yield finding("error", "usb_c_cc_open", f"{ref} {name} has no 5.1k to ground, so a USB-C source "
                              "gives no power", [ref], [net], fix="Add 5.1k from the pin to ground")


def usb_surges(c):
    for ref, part in c.parts.items():
        nets = {p["net"] for p in part["pins"].values() if re.match(r"VBUS|D[+-PNM]", p["name"].upper())}
        if c.kind(ref) == "J" and "USB" in (part["symbol"] + part["footprint"]).upper() and nets and not any(
                PROTECTION.search(" ".join((c.parts[r]["symbol"], c.parts[r]["value"], c.parts[r]["footprint"])))
                for net in nets for r, _ in c.nets.get(net, ())):
            yield finding("warning", "no_surge_protection", f"USB connector {ref} has no surge protection", [ref],
                          sorted(nets), fix="Add a TVS diode or a USB ESD array beside the connector")


def crystals(c):
    for ref, ends in c.crystals().items():
        bare = [net for net in ends if not c.capacitors(net)]
        if bare:
            yield finding("warning", "crystal_load", f"Crystal {ref} has no load capacitor on {' or '.join(bare)}",
                          [ref], bare, fix="Add load capacitors unless the chip has them inside")
        large = [cap for net in ends for cap in c.capacitors(net) if (number(c.parts[cap]["value"]) or 0) > 1e-10]
        if large:
            yield finding("warning", "crystal_load", f"{', '.join(large)} on crystal {ref} exceed 100 pF, so it may "
                          "not start", [ref, *large], ends, fix="Use the crystal's load capacitance, often 10 to 30 pF")


def sinks(c, ref, net):
    """Whether a transistor pulls this net to ground."""
    ends = {p["name"][:1]: p["net"] for p in c.parts[ref]["pins"].values()}
    return any(ends.get(top) == net and is_ground(ends.get(bottom, "")) for top, bottom in ("DS", "CE"))


def led_current(c, ends):
    """Amps through an LED fed by one resistor from a known supply, or from a chip on one; 0 when unknown."""
    for ref, far in (found for net in ends if not (is_ground(net) or c.is_supply(net)) for found in c.across(net, "R")):
        ohms = number(c.parts[ref]["value"])
        volts = [v for v in (c.volts(end) for end in (*ends, far)) if v]
        volts += [v for u in c.on(far, "U") for v in c.supplies(u)]
        if ohms is not None and volts:
            return max(0, max(volts) - 1.8) / max(ohms, 0.1)
    return 0


def diodes(c):
    for ref, part in c.parts.items():
        ends = polarity(part) if c.kind(ref) == "D" else None
        if not ends:
            continue
        anode, cathode = ends
        led = "LED" in (part["symbol"] + part["value"] + part["footprint"]).upper()
        if c.is_supply(anode) and is_ground(cathode):
            yield finding("error", "diode_short", f"{ref} conducts straight from {anode} to ground" + (
                " with no series resistor" if led else "; it is probably reversed"), [ref], ends)
        elif not led and c.is_supply(anode) and any(sinks(c, q, cathode) for q in c.on(cathode, "Q")):
            yield finding("error", "diode_short", f"{ref} shorts {anode} to ground when "
                          f"{', '.join(c.on(cathode, 'Q'))} turns on; it is probably reversed", [ref], ends)
        elif led and is_ground(anode) and (c.is_supply(cathode) or c.pulled(cathode)):
            yield finding("error", "led_reversed", f"LED {ref} is reversed and never lights", [ref], ends)
        elif led and (amps := led_current(c, ends)) > 0.03:
            yield finding("warning", "led_current", f"LED {ref} would draw about {amps * 1000:.0f} mA", [ref], ends,
                          fix="Use a larger series resistor, or confirm the LED and its driver allow this")
        elif led and not any(c.on(net, "R") for net in ends if not (is_ground(net) or c.is_supply(net))):
            yield finding("warning", "led_without_resistor", f"LED {ref} has no series resistor", [ref], ends,
                          fix="Add one unless its driver limits the current")


def rating(part):
    """A capacitor's voltage rating from its value or a voltage field, None when the files do not say."""
    texts = [part["value"], *(v for k, v in part["fields"].items() if "volt" in k.lower())]
    return next((float(m[1]) for text in texts if (m := re.search(r"(\d+(?:\.\d+)?)\s*V", text))), None)


def capacitor_stress(c):
    for ref in filter(lambda r: c.kind(r) == "C", c.parts):
        part = c.parts[ref]
        if len(part["pins"]) != 2:
            continue
        first, second = (p["net"] for _, p in sorted(part["pins"].items()))
        polar = "Polarized" in part["symbol"] or "CP_" in part["footprint"]
        if polar and is_ground(first) and c.is_supply(second):
            yield finding("error", "capacitor_reversed", f"Polarized capacitor {ref} has its + pin on ground", [ref],
                          [first, second])
        volts = c.volts(first), c.volts(second)
        rated = rating(part)
        if None in volts or not rated:
            continue
        seen = abs(volts[0] - volts[1])
        if seen > 0.8 * rated:
            over = seen > rated
            yield finding("error" if over else "warning", "capacitor_voltage", f"{ref} is rated {rated:g} V and "
                          f"sees {seen:g} V", [ref], [first, second], fix="Use a rating of at least twice the voltage")


def logic_levels(c):
    for net, nodes in c.nets.items():
        if is_ground(net) or c.is_supply(net):
            continue
        chips = {n[0]: s for n in nodes if c.kind(n[0]) == "U" and (s := c.supplies(n[0]))
                 and not c.pin(n)["type"].startswith("power")}
        rails = {c.volts(far): ref for ref, far in c.across(net, "R") if c.volts(far)}
        for low, supply in chips.items():
            top = max(supply) + 0.4
            high = [ref for ref, other in chips.items() if min(other) > top and any(
                n[0] == ref and c.pin(n)["type"] in OUTPUTS for n in nodes)]
            source = high[0] if high else next((ref for volts, ref in rails.items() if volts > top), None)
            if source:
                yield finding("warning", "logic_level", f"{source} can put a higher voltage on {net} than {low}'s "
                              f"{max(supply):g} V supply", [source, low], [net],
                              fix="Shift the level, or confirm the pin tolerates it")


def pin_functions(home):
    """The alternate functions that the schematic's symbols give each pin: {symbol: {pin: names}}."""
    found = {}
    for path in home.dir.glob("**/*.kicad_sch"):
        text = path.read_text(encoding="utf-8")
        for symbol in children(child(parse(text), "lib_symbols", []), "symbol") if "(alternate " in text else ():
            found[str(symbol[1])] = {str(child(pin, "number")[1]): {str(a[1]) for a in children(pin, "alternate")}
                                     for unit in children(symbol, "symbol") for pin in children(unit, "pin")}
    return found


def misplaced_signals(c, home):
    """A bus line on a pin of the chip that cannot carry it, while another pin can."""
    functions = pin_functions(home)
    for net, nodes in c.nets.items():
        word = re.search(r"(?:^|[^A-Z])(SCK|MISO|MOSI|SDA|SCL)$", net.upper())
        for ref, pin in nodes if word else ():
            table, pins = functions.get(c.parts[ref]["symbol"], {}), c.parts[ref]["pins"]
            able = {p for p in pins if any(re.search(rf"(^|_){word[1]}$", name)
                                           for name in (*table.get(p, ()), *c.roles(ref, p)))}
            if able and pin not in able:
                yield finding("warning", "wrong_pin", f"{net} is on {ref} {pins[pin]['name']}, but its {word[1]} is on "
                              f"{', '.join(sorted(pins[p]['name'] for p in able))}", [ref], [net],
                              fix="Move it, unless the program drives this line itself")


def missing_pads(c, home):
    shapes = {}
    for ref, part in c.parts.items():
        name = part["footprint"]
        if name not in shapes:
            try:
                shapes[name] = {p.GetNumber() for p in footprint(name, str(home.dir)).Pads()}
            except (ValueError, OSError):
                shapes[name] = None
        lost = {n: p["net"] for n, p in part["pins"].items() if shapes[name] and n not in shapes[name]
                and not p["net"].startswith("unconnected-")}
        if lost:
            yield finding("error", "pin_without_pad", f"{ref} is on {name}, which has no pad for pin "
                          f"{', '.join(lost)}", [ref], dict.fromkeys(lost.values()))


def chip_rules(c):
    for ref in c.parts:
        for rule, pins in c.rules(ref):
            if not pins and rule in c.told.get(ref, ()):
                yield finding("error", "chip_rule_pin", f"The spec has a rule for {ref} {rule['pin']}, a pin that "
                              f"{ref} does not have", [ref], fix="Copy the pin's name from pinout")
            for pin in (c.parts[ref]["pins"][n] for n in pins if "need" in rule):
                if not meets(c, ref, pin["net"], rule):
                    yield finding(rule["severity"], "chip_rule", f"{ref} {pin['name']}: {rule['why']}", [ref],
                                  [pin["net"]], fix=f"See {rule['source']}")


def meets(c, ref, net, rule):
    need = rule["need"]
    if need == "ground":
        return is_ground(net)
    if need in ("driven", "open"):
        return (len(c.nets.get(net, ())) > 1) == (need == "driven")
    if need == "volts":
        return c.volts(net) is None or rule["range"][0] <= c.volts(net) <= rule["range"][1]
    if need == "pulldown":
        return c.pulled(net, up=False)
    if need == "pullup":
        return c.pulled(net) or c.on(net, "U") != [ref]
    if need == "capacitor":
        return any((number(c.parts[r]["value"]) or 0) >= rule["least"] for r in c.capacitors(net))
    low, high = rule["ohms"]
    return rule.get("unless_unused") and len(c.nets.get(net, ())) < 2 or not c.on(net, "J") and any(
        low <= (number(c.parts[r]["value"]) or 0) <= high for r in c.on(net, "R"))


RULES = [supply_capacitors, shared_capacitors, regulator_output, grounded_reference, usb_surges, supply_pins,
         crossed_pairs, regulator_voltage, transistor_gates, i2c, usb_c, crystals,
         diodes, capacitor_stress, logic_levels, chip_rules]


def inspect(design, home=None):
    if not design.parts:
        return [finding("warning", "not_run", "The circuit checks did not run: the design has no parts")]
    from_files = [*misplaced_signals(design, home), *missing_pads(design, home)] if home else []
    return [found for rule in RULES for found in rule(design)] + from_files


def unverified(c, spec):
    """What the files do not say, so no check could confirm it."""
    chips = [r for r in c.parts if c.kind(r) in ("U", "Q")]
    supplies = {p["net"] for r in chips for p in c.parts[r]["pins"].values() if p["type"].startswith("power_in")}
    drawn = [r for r in c.parts if c.parts[r]["symbol"].startswith("local:")]
    unrated = [r for r in c.parts if c.kind(r) == "C" and not rating(c.parts[r])]
    unordered = [r for r in c.parts if c.kind(r) not in ("H", "TP", "SW", "") and not any(
        c.parts[r]["fields"].get(k) for k in ("LCSC", "MPN", "Manufacturer Part Number", "Mfr. Part #"))]
    stated = [f"{kind}.{key}" for kind in ("sources", "loads", "regulators") for key in spec.get(kind, {})]
    told = [key for key, claim in spec.get("evidence", {}).items() if claim == "the user"]
    unruled = [r for r in c.parts if c.kind(r) == "U" and not c.rules(r)]
    unquoted = [f"{ref}.{rule['pin']}" for ref, rules in c.told.items() for rule in rules if not rule.get("found")]
    lists = {"No rules from the datasheet, so what the chip itself asks for was not checked; add them to the spec's "
             "chips": unruled,
             "Chip rules whose quote was not found": unquoted,
             "No order number, so the real part is unknown": unordered,
             "No voltage rating, so stress was not checked": unrated,
             "Supply voltage unknown; add it to the spec's sources or regulators": sorted(
                 n for n in supplies if c.volts(n) is None and not n.startswith("unconnected-")),
             "No datasheet link": [r for r in chips if "http" not in c.parts[r]["fields"].get("Datasheet", "")],
             "Pins and pads were typed in from a datasheet; compare them with its drawing": drawn,
             "Stated in the spec without evidence that was found": [k for k in stated if k not in proven(spec)],
             "Stated by the user, says the assistant": told}
    return [f"{why}: {', '.join(names)}" for why, names in lists.items() if names]
