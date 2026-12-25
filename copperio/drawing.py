"""Schematics from other tools, read into one plain form in mm with y up, and written as KiCad sheets."""
import json
import math
import re
import uuid
import xml.etree.ElementTree as ElementTree
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import olefile

from .kicad import Quoted, dump

PAPERS = {"A4": (297, 210), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594), "A0": (1189, 841)}
EFFECTS = ["effects", ["font", ["size", 1.27, 1.27]]]
STROKE = ["stroke", ["width", 0], ["type", "default"]]


@dataclass
class Pin:
    number: str
    name: str
    x: float
    y: float
    angle: float
    length: float
    type: str = "passive"


@dataclass
class Part:
    ref: str
    value: str
    name: str
    footprint: str = ""
    fields: dict = field(default_factory=dict)
    unit: int = 1
    dnp: bool = False
    pins: list = field(default_factory=list)
    lines: list = field(default_factory=list)


@dataclass
class Sheet:
    name: str
    parts: list = field(default_factory=list)
    wires: list = field(default_factory=list)
    labels: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    texts: list = field(default_factory=list)
    unconnected: list = field(default_factory=list)


def arc(x, y, radius, start, end, radius_y=None):
    """Points along an arc, counterclockwise from start to end in degrees."""
    sweep = (end - start) % 360 or 360
    count = max(4, round(sweep / 15))
    turns = [math.radians(start + sweep * i / count) for i in range(count + 1)]
    return [(x + radius * math.cos(t), y + (radius_y or radius) * math.sin(t)) for t in turns]


def box(x1, y1, x2, y2):
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]


def tidy(name):
    """A name KiCad accepts in a library."""
    return re.sub(r"[^\w\-.+]", "_", name)


class Placing:
    """A symbol's position on the sheet: mirrored left to right first, then turned counterclockwise."""

    def __init__(self, x, y, angle, mirror):
        self.x, self.y, self.angle, self.mirror = x, y, angle, mirror
        self.cos, self.sin = round(math.cos(math.radians(angle)), 9), round(math.sin(math.radians(angle)), 9)

    def point(self, x, y):
        x = -x if self.mirror else x
        return self.x + x * self.cos - y * self.sin, self.y + x * self.sin + y * self.cos

    def turn(self, angle):
        return ((180 - angle if self.mirror else angle) + self.angle) % 360


# EAGLE and Fusion Electronics

EAGLE_PINS = {"in": "input", "out": "output", "io": "bidirectional", "oc": "open_collector", "hiz": "tri_state",
              "pwr": "power_in", "sup": "power_in", "nc": "no_connect"}


def eagle_wire(item):
    x1, y1, x2, y2, curve = (float(item.get(k, 0)) for k in ("x1", "y1", "x2", "y2", "curve"))
    if not curve:
        return [(x1, y1), (x2, y2)]
    reach = math.hypot(x2 - x1, y2 - y1) / 2 / math.tan(math.radians(curve / 2)) if abs(curve) != 180 else 0
    angle = math.atan2(y2 - y1, x2 - x1) + math.pi / 2
    x, y = (x1 + x2) / 2 + reach * math.cos(angle), (y1 + y2) / 2 + reach * math.sin(angle)
    start, end = (math.degrees(math.atan2(b - y, a - x)) for a, b in ((x1, y1), (x2, y2)))
    return arc(x, y, math.hypot(x1 - x, y1 - y), *((start, end) if curve > 0 else (end, start)))


def eagle_lines(owner):
    for item in owner:
        if item.tag == "wire":
            yield eagle_wire(item)
        elif item.tag == "rectangle":
            yield box(*(float(item.get(k)) for k in ("x1", "y1", "x2", "y2")))
        elif item.tag == "circle":
            yield arc(*(float(item.get(k)) for k in ("x", "y", "radius")), 0, 360)
        elif item.tag == "polygon":
            points = [(float(v.get("x")), float(v.get("y"))) for v in item.iter("vertex")]
            yield points + points[:1]


def eagle_turn(text):
    """EAGLE turns first and mirrors second, the reverse of Placing."""
    match = re.fullmatch(r"S?(M?)S?R([\d.]+)", text or "R0")
    return -float(match[2]) if match[1] else float(match[2]), bool(match[1])


def read_eagle(path):
    root = ElementTree.parse(path).getroot().find(".//schematic")
    libraries = {key: lib for lib in root.find("libraries")
                 for key in (lib.get("name"), (lib.get("name"), lib.get("urn")))}
    library = lambda part: libraries.get((part.get("library"), part.get("library_urn")), libraries[part.get("library")])
    parts = {part.get("name"): part for part in root.find("parts")}
    sheets = []
    for number, page in enumerate(root.find("sheets"), 1):
        sheet, spots = Sheet(f"Sheet {number}"), {}
        for instance in page.find("instances"):
            part, gate_name = parts[instance.get("part")], instance.get("gate")
            home = library(part)
            family = next(d for d in home.iter("deviceset") if d.get("name") == part.get("deviceset"))
            device = next(d for d in family.iter("device") if d.get("name", "") == part.get("device", ""))
            gates = [gate.get("name") for gate in family.iter("gate")]
            wanted = next(g.get("symbol") for g in family.iter("gate") if g.get("name") == gate_name)
            symbol = next(s for s in home.iter("symbol") if s.get("name") == wanted)
            place = Placing(float(instance.get("x")), float(instance.get("y")), *eagle_turn(instance.get("rot")))
            pads = {(c.get("gate"), c.get("pin")): c.get("pad").split() for c in device.iter("connect")}
            technology = next((t for t in device.iter("technology")
                               if t.get("name", "") == part.get("technology", "")), ())
            fields = {a.get("name"): a.get("value", "") for a in [*technology, *part.iter("attribute")]
                      if a.tag == "attribute"}
            drawn = Part(part.get("name"), part.get("value") or part.get("deviceset") + part.get("device", ""),
                         f"{part.get('deviceset')}{part.get('device', '')}", device.get("package", ""), fields,
                         gates.index(gate_name) + 1,
                         lines=[[place.point(*p) for p in line] for line in eagle_lines(symbol)])
            for pin in symbol.iter("pin"):
                x, y = place.point(float(pin.get("x")), float(pin.get("y")))
                spots[part.get("name"), gate_name, pin.get("name")] = x, y
                length = {"point": 0, "short": 2.54, "middle": 5.08}.get(pin.get("length"), 7.62)
                for pad in pads.get((gate_name, pin.get("name")), []):
                    drawn.pins.append(Pin(pad, pin.get("name").split("@")[0], x, y,
                                          place.turn(eagle_turn(pin.get("rot"))[0]), length,
                                          EAGLE_PINS.get(pin.get("direction", "io"), "passive")))
            if device.get("package"):
                sheet.parts.append(drawn)
            else:
                sheet.lines += drawn.lines
        for net in page.iter("net"):
            for segment in net.iter("segment"):
                wires = [((float(w.get("x1")), float(w.get("y1"))), (float(w.get("x2")), float(w.get("y2"))))
                         for w in segment.iter("wire")]
                pins = [spots[p.get("part"), p.get("gate"), p.get("pin")] for p in segment.iter("pinref")]
                sheet.wires += wires
                sheet.labels.append((net.get("name").replace("!", "~"), *(wires[0][0] if wires else pins[0]), True))
        plain = page.find("plain")
        sheet.lines += eagle_lines(plain)
        sheet.texts += [(t.text or "", float(t.get("x")), float(t.get("y"))) for t in plain.iter("text")]
        sheets.append(sheet)
    return sheets


# EasyEDA Standard: 10 mil units, y down, everything already in its place on the sheet

MIL10 = 0.254
EASYEDA_PINS = {"1": "input", "2": "output", "3": "bidirectional", "4": "power_in"}


def path_points(text, scale=lambda x, y: (x * MIL10, -y * MIL10)):
    """The corner points of an SVG path; curves become straight lines to their ends."""
    lines, x, y = [], 0, 0
    for command, body in re.findall(r"([MLHVAQCZmlhvaqcz])([^MLHVAQCZmlhvaqcz]*)", text):
        values = [float(v) for v in re.findall(r"-?\d*\.?\d+(?:e-?\d+)?", body)]
        kind, relative = command.upper(), command.islower()
        if kind == "Z":
            lines[-1].append(lines[-1][0])
            continue
        size = {"H": 1, "V": 1, "A": 7, "Q": 4, "C": 6}.get(kind, 2)
        for i in range(0, len(values) - size + 1, size):
            step = values[i:i + size]
            dx, dy = {"H": (step[0], None), "V": (None, step[0])}.get(kind, step[-2:])
            x = x if dx is None else dx + (x if relative else 0)
            y = y if dy is None else dy + (y if relative else 0)
            if kind == "M" and not i:
                lines.append([])
            lines[-1].append(scale(x, y))
    return [line for line in lines if len(line) > 1]


def pairs(text):
    values = [float(v) for v in re.split(r"[ ,]+", text.strip())]
    return [(x * MIL10, -y * MIL10) for x, y in zip(values[::2], values[1::2])]


def easyeda_lines(shape):
    kind, *rest = shape.split("~")
    if kind in ("PL", "PG", "B"):
        points = pairs(rest[0])
        return [points + points[:1] if kind == "PG" else points]
    if kind == "R":
        x, y, _, _, width, height = (float(v or 0) * MIL10 for v in rest[:6])
        return [box(x, -y, x + width, -y - height)]
    if kind == "E":
        x, y, a, b = (float(v) * MIL10 for v in rest[:4])
        return [arc(x, -y, a, 0, 360, b)]
    return path_points(rest[0]) if kind in ("PT", "A") else []


def read_easyeda(document):
    sheets = []
    for page in document["schematics"]:
        sheet = Sheet(page["title"])
        data = page["dataStr"]
        for shape in (json.loads(data) if isinstance(data, str) else data)["shape"]:
            kind, *rest = shape.split("~")
            if kind == "LIB":
                sheet.parts.append(easyeda_part(shape))
            elif kind == "W":
                points = pairs(rest[0])
                sheet.wires += zip(points, points[1:])
            elif kind in ("N", "F"):
                if kind == "F":
                    _, dot, label, *drawn = shape.split("^^")
                    (x, y), name = pairs(dot.replace("~", " "))[0], label.split("~")[0]
                    sheet.lines += [line for item in drawn for line in easyeda_lines(item)]
                else:
                    (x, y), name = pairs(" ".join(rest[:2]))[0], rest[4]
                sheet.labels.append((name, x, y, True))
            elif kind == "O":
                sheet.unconnected += pairs(" ".join(rest[:2]))
            elif kind == "T":
                sheet.texts.append((rest[11], *pairs(" ".join(rest[1:3]))[0]))
            else:
                sheet.lines += easyeda_lines(shape)
        sheets.append(sheet)
    return sheets


def easyeda_part(shape):
    head, *drawn = shape.split("#@$")
    details = head.split("~")[3].split("`")
    fields = dict(zip(details[::2], details[1::2]))
    texts = {item.split("~")[1]: item.split("~")[12] for item in drawn if item.startswith("T~")}
    ref, unit = re.fullmatch(r"(.*?)(?:\.(\d+))?", texts.get("P", "")).groups()
    part = Part(ref, texts.get("N", ""), fields.pop("spiceSymbolName", "") or texts.get("N", ""),
                fields.pop("package", ""), {k: v for k, v in fields.items() if v and not k.startswith("spice")},
                int(unit or 1))
    for item in drawn:
        if not item.startswith("P~"):
            part.lines += easyeda_lines(item)
            continue
        setup, dot, path, name, number = item.split("^^")[:5]
        (x, y), kind = pairs(dot.replace("~", " "))[0], setup.split("~")[2]
        stub = path_points(path.split("~")[0])
        near = stub[0] if stub else [(x, y)]
        far = max(near, key=lambda p: math.dist(p, (x, y)))
        part.pins.append(Pin(number.split("~")[4], name.split("~")[4], x, y,
                             math.degrees(math.atan2(far[1] - y, far[0] - x)), math.dist(far, (x, y)),
                             EASYEDA_PINS.get(kind, "passive")))
    return part


# EasyEDA Pro: 10 mil units, y up, one JSON list per line

def rows_of(archive, name):
    return [json.loads(line) for line in archive.read(name).decode("utf-8").splitlines() if line.strip()]


def attributes(rows):
    found = defaultdict(dict)
    for row in rows:
        if row[0] == "ATTR":
            found[row[2]][row[3]] = row[4] or ""
    return found


def pro_symbol(archive, name):
    """Pins and lines of each part in a symbol file, and the file's type."""
    rows = rows_of(archive, name)
    about, units, unit = attributes(rows), {}, None
    for row in rows:
        kind = row[0]
        if kind == "PART":
            unit = units[row[1]] = ([], [])
        elif kind == "PIN":
            unit[0].append((about[row[1]], *row[4:8]))
        elif kind == "POLY":
            unit[1].append(list(zip(row[2][::2], row[2][1::2])))
        elif kind == "RECT":
            unit[1].append(box(*row[2:6]))
        elif kind == "CIRCLE":
            unit[1].append(arc(*row[2:5], 0, 360))
        elif kind == "ARC":
            unit[1].append([row[2:4], row[4:6], row[6:8]])
    head = next(row[1] for row in rows if row[0] == "HEAD")
    return units, head.get("symbolType"), about[""]


def read_easyeda_pro(path, board):
    archive = zipfile.ZipFile(path)
    project = json.loads(archive.read("project.json"))
    key = next((b["schematic"] for b in project["boards"].values() if b["pcb"] == board), None)
    if key not in project["schematics"]:
        return []
    sheets = []
    for page in project["schematics"][key]["sheets"]:
        rows = rows_of(archive, f"SHEET/{key}/{page['id']}.esch")
        about, sheet = attributes(rows), Sheet(page["name"])
        for row in rows:
            if row[0] == "WIRE":
                lines = [[(x * MIL10, y * MIL10) for x, y in zip(line[::2], line[1::2])] for line in row[2]]
                sheet.wires += [pair for line in lines for pair in zip(line, line[1:])]
                if about[row[1]].get("NET"):
                    sheet.labels.append((about[row[1]]["NET"], *lines[0][0], True))
            elif row[0] == "TEXT":
                sheet.texts.append((row[5], row[2] * MIL10, row[3] * MIL10))
            elif row[0] == "COMPONENT":
                pro_part(archive, project, sheet, row, about[row[1]])
        sheets.append(sheet)
    return sheets


def pro_part(archive, project, sheet, row, own):
    device = project["devices"].get(own.get("Device"), {"attributes": {}, "title": ""})
    fields = device["attributes"] | {k: v for k, v in own.items() if v}
    if not fields.get("Symbol"):
        return
    units, kind, defaults = pro_symbol(archive, f"SYMBOL/{fields['Symbol']}.esym")
    title, x, y, angle, mirror = row[2:7]
    pins, lines = units.get(title) or next(iter(units.values()))
    place = Placing(x, y, angle, mirror)
    at = lambda x, y: tuple(v * MIL10 for v in place.point(x, y))
    lines = [[at(*point) for point in line] for line in lines]
    if kind in (17, 18, 19):
        net = fields.get("Global Net Name") or fields.get("Name") or defaults.get("Global Net Name", "")
        sheet.lines += lines
        sheet.labels += [(net, *at(*pin[1:3]), True) for pin in pins if net]
        return
    if kind == 22:
        sheet.wires.append([at(*pin[1:3]) for pin in pins])
    if kind != 2:
        return
    shape = project["footprints"].get(fields.get("Footprint"), {}).get("title", "")
    value = re.sub(r"^=\{(.*)\}$", lambda m: fields.get(m[1], ""), fields.get("Name") or fields.get("Value", ""))
    skip = {"Symbol", "Footprint", "Designator", "Device", "Name", "Unique ID", "Convert to PCB", "Add into BOM",
            "3D Model", "3D Model Title", "3D Model Transform"}
    part = Part(fields.get("Designator", ""), fields.get("Value") or value or device["title"], title.rsplit(".", 1)[0],
                shape,
                {k: v for k, v in fields.items() if k not in skip and v}, list(units).index(title) + 1
                if title in units else 1, lines=lines)
    types = {"IN": "input", "OUT": "output", "BI": "bidirectional", "Power": "power_in"}
    for about, x, y, length, angle in pins:
        part.pins.append(Pin(about.get("NUMBER", ""), about.get("NAME", ""), *at(x, y), place.turn(angle),
                             length * MIL10, types.get(about.get("Pin Type"), "passive")))
    sheet.parts.append(part)


# Altium Designer: 10 mil units, y up, everything already in its place on the sheet

ALTIUM_PINS = ("input", "bidirectional", "output", "open_collector", "passive", "tri_state", "open_emitter",
               "power_in")


def altium_records(path):
    data = olefile.OleFileIO(path).openstream("FileHeader").read()
    records, at = [], 0
    while at + 4 <= len(data):
        size = int.from_bytes(data[at:at + 3], "little")
        text = data[at + 4:at + 4 + size].rstrip(b"\0")
        values = {}
        for item in text.split(b"|"):
            key, _, value = item.partition(b"=")
            wide = key.upper().startswith(b"%UTF8%")
            name = key.decode("latin-1").upper().removeprefix("%UTF8%")
            if wide or name not in values:
                values[name] = value.decode("utf-8" if wide else "cp1252", "replace")
        records.append(values)
        at += 4 + size
    return records[1:]


def altium_text(text):
    r"""R\S\T\ or \RST marks an overline in Altium, ~{RST} in KiCad."""
    if text.startswith("\\"):
        return "~{" + text.replace("\\", "") + "}"
    return re.sub(r"(?:[^\\]\\)+", lambda m: "~{" + m[0].replace("\\", "") + "}", text)


def read_altium(paths):
    documents = {path.name.lower(): altium_records(path) for path in paths}
    children = {r["TEXT"].lower() for records in documents.values() for r in records if r.get("RECORD") == "33"}
    ports = any(r.get("RECORD") == "18" for records in documents.values() for r in records)
    return [altium_sheet(name, records, name in children, bool(children), ports)
            for name, records in documents.items()]


def altium_sheet(name, records, is_child, nested, ports):
    """Nets on one sheet stay there when ports carry them between sheets. A port and the sheet entry it matches
    share a name made from the child sheet's file."""
    sheet, parts, stem = Sheet(Path(name).stem), {}, Path(name).stem
    number = lambda r, key: (float(r.get(key, 0)) + float(r.get(f"{key}_FRAC", 0)) / 1e5) * MIL10
    spot = lambda r, key="LOCATION": (number(r, f"{key}.X"), number(r, f"{key}.Y"))
    points = lambda r: [(number(r, f"X{i}"), number(r, f"Y{i}"))
                        for i in range(1, int(r.get("LOCATIONCOUNT", 0)) + 1)]
    owned = defaultdict(list)
    for index, record in enumerate(records):
        owned[record.get("OWNERINDEX", "0")].append((index, record))
        if record.get("RECORD") == "1":
            parts[str(index)] = Part("", record.get("LIBREFERENCE", ""), record.get("LIBREFERENCE", ""),
                                     unit=int(record.get("CURRENTPARTID", 1)))
    for index, record in enumerate(records):
        kind, owner = record.get("RECORD"), record.get("OWNERINDEX")
        part = parts.get(owner)
        text = altium_text(record.get("TEXT", ""))
        if part and (record.get("OWNERPARTID", "-1") not in ("-1", "0", str(part.unit))
                     or record.get("OWNERPARTDISPLAYMODE", "0") != records[int(owner)].get("DISPLAYMODE", "0")):
            continue
        lines = part.lines if part else sheet.lines
        if kind == "2" and part:
            flags = int(record.get("PINCONGLOMERATE", 0))
            angle, length = flags % 4 * 90, number(record, "PINLENGTH")
            x, y = Placing(*spot(record), angle, False).point(length, 0)
            part.pins.append(Pin(record.get("DESIGNATOR", ""), altium_text(record.get("NAME", "")), x, y,
                                 (angle + 180) % 360, length, ALTIUM_PINS[int(record.get("ELECTRICAL", 0))]))
        elif kind == "34" and part:
            part.ref = record.get("TEXT", "")
        elif kind == "41" and part:
            part.fields[record.get("NAME", "")] = record.get("TEXT", "")
        elif kind == "44" and part:
            models = [r for _, r in owned[str(index)] if r.get("MODELTYPE") == "PCBLIB"]
            chosen = [r for r in models if r.get("ISCURRENT") == "T"] or models
            part.footprint = chosen[0].get("MODELNAME", "") if chosen else ""
        elif kind in ("6", "7"):
            corners = points(record)
            lines.append(corners + corners[:1] if kind == "7" else corners)
        elif kind in ("10", "14"):
            lines.append(box(*spot(record), *spot(record, "CORNER")))
        elif kind == "13":
            lines.append([spot(record), spot(record, "CORNER")])
        elif kind in ("8", "11", "12"):
            across = number(record, "RADIUS")
            lines.append(arc(*spot(record), across, float(record.get("STARTANGLE", 0)),
                             float(record.get("ENDANGLE", 360)), number(record, "SECONDARYRADIUS") or across))
        elif kind == "15":
            x, y = spot(record)
            lines.append(box(x, y, x + number(record, "XSIZE"), y - number(record, "YSIZE")))
            child = next((Path(r["TEXT"]).stem.lower() for _, r in owned[str(index)] if r.get("RECORD") == "33"), "")
            for _, entry in owned[str(index)]:
                if entry.get("RECORD") == "16":
                    down = float(entry.get("DISTANCEFROMTOP", 0)) * 10 * MIL10
                    side = x + number(record, "XSIZE") if entry.get("SIDE") == "1" else x
                    sheet.labels.append((f"{child}.{altium_text(entry.get('NAME', ''))}", side, y - down, True))
        elif kind == "17":
            sheet.labels.append((text, *spot(record), True))
        elif kind == "18":
            x, y = spot(record)
            width, upright = number(record, "WIDTH"), record.get("STYLE", "0") in "4567"
            for end in ((x, y), (x, y + width) if upright else (x + width, y)):
                sheet.labels.append((f"{stem}.{altium_text(record.get('NAME', ''))}" if is_child and nested else
                                     altium_text(record.get("NAME", "")), *end, True))
        elif kind == "22":
            sheet.unconnected.append(spot(record))
        elif kind == "25":
            sheet.labels.append((text, *spot(record), not ports and not nested))
        elif kind == "27":
            corners = points(record)
            sheet.wires += zip(corners, corners[1:])
        elif kind == "4":
            sheet.texts.append((record.get("TEXT", ""), *spot(record)))
    for part in parts.values():
        value = part.fields.pop("Comment", "") or part.value
        part.value = part.fields.get(value[1:], value) if value.startswith("=") else value
    sheet.parts = list(parts.values())
    return sheet


# KiCad

def on(point, wire):
    """Whether a point lies on a wire, ends included."""
    (x1, y1), (x2, y2), (x, y) = *wire, point
    return (abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) < 1e-3 * math.dist(*wire)
            and min(x1, x2) - 1e-3 <= x <= max(x1, x2) + 1e-3 and min(y1, y2) - 1e-3 <= y <= max(y1, y2) + 1e-3)


def split(wire, points):
    """The wire cut at every point on it, which is where KiCad makes connections."""
    a, b = wire
    stops = sorted({a, b, *(p for p in points if on(p, wire))}, key=lambda p: math.dist(a, p))
    return zip(stops, stops[1:])


def outline(line, fill="none"):
    return ["polyline", ["pts", *(["xy", x, y] for x, y in line)], STROKE, ["fill", ["type", fill]]]


def prop(name, value, x, y, hide=False):
    return ["property", Quoted(name), Quoted(value), ["at", x, y, 0],
            [*EFFECTS, *([["hide", "yes"]] if hide else [])]]


class Writer:
    """Each part gets a library symbol drawn the way it lies on its sheet, so nothing has to be turned. The units of
    a part, which may lie on different sheets, share one symbol."""

    def __init__(self, sheets, folder, name, library):
        self.sheets, self.folder, self.name, self.library = sheets, folder, name, library
        self.root, self.paths, self.units, looks = str(uuid.uuid4()), {}, defaultdict(dict), defaultdict(list)
        self.names = {}
        for part in [part for sheet in sheets for part in sheet.parts if part.pins]:
            units = self.units[part.ref]
            while part.unit in units:
                part.unit += 1
            units[part.unit] = self.draw(part)
            self.names.setdefault(part.ref, tidy(part.name) or "Part")
        for ref, name in self.names.items():
            kept, look = looks[name], dump(sorted([n, *drawn] for n, drawn in self.units[ref].items()))
            if look not in kept:
                kept.append(look)
            self.names[ref] = name if not kept.index(look) else f"{name}_{kept.index(look) + 1}"

    def draw(self, part):
        near = lambda x, y: (round(x - part.pins[0].x, 4), round(y - part.pins[0].y, 4))
        return [outline([near(*p) for p in line], "background") for line in part.lines if len(line) > 1] + [
            ["pin", pin.type, "line", ["at", *near(pin.x, pin.y), round(pin.angle / 90) % 4 * 90],
             ["length", round(pin.length, 4)],
             ["name", Quoted("~" if pin.name in ("", pin.number) else pin.name), EFFECTS],
             ["number", Quoted(pin.number), EFFECTS]] for pin in part.pins]

    def write(self):
        users = {name: ref for ref, name in self.names.items()}
        shapes = [self.shape(ref, name) for name, ref in users.items()]
        (self.folder / f"{self.library}.kicad_sym").write_text(dump([
            "kicad_symbol_lib", ["version", 20241209], ["generator", Quoted("copperio")], *shapes]), encoding="utf-8")
        if len(self.sheets) == 1:
            self.page(self.sheets[0], self.folder / f"{self.name}.kicad_sch", self.root, f"/{self.root}")
            return self.paths
        body, used = [], {self.name.lower()}
        for number, sheet in enumerate(self.sheets):
            key = str(uuid.uuid4())
            stem = re.sub(r"[^\w\- ]", "_", sheet.name) or "Sheet"
            stem = stem if stem.lower() not in used else f"{stem}-{number + 1}"
            used.add(stem.lower())
            self.page(sheet, self.folder / f"{stem}.kicad_sch", str(uuid.uuid4()), f"/{self.root}/{key}")
            x, y = 25.4 + number % 4 * 63.5, 25.4 + number // 4 * 38.1
            body.append(["sheet", ["at", x, y], ["size", 50.8, 25.4], STROKE, ["fill", ["color", 0, 0, 0, 0]],
                         ["uuid", Quoted(key)], prop("Sheetname", stem, x, y - 1.27),
                         prop("Sheetfile", f"{stem}.kicad_sch", x, y + 27.94),
                         ["instances", ["project", Quoted(self.name), ["path", Quoted(f"/{self.root}"),
                                                                       ["page", Quoted(str(number + 2))]]]]])
        self.save(self.folder / f"{self.name}.kicad_sch", self.root, "A4", [], body)
        return self.paths

    def save(self, path, key, paper, symbols, body):
        path.write_text(dump(["kicad_sch", ["version", 20250114], ["generator", Quoted("copperio")],
                              ["uuid", Quoted(key)], ["paper", Quoted(paper)], ["lib_symbols", *symbols], *body,
                              ["sheet_instances", ["path", Quoted("/"), ["page", Quoted("1")]]]]), encoding="utf-8")

    def page(self, sheet, path, key, place):
        spots = [p for wire in sheet.wires for p in wire] + [p for line in sheet.lines for p in line]
        spots += [(pin.x, pin.y) for part in sheet.parts for pin in part.pins] + [t[1:3] for t in sheet.texts]
        spots += [p for part in sheet.parts for line in part.lines for p in line] or [(0, 0)]
        left, top = min(x for x, _ in spots), max(y for _, y in spots)
        size = max(x for x, _ in spots) - left + 40, top - min(y for _, y in spots) + 40
        paper = next((n for n, (w, h) in PAPERS.items() if size[0] <= w and size[1] <= h), "A0")
        dx, dy = (round((20 - v) / 1.27) * 1.27 for v in (left, -top))
        at = lambda x, y: (round(x + dx, 4), round(dy - y, 4))
        wires = [w for w in ([at(*a), at(*b)] for a, b in sheet.wires) if w[0] != w[1]]
        ends = defaultdict(int)
        for point in [p for wire in wires for p in wire]:
            ends[point] += 1
        pins = {at(pin.x, pin.y) for part in sheet.parts for pin in part.pins}
        joints = {p for p in ends.keys() | pins
                  if ends[p] > 2 or any(on(p, wire) and p not in wire for wire in wires)}
        item = lambda kind, *rest: [kind, *rest, ["uuid", Quoted(str(uuid.uuid4()))]]
        stops = joints | {at(x, y) for _, x, y, _ in sheet.labels}
        body = [item("junction", ["at", *p], ["diameter", 0], ["color", 0, 0, 0, 0]) for p in sorted(joints)]
        body += [item("no_connect", ["at", *at(*p)]) for p in sheet.unconnected]
        body += [item("wire", ["pts", ["xy", *a], ["xy", *b]], STROKE) for wire in wires
                 for a, b in split(wire, stops)]
        body += [item(*outline([at(*p) for p in line])) for line in sheet.lines if len(line) > 1]
        body += [item("text", Quoted(text), ["exclude_from_sim", "no"], ["at", *at(x, y), 0], EFFECTS)
                 for text, x, y in sheet.texts if text.strip()]
        taken = defaultdict(set)
        for a, b in wires:
            for spot, other in ((a, b), (b, a)):
                taken[spot].add(round(math.degrees(math.atan2(spot[1] - other[1], other[0] - spot[0]))) % 360)
        for part in sheet.parts:
            for pin in part.pins:
                taken[at(pin.x, pin.y)].add(round(pin.angle) % 360)
        for text, x, y, everywhere in dict.fromkeys(sheet.labels):
            angle = next((a for a in (0, 180, 90, 270) if a not in taken[at(x, y)]), 0)
            body.append(item("global_label" if everywhere else "label", Quoted(text.replace("/", "{slash}")),
                             *([["shape", "passive"]] if everywhere else []), ["at", *at(x, y), angle],
                             [*EFFECTS, ["justify", "right" if angle in (180, 270) else "left"]]))
        used = {}
        for part in sheet.parts:
            if part.pins:
                body.append(self.symbol(part, at, place, used))
        self.save(path, key, paper, used.values(), body)

    def shape(self, ref, title):
        name, units = title.split(":")[-1], self.units[ref]
        return ["symbol", Quoted(title), ["exclude_from_sim", "no"], ["in_bom", "yes"], ["on_board", "yes"],
                prop("Reference", re.match(r"[A-Za-z]*", ref)[0] or "U", 0, 0), prop("Value", name, 0, 0),
                prop("Footprint", "", 0, 0, True), prop("Datasheet", "", 0, 0, True),
                *(["symbol", Quoted(f"{name}_{n}_1"), *units.get(n, [])] for n in range(1, max(units) + 1))]

    def symbol(self, part, at, place, used):
        xs, ys = zip(*[p for line in part.lines for p in line] + [(pin.x, pin.y) for pin in part.pins])
        x0, y0 = at(part.pins[0].x, part.pins[0].y)
        name = self.names[part.ref]
        used[name] = self.shape(part.ref, f"{self.library}:{name}")
        key = str(uuid.uuid4())
        self.paths.setdefault(part.ref, place.removeprefix(f"/{self.root}") + f"/{key}")
        middle = (min(xs) + max(xs)) / 2
        footprint = f"{self.library}:{tidy(part.footprint)}" if part.footprint else ""
        return ["symbol", ["lib_id", Quoted(f"{self.library}:{name}")], ["at", x0, y0, 0], ["unit", part.unit],
                ["exclude_from_sim", "no"], ["in_bom", "yes"], ["on_board", "yes"],
                ["dnp", "yes" if part.dnp else "no"], ["uuid", Quoted(key)],
                prop("Reference", part.ref, *at(middle, max(ys) + 3.8)),
                prop("Value", part.value, *at(middle, max(ys) + 1.6)), prop("Footprint", footprint, x0, y0, True),
                *(prop(k, v, x0, y0, True) for k, v in part.fields.items()
                  if k not in ("Reference", "Value", "Footprint")),
                *(["pin", Quoted(pin.number), ["uuid", Quoted(str(uuid.uuid4()))]] for pin in part.pins),
                ["instances", ["project", Quoted(self.name), ["path", Quoted(place), ["reference", Quoted(part.ref)],
                                                              ["unit", part.unit]]]]]
