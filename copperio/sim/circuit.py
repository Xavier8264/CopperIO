"""A SPICE circuit made from the project's netlist and spec."""
import json
import re
from pathlib import Path

import numpy as np

from .. import evidence
from ..kicad import Project, is_ground, kind_of, nets_of, number, pins_named
from . import ngspice

REGULATORS = json.loads((Path(__file__).parent / "regulators.json").read_text(encoding="utf-8"))
LED_VOLTS = {"RED": 2.0, "ORANGE": 2.0, "YELLOW": 2.1, "AMBER": 2.1, "GREEN": 2.2, "BLUE": 3.1, "WHITE": 3.1}
IN = r"[PA]?(VIN|IN|VI|VCC|INPUT)\d*"
OUT = r"(VOUT|OUT|VO|OUTPUT)\d*"
SWITCH = r"V?(SW|LX|PH|PHASE)\d*"
FEEDBACK = r"V?(FB|ADJ|SENSE)\+?"
ENABLE = r"(CHIP)?(EN|ENABLE|CE|ON|SHDN|ON/OFF)"
POWER = r"[PAD]?V(DD|CC|IN|BAT|BUS|SYS|IO|M|S)\w*"
PIN_OHMS = 40
RAMP = "pwl(0 0 1m {})"


def merged(base, extra):
    return base | {k: merged(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
                   for k, v in extra.items()}


def rail_volts(net):
    """The voltage a net's name states: +3V3, VCC_1V8, 12V, +3.3V or VBUS."""
    name = net.rsplit("/", 1)[-1].upper()
    if re.search(r"(^|_)(EN|PG|FB|OK|SENSE|FLT)(_|$)", name) or name.startswith(("NET-(", "UNCONNECTED-(")):
        return None
    if name.lstrip("+") in ("VBUS", "USB_VBUS", "VUSB"):
        return 5.0
    found = re.search(r"(?:^P?|[_V ])([+-]?)(\d{1,2})(?:\.(\d+)V|V(\d*))(?=_|$)", name)
    return found and float(f"{found[1]}{found[2]}.{found[3] or found[4] or 0}")


def clean(name):
    return re.sub(r"[~_]?\{|\}", "", name).upper()


def fixed_volts(name, rail):
    """The output voltage in a regulator's part number, such as -3.3, 7805, -3302 or TLV75533."""
    for pattern in (r"[-_ ](\d{1,2}\.\d+)", r"(\d)V(\d)", r"[-_ ](\d)(\d)0\d", r"TLV7\d\d(\d)(\d)"):
        if found := re.search(pattern, name):
            return float(".".join(found.groups()))
    if found := re.search(r"7(8|9)\w?(\d\d)", name):
        return float(found[2]) * (1 if found[1] == "8" else -1)
    if found := re.search(r"[-_ ](\d{1,2})V?\b", name):
        choices = [float(found[1]), float(found[1]) / 10]
        return choices[0] if len(found[1]) == 1 else min(choices, key=lambda v: abs(v - (rail or 3.3)))


class Circuit:
    def __init__(self, project, load="typical", changes=None):
        self.project = Project(project)
        self.spec = merged(self.project.spec, changes or {})
        self.full = load == "full"
        netlist = self.project.netlist()
        self.parts = {ref: p for ref, p in netlist.items() if not p["dnp"]}
        self.nets = nets_of(self.parts)
        grounds = [n for n in self.nets if is_ground(n)]
        if not grounds:
            raise ValueError("No ground net (GND, VSS or 0V) in the circuit")
        self.ground = max(grounds, key=lambda n: len(self.nets[n]))
        self.nodes = {net: f"n{i}" for i, net in enumerate(self.nets)} | {self.ground: "0"}
        self.lines = ["Vss ss 0 dc 1 " + RAMP.format(1), ".options savecurrents rshunt=1e10 itl1=500 method=gear"]
        self.flows, self.asks, self.assumed, self.sources, self.regulators = [], {}, {}, {}, []
        self.driven, self.done, self.leds, self.floating_enables = {self.ground}, set(), [], []
        self.left_out = []
        named = {*self.spec.get("regulators", {}), *self.spec.get("values", {}), *self.spec.get("closed", [])}
        stated = {key.partition(".")[0] for kind in ("sources", "pins", "loads") for key in self.spec.get(kind, {})}
        if off := sorted((named | stated) & (netlist.keys() - self.parts.keys())):
            raise ValueError(f"{', '.join(off)} {'are' if len(off) > 1 else 'is'} marked do not place (dnp), so not "
                             "simulated. Mark a part that you solder by hand as hand instead of dnp")
        if named - self.parts.keys():
            raise ValueError(f"Not in the circuit: {', '.join(sorted(named - self.parts.keys()))}")
        self.stated = {kind: {self.locate(key): v for key, v in self.spec.get(kind, {}).items()}
                       for kind in ("sources", "pins")}
        for ref, part in self.parts.items():
            stated = self.spec.get("regulators", {}).get(ref, {})
            for output in stated if isinstance(stated, list) else [stated]:
                self.regulator(ref, part, output)
        for ref, part in self.parts.items():
            if ref not in self.done:
                self.part(ref, part)
        self.supplies()
        self.loads()
        self.outputs()
        self.floating_enables = [(ref, net) for ref, net in self.floating_enables if net not in self.driven]

    def locate(self, key):
        """'U2.VDD' or 'U2.8' as (ref, net)."""
        ref, _, pin = key.partition(".")
        pins = self.parts.get(ref, {"pins": {}})["pins"]
        found = pins_named(pins, pin) or [n for n, info in pins.items() if clean(info["name"]) == pin.upper()]
        if not found:
            raise ValueError(f"No pin {key} in the circuit")
        return ref, pins[found[0]]["net"]

    def ask(self, key, question, used=None):
        self.asks[key] = {"key": key, "ask": question, "used": used}
        return used

    def missing(self):
        """The questions, with one for all parts of the same value."""
        grouped = {}
        for key, item in self.asks.items():
            ref = (key.split(".") + [""])[1]
            alike = re.sub(rf"\b{re.escape(ref)}\b", "#", f"{key} {item['ask']}") if ref else key
            grouped.setdefault(alike, item | {"refs": []})["refs"].append(ref)
        return [{k: v for k, v in item.items() if k != "refs" or len(v) > 1} for item in grouped.values()]

    def assume(self, key, value):
        self.assumed[key] = value
        return value

    def unverified(self):
        """Numbers assumed here, and numbers stated in the spec with no source under evidence."""
        def leaves(node, path):
            return [leaf for k, v in node.items() for leaf in leaves(v, f"{path}.{k}")] if isinstance(node, dict) else [
                leaf for v in node for leaf in leaves(v, path)] if isinstance(node, list) else [path]

        proven = tuple(f"{key}." for key in evidence.proven(self.spec))
        stated = dict.fromkeys(leaf for kind in ("sources", "loads", "regulators", "parts", "battery_mah", "air")
                               if kind in self.spec for leaf in leaves(self.spec[kind], kind))
        grouped = {}
        for key, value in self.assumed.items():
            ref, _, name = key.partition(".")[2].rpartition(".")
            grouped.setdefault(f"{name or key} = {value:g}", []).append(ref)
        return [f"{key}: stated without evidence" for key in stated if not f"{key}.".startswith(proven)] + [
            f"{what}: assumed" + (f" for {', '.join(refs[:12])}{' ...' if refs[12:] else ''}" if refs[0] else "")
            for what, refs in grouped.items()] + [
            f"{ref}: left out, as {ref} does not say what kind of part it is" for ref in self.left_out]

    def verdict(self, faults):
        return {"findings": faults, "missing": self.missing(), "unverified": self.unverified()}

    def stat(self, ref, key, default=None, question=None):
        stated = self.spec.get("parts", {})
        value = (stated.get(ref) or stated.get(self.parts[ref]["value"], {})).get(key)
        if value is None:
            if question:
                return self.ask(f"parts.{ref}.{key}", question, default)
            return default if default is None else self.assume(f"parts.{ref}.{key}", default)
        return value

    def value(self, ref, part):
        text = self.spec.get("values", {}).get(ref, part["value"])
        found = number(text)
        if found is None:
            unit = r"_(\d+(?:\.\d+)?[PNU])F(?=_|$)" if ref[0] == "C" else r"_(\d+(?:\.\d+)?[RKM]\d*)(?=_|$)"
            inside = re.search(unit, text.upper())
            found = inside and number(inside[1].lower() if ref[0] == "C" else inside[1])
        return self.ask(f"values.{ref}", f"What is the value of {ref} ({text or 'blank'})?") if found is None else found

    def net(self, part, pattern):
        return next((i["net"] for i in part["pins"].values()
                     if i["net"] and re.fullmatch(pattern, clean(i["name"]))), None)

    def ground_of(self, ref):
        return next((i["net"] for i in self.parts[ref]["pins"].values() if is_ground(i["net"])), self.ground)

    def add(self, ref, kind, a, b, text, current=None, weak=False):
        """An element from net a to net b, and the current it carries through the part."""
        name = f"{kind}{len(self.lines)}"
        self.lines.append(f"{name} {self.nodes.get(a, a)} {self.nodes.get(b, b)} {text}")
        self.flow(ref, a, b, f"i(@{name}[{current or 'i'}])")
        if not weak:
            self.driven |= {a, b}
        return name

    def flow(self, ref, a, b, vector):
        self.flows += [(ref, net, sign, vector.lower()) for net, sign in ((a, 1), (b, -1)) if net in self.nets]

    def two(self, part):
        nets = list(dict.fromkeys(i["net"] for i in part["pins"].values() if i["net"]))
        return nets if len(nets) == 2 else None

    def attached(self, net, kind):
        """Two-terminal parts of a kind (R, L or D) on a net, with the net at their other end."""
        return [(ref, next(n for n in ends if n != net)) for ref, _ in self.nets.get(net, [])
                if kind_of(ref, self.parts[ref]) == kind and (ends := self.two(self.parts[ref]))]

    def regulator(self, ref, part, stated):
        names = part["value"].upper(), part["symbol"].partition(":")[2].upper()
        known = next((v for name in names for k, v in REGULATORS.items() if re.search(k, name)), {})
        source, out = (self.locate(f"{ref}.{stated[key]}")[1] if key in stated else self.net(part, pattern)
                       for key, pattern in (("input", IN), ("output", OUT)))
        feedback, enable = self.net(part, FEEDBACK), self.net(part, ENABLE)
        switch = self.net(part, SWITCH)
        if not switch and feedback and out and self.attached(out, "L") and self.attached(out, "D"):
            switch = out
        elif "output" in stated:
            wound = next((net for _, net in self.attached(out, "L") if any(r == ref for r, _ in self.nets[net])), None)
            if re.fullmatch(SWITCH, clean(stated["output"])):
                switch = out
            elif wound or not switch or not any(net == source for _, net in self.attached(switch, "L")):
                switch = wound
        coils = self.attached(switch, "L") if switch else []
        kinds = {i["type"] for i in part["pins"].values() if i["net"] == out}
        if not (stated or known or coils or part["symbol"].startswith("Regulator") or "power_out" in kinds):
            return
        if not source or not (out or coils):
            if stated:
                raise ValueError(f"regulators.{ref} needs its input and output pins")
            return
        if not stated and not re.match(r"(U|IC|VR|PS|REG)\d", ref):
            return
        self.done.add(ref)
        boost = any(net == source for _, net in coils)
        diode = next(iter(self.attached(switch, "D")), None) if boost and out in (None, switch) else None
        rail = diode[1] if diode else out if boost or not coils else coils[0][1]
        for coil, _ in coils:
            self.done.add(coil)
            self.add(coil, "R", *self.two(self.parts[coil]), self.stat(coil, "ohms", 0.05))
        if diode:
            self.done.add(diode[0])

        volts = stated.get("volts") or known.get("volts")
        divider = feedback if feedback != rail and not is_ground(feedback or "GND") and "volts" not in stated else None
        reference = stated.get("vref") or known.get("vref")
        above_adjust = divider and not any(is_ground(i["net"]) for i in part["pins"].values())
        if not volts and not (divider and reference):
            printed = [fixed_volts(name, rail_volts(rail)) for name in names]
            volts = not divider and (printed[0] or printed[1])
            if not volts and (volts := rail_volts(rail)):
                self.assume(f"regulators.{ref}.volts", volts)
            if divider or not volts:
                key, what = ("vref", "feedback reference") if divider else ("volts", "output")
                self.ask(f"regulators.{ref}.{key}", f"What is the {what} voltage of {ref} ({part['value']})?")
        info = {"ref": ref, "input": source, "output": rail, "volts": volts,
                "max": stated.get("max", known.get("max"))}
        self.regulators.append(info)
        if not volts and not reference:
            return

        node, feed = self.nodes, switch if boost else source
        sense = f"V{len(self.lines)}s"
        current = f"i({sense})"
        on = "1"
        if enable:
            threshold = stated.get("enable_volts") or self.assume(f"regulators.{ref}.enable_volts", 1)
            low_is_on = any(re.match(r"~\{(EN|ON)", i["name"]) for i in part["pins"].values() if i["net"] == enable)
            self.add(ref, "R", self.ground if low_is_on else source, enable, "10meg", weak=True)
            self.floating_enables.append((ref, enable))
            on = f"(0.5{'-' if low_is_on else '+'}0.5*tanh(20*(v({node[enable]})-{threshold})))" \
                if node[enable] != "0" else str(int(low_is_on))
        dropout = stated.get("dropout", known.get("dropout"))
        if dropout is None:
            dropout = 0 if coils or "efficiency" in stated else self.ask(
                f"regulators.{ref}.dropout", f"What is the dropout voltage of {ref} ({part['value']}) at its load?", 0.3)
        info |= {"dropout": dropout, "switching": bool(coils) or "efficiency" in stated}
        lost = f"{dropout / info['max']}*max({current},0)" if "dropout" not in stated and info["max"] \
            and not known.get("fixed") else dropout
        room = f"10*v({node[feed]})" if boost else f"max(v({node[source]})-{lost},0)"
        if (volts or 1) < 0:
            law = f"max({volts}*v(ss),min(v({node[source]})+{lost},0))"
        elif volts and not divider and coils and not boost:
            law = f"{room}*0.5*(1+tanh(1000*({volts}*v(ss)-v({node[rail]}))))"
        elif volts or above_adjust:
            base = f"v({node[divider]})+" if above_adjust else ""
            law = f"min({room},{base}{volts or reference}*v(ss))"
        else:
            law = f"{room}*0.5*(1+tanh(1000*({reference}*v(ss)-v({node[divider]}))))"
        inner = f"x{len(self.lines)}"
        self.lines.append(f"B{len(self.lines)} {inner} 0 V={on}*({law})")
        target = rail if boost or not coils else switch
        self.lines.append(f"{sense} {inner} {node[target]} 0")
        self.driven |= {target, feed}
        if info["switching"]:
            info["efficiency"] = share = stated.get("efficiency") or self.ask(
                f"regulators.{ref}.efficiency", f"How efficient is {ref} ({part['value']}) at its load, 0 to 1?", 0.85)
            ratio = f"v({node[target]})/({share}*max(v({node[feed]}),1))"
            if diode:
                self.lines.append(f"B{len(self.lines)} {node[feed]} 0 I={current}")
                self.flow(diode[0], feed, rail, current)
                self.add(ref, "B", feed, self.ground_of(ref), f"I={current}*({ratio}-1)")
                return
            self.add(ref, "B", feed, self.ground_of(ref), f"I={current}*{ratio}")
            self.flow(ref, self.ground_of(ref), target, current)
        else:
            self.lines.append(f"B{len(self.lines)} {node[source]} 0 I={current}")
            self.flow(ref, source, target, current)

    def part(self, ref, part):
        kind = kind_of(ref, part)
        ends = self.two(part)
        if part["fields"].get("Sim.Library") and part["fields"].get("Sim.Name"):
            self.model(ref, part)
        elif kind in ("R", "RN", "RT", "TH", "C", "L"):
            value = self.value(ref, part)
            pins = list(part["pins"].values())
            pairs = [ends] if ends else [(pins[i]["net"], pins[-1 - i]["net"]) for i in range(len(pins) // 2)]
            for a, b in (p for p in pairs if value is not None and all(p)):
                if kind == "C":
                    self.add(ref, "C", a, b, value, weak=True)
                elif kind == "L":
                    self.lines.append(f"L{len(self.lines)} {self.nodes[a]} l{len(self.lines)} {value}")
                    self.add(ref, "R", f"l{len(self.lines) - 1}", b, self.stat(ref, "ohms", 0.05))
                    self.flows.append((ref, a, 1, self.flows[-1][3]))
                    self.driven.add(a)
                else:
                    self.add(ref, "R", a, b, max(value, 1e-3))
        elif kind == "RV" and len(part["pins"]) == 3 and (value := self.value(ref, part)):
            a, wiper, b = (part["pins"][n]["net"] for n in sorted(part["pins"]))
            position = self.stat(ref, "position", 0.5)
            self.add(ref, "R", a, wiper, max(value * position, 1))
            self.add(ref, "R", wiper, b, max(value * (1 - position), 1))
        elif kind in ("F", "FB", "NT") and ends:
            self.add(ref, "R", *ends, self.stat(ref, "ohms", {"F": 0.05, "FB": 0.1, "NT": 1e-3}[kind]))
        elif kind in ("K", "M", "LS", "BZ") and ends:
            self.add(ref, "R", *ends, self.stat(ref, "ohms", 1e6, f"What is the resistance of {ref} ({part['value']})?"))
        elif kind in ("SW", "S", "JP"):
            closed = ref in self.spec.get("closed", []) or "Bridged" in part["symbol"]
            nets = list(dict.fromkeys(i["net"] for i in part["pins"].values() if i["net"]))
            if len(nets) == 3:
                self.add(ref, "R", nets[1], nets[2 if closed else 0], self.stat(ref, "ohms", 0.05))
            elif closed and ends:
                self.add(ref, "R", *ends, self.stat(ref, "ohms", 0.05))
        elif kind in ("D", "LED", "ZD") and not self.net(part, POWER):
            self.diodes(ref, part)
        elif kind in ("Q", "T", "M"):
            self.transistor(ref, part)
        elif any(i["name"] == "+" for i in part["pins"].values()) and kind in ("U", "IC"):
            self.amplifiers(ref, part)
        elif ends and kind not in ("U", "IC", "J", "P", "CN", "Y", "X", "BT", "TP", "H", "MH", "ANT", "AE"):
            self.left_out.append(ref)

    def model(self, ref, part):
        """A maker's SPICE model named by KiCad's own Sim fields."""
        fields = part["fields"]
        path = (self.project.dir / fields["Sim.Library"]).resolve()
        name = fields["Sim.Name"]
        text = re.sub(r"\n\+", " ", path.read_text(encoding="utf-8", errors="replace"))
        header = re.search(rf"^\.(subckt|model)\s+{re.escape(name)}\s+(.*)", text, re.I | re.M)
        if not header:
            raise ValueError(f"No model {name} in {path.name}")
        pins = {k: v for v, k in (p.split("=") for p in fields.get("Sim.Pins", "").split())}
        if header[1].lower() == "subckt":
            prefix, order = "X", re.split(r"\s+(?:params:|\w+=)", header[2], flags=re.I)[0].split()
        else:
            type_ = header[2].upper()
            prefix, order = ("D", "AK") if type_[0] == "D" else ("Q", "CBE") if "NP" in type_[:4] else ("M", "DGSS")
        include = f'.include "{path}"'
        if include not in self.lines:
            self.lines.append(include)
        inner = []
        for i, key in enumerate(order):
            net = part["pins"][pins.get(key, str(i + 1))]["net"]
            self.lines.append(f"V{len(self.lines)} {self.nodes[net]} m{len(self.lines)} 0")
            self.flows.append((ref, net, 1, f"i(v{len(self.lines) - 1})"))
            self.driven.add(net)
            inner.append(f"m{len(self.lines) - 1}")
        self.lines.append(f"{prefix}{len(self.lines)} {' '.join(inner)} {name}")

    def diodes(self, ref, part):
        text = f"{part['value']} {part['symbol']} {part['fields'].get('Description', '')}".upper()
        ends = {side: [i["net"] for n, i in part["pins"].items() if i["net"] and
                       (clean(i["name"]).endswith(side) or not i["name"] and n == default)]
                for side, default in (("K", "1"), ("A", "2"))}
        led = bool(re.search(r"\bLED\b", f"{ref[:3]} {text}".replace("_", " ")))
        if led:
            guess = next((v for colour, v in LED_VOLTS.items() if colour in text), None)
            volts = self.stat(ref, "vf", guess or 2.0, None if guess else
                              f"What is the forward voltage of LED {ref} ({part['value']})?")
        else:
            volts = self.stat(ref, "vf", 0.4 if "SCHOTTKY" in text else 0.9)
        amps = self.stat(ref, "amps", 0.01 if led else 1)
        slope = (2 if led else 1.05 if "SCHOTTKY" in text else 1.8) * 0.02585
        limit = ""
        if "ZENER" in text or "TVS" in text:
            found = re.search(r"(\d+)[V.](\d*)", part["value"])
            breakdown = self.stat(ref, "vz", found and float(f"{found[1]}.{found[2] or 0}"),
                                  None if found else f"What is the breakdown voltage of {ref} ({part['value']})?")
            if breakdown is None:
                return
            limit = f" bv={breakdown} ibv=5m"
        model = f"d{len(self.lines)}"
        self.lines.append(f".model {model} D(is={amps * 2.718281828 ** (-volts / slope):.4g} n={slope / 0.02585}{limit})")
        for anode in ends["A"]:
            for cathode in ends["K"]:
                self.add(ref, "D", anode, cathode, model, "id")
                if led:
                    self.leds.append((ref, anode, cathode, self.flows[-1][3]))

    def polarity(self, ref, part):
        text = f"{part['value']} {part['symbol']} {part['fields'].get('Description', '')}".upper()
        found = self.stat(ref, "type") or next((t for t, p in (
            ("npn", r"NPN"), ("pnp", r"PNP"), ("nmos", r"NMOS|N-CHANNEL|N-MOSFET"),
            ("pmos", r"PMOS|P-CHANNEL|P-MOSFET")) if re.search(p, text)), None)
        return found or self.ask(f"parts.{ref}.type", f"Is {ref} ({part['value']}) npn, pnp, nmos or pmos?")

    def transistor(self, ref, part):
        kind = self.polarity(ref, part)
        a, control, c = (self.net(part, p) for p in (r"[CD]\d*", r"[BG]\d*", r"[ES]\d*"))
        if not kind or not (a and control and c):
            return
        model = f"q{len(self.lines)}"
        if kind in ("npn", "pnp"):
            self.lines.append(f".model {model} {kind}(is=1e-14 bf={self.stat(ref, 'beta', 100)})")
            name = f"Q{len(self.lines)}"
            self.lines.append(f"{name} {self.nodes[a]} {self.nodes[control]} {self.nodes[c]} {model}")
            self.flow(ref, a, c, f"i(@{name}[ic])")
            self.flow(ref, control, c, f"i(@{name}[ib])")
        else:
            sign = 1 if kind == "nmos" else -1
            threshold, gate = self.stat(ref, "vth", 1.5), self.stat(ref, "vgs", 4.5)
            ohms = self.stat(ref, "rds_on", 0.05, f"What is the on-resistance of {ref} ({part['value']}), in ohms?")
            self.lines.append(f".model {model} {kind}(vto={sign * threshold} kp={1 / (ohms * (gate - threshold)):.5g})")
            name = f"M{len(self.lines)}"
            pins = " ".join(self.nodes[net] for net in (a, control, c, c))
            self.lines.append(f"{name} {pins} {model} w=1 l=1 off")
            into, out = (a, c) if kind == "nmos" else (c, a)  # ngspice gives a conducting PMOS a positive drain current
            self.flow(ref, into, out, f"i(@{name}[id])")
        self.driven |= {a, c}

    def amplifiers(self, ref, part):
        """Op amps with one pole and rail-to-rail outputs; comparators when the output is open collector."""
        high, low = self.net(part, r"V\+|VDD|VCC"), self.net(part, r"V-|VSS|VEE|GND")
        if not high or not low:
            return
        pins = [i for _, i in sorted(part["pins"].items(), key=lambda p: (len(p[0]), p[0]))
                if i["net"] not in (high, low) and i["type"] != "no_connect" or i["name"] in ("+", "-")]
        up, down = self.nodes[high], self.nodes[low]
        for i in range(0, len(pins) - 2, 3):
            trio = {p["name"] if p["name"] in ("+", "-") else "out": p for p in pins[i:i + 3]}
            if len(trio) < 3:
                continue
            plus, minus = self.nodes[trio["+"]["net"]], self.nodes[trio["-"]["net"]]
            if trio["out"]["type"] == "open_collector":
                pull = f"0.02*tanh((v({self.nodes[trio['out']['net']]})-v({down}))/0.1)"
                self.add(ref, "B", trio["out"]["net"], low, f"I=0.5*(1+tanh(1e4*(v({minus})-v({plus}))))*{pull}")
                continue
            x = f"a{len(self.lines)}"
            pole = 1e-3 / (6.2832 * self.stat(ref, "gbw_hz", 1e6))
            limit = f"max(v({x})-v({up}),0)-min(v({x})-v({down}),0)"
            self.lines += [f"B{len(self.lines)} 0 {x} I=1e-3*(v({plus})-v({minus}))-{limit}",
                           f"R{len(self.lines) + 1} {x} 0 1e8", f"C{len(self.lines) + 2} {x} 0 {pole:.4g}"]
            self.lines.append(f"B{len(self.lines)} {x}o 0 V=min(max(v({x}),v({down})),v({up}))")
            sense = f"V{len(self.lines)}"
            self.lines += [f"{sense} {x}o {x}r 0", f"R{len(self.lines) + 1} {x}r {self.nodes[trio['out']['net']]} 50",
                           f"B{len(self.lines) + 2} {up} 0 I=max(i({sense}),0)",
                           f"B{len(self.lines) + 3} {down} 0 I=min(i({sense}),0)"]
            self.flows += [(ref, trio["out"]["net"], -1, f"i({sense})".lower()), (ref, high, 1, f"+i({sense})".lower()),
                           (ref, low, 1, f"-i({sense})".lower())]
            self.driven.add(trio["out"]["net"])

    def supplies(self):
        """Stated sources, else each connector pin on a net whose name states a voltage nothing on the board makes.
        A source that is None is unplugged."""
        made = {r["output"] for r in self.regulators} | {i["net"] for p in self.parts.values()
                                                         for i in p["pins"].values() if i["type"] == "power_out"}
        found = {spot: supply for spot, supply in self.stated["sources"].items() if supply is not None}
        if not self.stated["sources"]:
            for net, pins in self.nets.items():
                holders = [ref for ref, _ in pins if re.match(r"(J|P|CN|X|USB|BT|CON)\d", ref)]
                if holders and net not in made and not is_ground(net):
                    volts = rail_volts(net)
                    if volts or holders[0].startswith("BT") or net in {r["input"] for r in self.regulators}:
                        pin = next(p for ref, p in pins if ref == holders[0])
                        pin = self.parts[holders[0]]["pins"][pin]["name"].replace("Pin_", "") or pin
                        self.ask(f"sources.{holders[0]}.{pin}", f"What voltage does {holders[0]} supply to {net}?", volts)
                    if volts:
                        found[holders[0], net] = volts
        for (ref, net), supply in found.items():
            supply = supply if isinstance(supply, dict) else {"volts": supply}
            name = f"V{len(self.lines)}"
            self.lines.append(f"{name} {name}p {self.nodes[self.ground_of(ref)]} dc {supply['volts']} ac "
                              f"{int(not self.sources)} {RAMP.format(supply['volts'])}")
            self.sources[ref, net] = supply | {"name": name}
            self.add(ref, "R", f"{name}p", net, supply.get("ohms") or self.assume(f"sources.{ref}.ohms", 0.05))
            self.flows.append((ref, self.ground_of(ref), 1, self.flows[-1][3]))
        if not found and not any(k.startswith("sources.") for k in self.asks):
            self.ask("sources", "Which pin supplies the board, and at what voltage? For example {\"J1.1\": 5}")

    def power_nets(self, part):
        nets = {i["net"] for i in part["pins"].values() if i["net"] and not is_ground(i["net"]) and
                (i["type"] == "power_in" or re.fullmatch(POWER, clean(i["name"])))}
        return sorted(nets, key=lambda n: -(rail_volts(n) or 0))

    def loads(self):
        told = set()
        for key, amps in self.spec.get("loads", {}).items():
            ref, net = self.locate(key)
            told.add(ref)
            if isinstance(amps, dict):
                amps = amps.get("full", amps["typical"]) if self.full else amps["typical"]
            self.add(ref, "B", net, self.ground_of(ref), f"I={amps}*tanh(v({self.nodes[net]})/0.3)", weak=True)
        for ref, part in self.parts.items():
            if re.match(r"(U|IC|D|LED)\d", ref) and ref not in told and ref not in self.done:
                for net in self.power_nets(part)[:1]:
                    pin = min((i["name"] or n for n, i in part["pins"].items() if i["net"] == net),
                              key=lambda name: not re.fullmatch(POWER, clean(name)))
                    self.ask(f"loads.{ref}.{pin}", f"How much current does {ref} ({part['value']}) draw from {net}, "
                                                   "typical and full, in amps?", 0)

    def outputs(self):
        """Stated pin states. At full load, idle outputs also switch on the transistors and LEDs they drive."""
        states = dict(self.stated["pins"])
        if self.full:
            for ref, part in self.parts.items():
                if re.match(r"(U|IC)\d", ref):
                    made = {r["output"] for r in self.regulators if r["ref"] == ref}
                    for info in part["pins"].values():
                        net = info["net"]
                        if info["type"] in ("output", "bidirectional", "tri_state") and net \
                                and net not in made and not self.attached(net, "L") \
                                and not any(n == net for _, n in states) and (state := self.turns_on(net)):
                            states[ref, net] = state
        for (ref, net), state in states.items():
            rails = self.power_nets(self.parts[ref])
            self.assume(f"pins.{ref}.output_ohms", PIN_OHMS)
            if state in ("high", "low"):
                self.add(ref, "R", rails[0] if state == "high" and rails else self.ground_of(ref), net, PIN_OHMS)
            else:
                self.lines.append(f"V{len(self.lines)} p{len(self.lines)} 0 {state}")
                self.add(ref, "R", f"p{len(self.lines) - 1}", net, PIN_OHMS)

    def turns_on(self, net):
        reach = {net, *(n for _, n in self.attached(net, "R") if not is_ground(n) and not rail_volts(n))}
        for _, anode, cathode, _ in self.leds:
            if anode in reach or cathode in reach:
                return "high" if anode in reach else "low"
        for ref, part in self.parts.items():
            if re.match(r"Q\d", ref) and self.net(part, r"[BG]\d*") in reach and (kind := self.polarity(ref, part)):
                return "high" if kind in ("npn", "nmos") else "low"

    def run(self, *analyses):
        return [Solution(self, data) for data in ngspice.run(self.lines, analyses)]

    def deck(self):
        names = [f"* {node} = {net}" for net, node in self.nodes.items()]
        return "\n".join(["CopperIO", *names, *self.lines, ".end", ""])


class Solution:
    """Net voltages, the current into each part from each net, and each part's heat."""

    def __init__(self, circuit, data):
        self.x = data.get("x")
        zero = 0 * data["v(ss)"]
        self.volts = {net: data.get(f"v({node})", zero) for net, node in circuit.nodes.items()}
        self.amps = {}
        for ref, net, sign, vector in [] if np.iscomplexobj(zero) else circuit.flows:
            amps = data[vector.lstrip("+-")]
            amps = amps.clip(0) if vector[0] == "+" else amps.clip(None, 0) if vector[0] == "-" else amps
            self.amps[ref, net] = self.amps.get((ref, net), zero) + sign * amps
        self.watts = {}
        for (ref, net), amps in self.amps.items():
            self.watts[ref] = self.watts.get(ref, zero) + self.volts[net] * amps
        self.vectors = data
