"""Draws the schematic from parts and nets, one frame per block."""
import re
from uuid import NAMESPACE_URL, uuid5

from .kicad import Project, Quoted, children, dump, is_ground, library_table, pins_named
from .parts import effects, full_footprint, pins, symbol

GRID = 2.54
CHAR = 1.1
FIELDS = {"lcsc": "LCSC", "mpn": "MPN", "datasheet": "Datasheet", "near": "Near", "block": "Block", "hand": "Hand"}


def snap(value):
    return round(round(value / GRID) * GRID, 2)


def current_design(home):
    """Parts and nets as drawn, in the shape `schematic` takes."""
    parts, nets, unused = {}, {}, []
    for ref, part in home.netlist().items():
        fields = part["fields"]
        parts[ref] = {"symbol": part["symbol"], "value": part["value"], "footprint": part["footprint"],
                      "dnp": part["dnp"], **{k: fields[v] for k, v in FIELDS.items() if fields.get(v)}}
        for pin, info in part["pins"].items():
            if info["type"].endswith("no_connect"):
                unused.append(f"{ref}.{pin}")
            elif not info["net"].startswith("unconnected-"):
                nets.setdefault(info["net"], []).append(f"{ref}.{pin}")
    return parts, nets, unused


def resolve(names, library):
    """'U1.7' and 'U1.VDD' as (ref, pin number); a name stands for every pin that has it."""
    found = []
    for name in names:
        ref, _, pin = name.partition(".")
        if ref not in library:
            raise ValueError(f"{name}: no part {ref}")
        numbers = pins_named(library[ref], pin)
        if not numbers:
            raise ValueError(f"{name}: {ref} has no pin {pin}; it has {', '.join(library[ref])}")
        found += [(ref, n) for n in numbers]
    return found


def schematic(project: str, parts: dict, nets: dict, no_connect: list[str] | None = None,
              powered: list[str] | None = None, merge: bool = False) -> dict:
    """Draw the schematic and save it as KiCad's.
    parts: {"U1": {"symbol": "Lib:Name", "value", "footprint": "Lib:Name" or "0402" for R, C, L and LED
    (the symbol's own when left out), "lcsc", "mpn", "datasheet": url, "block": sheet area it belongs to,
    "near": "U2.VDD" for a part that must sit by a pin, "hand": true for a part the user solders, which the factory
    leaves out, "dnp": true for one that is left off the board and out of every simulation}}.
    nets: {"GND": ["U1.GND", "C1.2"]}, pins by number or by name (a name takes every pin called that).
    no_connect: pins left open on purpose. powered: nets fed from off the board, ground included.
    merge: change the present schematic instead; a null part is removed, a net given replaces that net, and its
    pins and those in no_connect leave any other. Returns pins that are still open and parts without a footprint."""
    home = Project(project)
    home.dir.mkdir(parents=True, exist_ok=True)
    if merge:
        if 'generator "copperio"' not in home.sch.read_text(encoding="utf-8")[:300]:
            raise ValueError("This schematic was drawn elsewhere; edit it in KiCad so its drawing is kept")
        old_parts, old_nets, unused = current_design(home)
        parts = {r: p if p is None else old_parts.get(r, {}) | p for r, p in (old_parts | parts).items()}
        gone = {r for r, p in parts.items() if p is None}
        parts = {r: p for r, p in parts.items() if p}
        opened = no_connect or []
        no_connect = [n for n in unused if n.split(".")[0] not in gone] + opened
        powered = powered or re.findall(r'Flag" "([^"]*)"', home.sch.read_text(encoding="utf-8"))
        old_nets = {n: [p for p in ps if p.split(".")[0] not in gone] for n, ps in old_nets.items()}
    symbols, library, facts, default = {}, {}, {}, {}
    for ref, part in parts.items():
        if part.get("hand") and part.get("dnp"):
            raise ValueError(f"{ref} is both hand (soldered by the user) and dnp (left off the board); set one to false")
        name = part["symbol"]
        if name not in symbols:
            node = symbol(name, project)
            symbols[name] = [node[0], Quoted(name), *node[2:]]
            facts[name] = {p[1]: p[2] for p in children(node, "property") if p[1] in ("Datasheet", "Description")}
            default[name] = next((p[2] for p in children(node, "property") if p[1] == "Footprint"), "")
        library[ref] = {p["number"]: p | {"net": None} for p in pins(symbols[name])}
    wanted = {net: resolve(names or [], library) for net, names in nets.items()}
    if merge:
        moved = {pin for found in wanted.values() for pin in found} | set(resolve(opened, library))
        kept = {n: [p for p in resolve(names, library) if p not in moved] for n, names in old_nets.items()}
        wanted = kept | wanted
    for net, found in wanted.items():
        for ref, pin in found:
            if library[ref][pin]["net"] not in (None, net):
                raise ValueError(f"{ref}.{pin} is on both {library[ref][pin]['net']} and {net}")
            library[ref][pin]["net"] = net
    skipped = {pin for pin in resolve(no_connect or [], library) if not library[pin[0]][pin[1]]["net"]}
    open_pins = [f"{ref}.{n} ({p['name']})" for ref, found in library.items() for n, p in found.items()
                 if not p["net"] and (ref, n) not in skipped and p["type"] != "no_connect"]

    uid = lambda *key: Quoted(uuid5(NAMESPACE_URL, "/".join(map(str, (home.name, *key)))))
    root, drawn = uid("root"), []

    def place(ref, name, unit, x, y, above, footprint="", value="", fields=None, dnp=False, power=False):
        prop = lambda key, text, dy, hide: ["property", Quoted(key), Quoted(text), ["at", x, round(above + dy, 2), 0],
                                            effects(hide=hide)]
        drawn.append(["symbol", ["lib_id", Quoted(name)], ["at", x, y, 0], ["unit", unit], ["exclude_from_sim", "no"],
                      ["in_bom", "no" if power else "yes"], ["on_board", "no" if power else "yes"],
                      ["dnp", "yes" if dnp else "no"], ["uuid", uid(ref, unit)],
                      prop("Reference", ref, -GRID, power), prop("Value", value, 0, power),
                      prop("Footprint", footprint, 0, True),
                      *(prop(k, v, 0, True) for k, v in (fields or {}).items()),
                      ["instances", ["project", Quoted(home.name), ["path", Quoted(f"/{root}"),
                                                                    ["reference", Quoted(ref)], ["unit", unit]]]]])

    def label(net, x, y, angle):
        drawn.append(["global_label", Quoted(net), ["shape", "passive"], ["at", x, y, angle],
                      effects(justify="left" if angle in (0, 90) else "right"), ["uuid", uid("label", net, x, y)]])

    blocks = {}
    for ref, part in parts.items():
        blocks.setdefault(part.get("block", "Circuit"), []).append(ref)
    page, left, bottom, right = 380, 15.24, 25.4, 0
    for block, refs in blocks.items():
        x, y, row, top = left, bottom + 10.16, 0, bottom
        for ref in refs:
            part, found = parts[ref], library[ref]
            for unit in sorted({p["unit"] for p in found.values()} - {0}) or [1]:
                mine = {n: p for n, p in found.items() if p["unit"] in (0, unit)}
                text = lambda side: max([5] + [len(p["net"]) * CHAR + 6 for p in mine.values()
                                               if p["net"] and p["angle"] == side])
                xs, ys = [p["x"] for p in mine.values()], [p["y"] for p in mine.values()]
                west, east = text(0) - min(xs), text(180) + max(xs)
                north, south = text(270) + max(ys) + 6.35, text(90) - min(ys)
                if x + west + east > page:
                    x, y, row = left, y + row, 0
                px, py = snap(x + west), snap(y + north)
                place(ref, part["symbol"], unit, px, py, py - north + 6.35,
                      full_footprint(ref, part.get("footprint") or default[part["symbol"]]),
                      str(part.get("value") or part["symbol"].split(":")[1]),
                      facts[part["symbol"]] | {v: str(part[k]) for k, v in FIELDS.items() if part.get(k)},
                      part.get("dnp", False))
                seen = set()
                for number, pin in mine.items():
                    spot = (round(px + pin["x"], 2), round(py - pin["y"], 2))
                    if pin["net"] and spot not in seen:
                        label(pin["net"], *spot, int(pin["angle"] + 180) % 360)
                    elif (ref, number) in skipped:
                        drawn.append(["no_connect", ["at", *spot], ["uuid", uid("nc", ref, number)]])
                    seen.add(spot)
                x, row = x + west + east, max(row, north + south)
                right = max(right, x)
        bottom = y + row + 5.08
        drawn.append(["text", Quoted(block), ["exclude_from_sim", "no"], ["at", left, top + 5.08, 0],
                      effects(2.54, justify="left"), ["uuid", uid("title", block)]])
        drawn.append(["rectangle", ["start", left - 2.54, top], ["end", page + 2.54, round(bottom, 2)],
                      ["stroke", ["width", 0.15], ["type", "dash"]], ["fill", ["type", "none"]],
                      ["uuid", uid("frame", block)]])
        bottom += 5.08
    symbols["power:PWR_FLAG"] = ["symbol", Quoted("power:PWR_FLAG"), *symbol("power:PWR_FLAG")[2:]]
    powered = powered or [n for n in wanted if is_ground(n)]
    for i, net in enumerate(powered):
        x, y = snap(20 + i * 30), snap(bottom + 10)
        place(f"#FLG{i + 1:02}", "power:PWR_FLAG", 1, x, y, y - 5.08, value="PWR_FLAG", fields={"Flag": net}, power=True)
        label(net, x, y, 270)
    page_size = ["paper", Quoted("User"), page + 20, round(bottom + 40)]
    sheet = ["kicad_sch", ["version", 20250114], ["generator", Quoted("copperio")], ["uuid", root], page_size,
             ["lib_symbols", *symbols.values()], *drawn, ["sheet_instances", ["path", Quoted("/"), ["page", Quoted("1")]]]]
    home.sch.write_text("(" + "\n".join(map(dump, sheet)) + ")\n", encoding="utf-8")
    library_table(home, "symbols", symbols)
    if not home.pro.exists():
        home.pro.write_text("{}", encoding="utf-8")
    lonely = [net for net, found in wanted.items() if len(found) == 1]
    return {"file": str(home.sch), "parts": len(parts), "nets": len(wanted), "open_pins": open_pins,
            "single_pin_nets": lonely, "no_footprint": [r for r, p in parts.items() if not (
                p.get("footprint") or default[p["symbol"]])]}


TOOLS = [schematic]
