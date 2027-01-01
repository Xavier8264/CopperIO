"""Factory files, panels and pictures of the board."""
import cmath
import csv
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pypdfium2
from PIL import ImageOps

from .checks import signed
from .history import project_files, version_of
from .kicad import FABS, MAJOR, MM, Project, add_shape, by_hand, fill_zones, net_count, outline, pcbnew, rectangles, run, size_mm
from .parts import library_pads

ORDER = {
    "jlcpcb": {"site": "https://cart.jlcpcb.com/quote", "steps": [
        "Upload gerbers.zip and check the preview", "Copy order_as into the options",
        "For assembly, turn on PCB Assembly and upload bom.csv and cpl.csv",
        "Compare every polarised part with the board in the placement preview before paying"]},
    "pcbway": {"site": "https://www.pcbway.com/orderonline.aspx", "steps": [
        "Choose Quick-order PCB, upload gerbers.zip", "Copy order_as into the options",
        "For assembly, tick Assembly Service and upload bom.csv and cpl.csv when asked"]}}
BOMS = {
    "jlcpcb": {"Comment": "value", "Designator": "refs", "Footprint": "package", "LCSC Part #": "LCSC", "MPN": "MPN"},
    "pcbway": {"Line#": "line", "Quantity": "quantity", "Designator": "refs", "Manufacturer": "Manufacturer",
               "Mfg Part #": "MPN", "Distributor Part #": "LCSC", "Description": "value", "Package": "package",
               "Type": "mount"},
    "lcsc": {"Quantity": "quantity", "LCSC Part Number": "LCSC", "Manufacture Part Number": "MPN",
             "Customer Part Number": "refs"},
    "digikey": {"Quantity": "quantity", "Manufacturer Part Number": "MPN", "Customer Reference": "refs"},
    "any": {"Designator": "refs", "Quantity": "quantity", "Value": "value", "Package": "package",
            "Manufacturer": "Manufacturer", "MPN": "MPN", "LCSC": "LCSC", "Mount": "mount"}}


def write_csv(path, rows, columns):
    with open(path, "w", newline="", encoding="utf-8") as file:
        table = csv.writer(file)
        table.writerow(columns)
        table.writerows(rows)


def pack(target, files, root):
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for file in files:
            bundle.write(file, file.relative_to(root))


def fitted(board):
    return [f for f in board.GetFootprints() if not f.IsDNP()]


def mount(footprint):
    return "THT" if footprint.GetAttributes() & pcbnew.FP_THROUGH_HOLE else "SMD"


def bom_lines(home, board, copies=1):
    """The lines the factory fits, and those the user solders."""
    shapes = {f.GetReference(): f for f in fitted(board) if not f.GetAttributes() & pcbnew.FP_EXCLUDE_FROM_BOM}
    groups = {}
    for ref, part in home.netlist().items():
        if ref in shapes and not part["dnp"] and part["fields"].get("exclude_from_bom") != "yes":
            fields = {k: part["fields"].get(k, "") for k in ("LCSC", "MPN", "Manufacturer")}
            line = {"value": part["value"], "package": part["footprint"].split(":")[-1], **fields,
                    "mount": mount(shapes[ref])}
            groups.setdefault(by_hand(part), {}).setdefault(tuple(line.items()), []).extend(
                copy_name(ref, i) for i in range(copies))
    return [[dict(key) | {"refs": ",".join(refs), "quantity": len(refs), "line": i}
             for i, (key, refs) in enumerate(groups.get(hand, {}).items(), 1)] for hand in (False, True)]


def copy_name(ref, index):
    return f"{ref}_{index + 1}" if index else ref


def write_bom(path, lines, style):
    write_csv(path, [[line[k] for k in BOMS[style].values()] for line in lines], BOMS[style])


def library_spot(part, drawing, mirrored):
    """Where the factory's own drawing of a part has to go, and how far it must turn, for its pads to land on ours, as
    (position in mm with y up, angle, whether the pad numbers agree). None when it does not fit."""
    place = lambda at: complex(-at.x if mirrored else at.x, -at.y) / MM
    poles = {"A", "K"} & {name for names, _ in drawing for name in names}
    name = lambda pad: pad.GetPinFunction() if pad.GetPinFunction() in poles else pad.GetNumber()
    own = [(name(pad), place(pad.GetPosition())) for pad in part.Pads()]
    numbers = Counter(number for number, _ in own)
    middle = lambda spots: sum(spots) / len(spots)
    angle = part.GetOrientationDegrees()
    for by_number in (True, False):
        for quarter in range(0, 360, 90):
            turned = (180 - angle if mirrored else angle) + quarter
            pads = [(names, spot * cmath.rect(1, math.radians(turned))) for names, spot in drawing]
            if by_number:
                gaps = [spot - pad for number, spot in own if numbers[number] == 1
                        for names, pad in pads if number in names]
            elif len(own) == len(pads):
                shift = middle([spot for _, spot in own]) - middle([pad for _, pad in pads])
                gaps = [min((spot - pad for _, pad in pads), key=lambda gap: abs(gap - shift)) for _, spot in own]
            else:
                return None
            if len(gaps) > 1 and max(abs(gap - middle(gaps)) for gap in gaps) < 0.5:
                at = middle(gaps)
                return complex(-at.real, at.imag) if mirrored else at, turned, by_number
    return None


def placements(home, board, factory):
    """Rows of designator, x, y, side, rotation, and what is unsure about them. For JLCPCB each part is put where the
    factory's drawing of it fits the pads; without a drawing it goes by KiCad's angle, through-hole parts by the middle
    of their pads. A 'FT Rotation Offset' field overrides the angle."""
    netlist = home.netlist()
    hand = {ref for ref, part in netlist.items() if by_hand(part)}
    parts = [part for part in fitted(board) if not part.GetAttributes() & pcbnew.FP_EXCLUDE_FROM_POS_FILES
             and part.GetReference() not in hand and not (factory == "pcbway" and mount(part) == "THT")]
    codes = {ref: part["fields"].get("LCSC", "") for ref, part in netlist.items()}
    drawings = {}
    if factory == "jlcpcb":
        wanted = sorted({codes.get(part.GetReference(), "") for part in parts} - {""})
        with ThreadPoolExecutor(8) as pool:
            drawings = dict(zip(wanted, pool.map(library_pads, wanted)))
    rows, unmatched, unnumbered = [], [], []
    for part in parts:
        ref, at, angle = part.GetReference(), part.GetPosition(), part.GetOrientationDegrees()
        if mount(part) == "THT" and part.GetPadCount():
            box = pcbnew.BOX2I()
            for pad in part.Pads():
                box.Merge(pad.GetBoundingBox())
            at = box.Centre()
        at, mirrored = complex(at.x, -at.y) / MM, part.IsFlipped() and factory == "jlcpcb"
        if mirrored:
            angle = 180 - angle
        spot = library_spot(part, drawings.get(codes.get(ref), []), mirrored)
        if part.HasField("FT Rotation Offset"):
            angle += float(part.GetFieldText("FT Rotation Offset") or 0)
        elif spot:
            at, angle, numbered = spot
            unnumbered += [] if numbered else [ref]
        else:
            unmatched.append(ref)
        rows.append([ref, round(at.real, 4), round(at.imag, 4), "Bottom" if part.IsFlipped() else "Top",
                     round(angle % 360, 2)])
    unsure = [f"{text}: {', '.join(sorted(refs))}" for text, refs in (
        ("rotation taken from KiCad, not compared with the factory's library", unmatched),
        ("fits the factory's drawing by shape only, its pads are numbered differently", unnumbered)) if refs]
    return sorted(rows), unsure


def write_placements(path, rows):
    write_csv(path, rows, ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])


def copper(board):
    return ["F.Cu", *(f"In{i}.Cu" for i in range(1, board.GetCopperLayerCount() - 1)), "B.Cu"]


def gerbers(pcb, folder, target, extra=()):
    """Plot the layers a factory needs into one zip, and return the job file's description of the board."""
    folder.mkdir(parents=True)
    layers = [*copper(pcbnew.LoadBoard(str(pcb))), *(f"{side}.{kind}" for kind in ("Mask", "SilkS", "Paste")
                                                     for side in "FB"), "Edge.Cuts", *extra]
    run("pcb", "export", "gerbers", "--subtract-soldermask", "-l", ",".join(layers), "-o", f"{folder}/", pcb)
    run("pcb", "export", "drill", "--excellon-separate-th", "--generate-map", "-o", f"{folder}/", pcb)
    pack(target, sorted(folder.iterdir()), folder)
    return json.loads(next(folder.glob("*.gbrjob")).read_text(encoding="utf-8"))


def statistics(board, job):
    vias = [t for t in board.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
    tracks = [t for t in board.GetTracks() if t.Type() != pcbnew.PCB_VIA_T]
    holes = [v.GetDrillValue() for v in vias] + [min(p.GetDrillSize()) for f in board.GetFootprints()
                                                 for p in f.Pads() if p.GetDrillSize().x]
    general, mm = job["GeneralSpecs"], lambda sizes: round(min(sizes) / MM, 3) if sizes else None
    parts = [f for f in fitted(board) if f.GetPadCount()]
    shape = outline(board)
    return {"size_mm": size_mm(shape.BBox()), "area_cm2": round(shape.Area() / 1e14, 2),
            "layers": board.GetCopperLayerCount(), "thickness_mm": general["BoardThickness"],
            "finish": general.get("Finish", "None"), "smallest_track_mm": mm([t.GetWidth() for t in tracks]),
            "smallest_hole_mm": mm(holes), "holes": len(holes), "vias": len(vias),
            "track_length_mm": round(sum(t.GetLength() for t in tracks) / MM, 1),
            "parts_top": sum(not f.IsFlipped() for f in parts), "parts_bottom": sum(f.IsFlipped() for f in parts),
            "nets": net_count(board)}


def test_points(board):
    for part in board.GetFootprints():
        for pad in part.Pads():
            if part.GetReference().startswith("TP") or pad.GetProperty() == pcbnew.PAD_PROP_TESTPOINT:
                at = pad.GetPosition()
                yield [part.GetReference(), pad.GetNetname(), round(at.x / MM, 4), round(-at.y / MM, 4),
                       "Bottom" if part.IsFlipped() else "Top"]


def poured(board):
    return sum(zone.GetFilledPolysList(layer).Area() for zone in board.Zones() for layer in zone.GetLayerSet().Seq())


def unfinished(home, board, report):
    """Why these files are only a draft."""
    run("pcb", "drc", "--format", "json", "--severity-error", "-o", report, home.pcb)
    found = json.loads(report.read_text(encoding="utf-8"))
    reasons = [] if signed(home.pro) else ["the board is not signed off; approve the release step"]
    if found["unconnected_items"]:
        reasons.append(f"{len(found['unconnected_items'])} connections are not routed")
    if found["violations"]:
        reasons.append(f"{len(found['violations'])} design rule errors")
    before = poured(board)
    fill_zones(board)
    if abs(poured(board) - before) > 0.01 * max(before, 1e12):
        reasons.append("copper pours are out of date; refill them")
    return reasons


def beyond(limits, facts):
    """What this factory cannot make as the board stands."""
    checks = (("smallest_track_mm", limits["track"]), ("smallest_hole_mm", limits["limits"]["via_drill"]))
    problems = [f"{name.replace('_', ' ')} is {facts[name]}, the limit is {least}"
                for name, least in checks if facts[name] and facts[name] < least]
    if facts["layers"] > limits["layers"]:
        problems.append(f"{facts['layers']} layers, the limit is {limits['layers']}")
    return problems


def interactive_bom(pcb, folder):
    if importlib.util.find_spec("InteractiveHtmlBom"):
        subprocess.run([sys.executable, "-m", "InteractiveHtmlBom.generate_interactive_bom", "--no-browser",
                        "--dest-dir", str(folder), "--name-format", "interactive-bom", str(pcb)], check=True,
                       capture_output=True, env=os.environ | {"INTERACTIVE_HTML_BOM_NO_DISPLAY": "1"})


def export_factory(project: str, factory: str = "") -> dict:
    """Write every file needed to order the board into output/fab, and one zip for the factory (jlcpcb or pcbway;
    defaults to the spec's fab). Covers Gerbers, drills, BOM, pick and place, IPC-2581, ODB++, test netlist, drawings,
    stack-up, stencil, STEP, GLB, DXF, KiCad project, schematic and reports. While draft_because is not empty the zip
    is named DRAFT and must not be ordered from. The answer says what to order the board as, how to upload it, and which
    parts the user has to buy and solder."""
    home = Project(project)
    factory = factory or home.spec.get("fab", "jlcpcb")
    order, board, out = ORDER[factory], home.load(), home.out / "fab"
    shutil.rmtree(out, ignore_errors=True)
    bare, assembly, product, describe = (out / name for name in ("bare-board", "assembly", "product", "describe"))
    for folder in (bare, assembly, product, describe):
        folder.mkdir(parents=True)
    job = gerbers(home.pcb, bare / "gerbers", out / "gerbers.zip")
    facts = statistics(board, job)
    (describe / "statistics.json").write_text(json.dumps(facts, indent=1), encoding="utf-8")
    write_csv(bare / "stackup.csv", [[layer.get(k, "") for k in ("Name", "Type", "Material", "Thickness", "Color")]
                                     for layer in job["MaterialStackup"]],
              ["Name", "Type", "Material", "Thickness mm", "Color"])
    (lines, hand), (spots, unsure) = bom_lines(home, board), placements(home, board, factory)
    write_bom(out / "bom.csv", lines, factory)
    write_placements(out / "cpl.csv", spots)
    for style in BOMS:
        write_bom(assembly / f"bom-{style}.csv", lines, style)
    write_csv(assembly / "test-points.csv", test_points(board), ["Designator", "Net", "X", "Y", "Side"])
    stencil = [p for p in (bare / "gerbers").iterdir() if p.suffix in (".gtp", ".gbp", ".gm1")]
    pack(assembly / "stencil.zip", stencil, bare / "gerbers")
    pdf = ("export", "pdf", "--mode-single")
    jobs = [("export", "ipc2581", "--bom-col-mfg-pn", "MPN", "--bom-col-mfg", "Manufacturer", "-o",
             bare / "ipc2581.xml"),
            ("export", "odb", "-o", bare / "odb.zip"), ("export", "ipcd356", "-o", bare / "netlist.ipc"),
            (*pdf, "--ibt", "-l", "Edge.Cuts,Dwgs.User,Cmts.User", "-o", bare / "fabrication.pdf"),
            (*pdf, "-l", "F.Fab,F.SilkS,Edge.Cuts", "-o", assembly / "top.pdf"),
            (*pdf, "--mirror", "-l", "B.Fab,B.SilkS,Edge.Cuts", "-o", assembly / "bottom.pdf"),
            ("export", "dxf", "--mode-single", "--ou", "mm", "-l", "Edge.Cuts", "-o", product / "outline.dxf"),
            ("export", "step", "--subst-models", "-f", "-o", product / f"{home.name}.step"),
            ("export", "glb", "--subst-models", "--include-tracks", "--include-pads", "--include-zones",
             "--include-silkscreen", "--include-soldermask", "-f", "-o", product / f"{home.name}.glb"),
            ("export", "pdf", "--mode-multipage", "--cl", "Edge.Cuts", "-l",
             ",".join([*copper(board), "F.SilkS", "B.SilkS", "F.Mask", "B.Mask"]),
             "-o", describe if MAJOR == "9" else describe / f"{home.name}.pdf")]
    with ThreadPoolExecutor(4) as pool:
        draws = [pool.submit(run, "pcb", *args, home.pcb) for args in jobs]
        draws.append(pool.submit(interactive_bom, home.pcb, assembly))
        if home.sch.exists():
            draws.append(pool.submit(run, "sch", "export", "pdf", "-o", describe / "schematic.pdf", home.sch))
        said = "".join(draw.result() or "" for draw in draws)
    if absent := sorted(set(re.findall(r"Could not add 3D model for (\S+)\.", said))):
        unsure.append(f"no 3D model, so missing from the STEP and GLB files: {', '.join(absent)}")
    pack(product / "kicad.zip", project_files(home), home.dir)
    draft = unfinished(home, board, describe / "design-rules.json")
    target = out / f"{home.name}-{factory}{'-DRAFT' if draft else ''}.zip"
    case = home.out / "case"
    pack(target, [p for folder in (out, case) for p in sorted(folder.rglob("*")) if p.is_file() and p != target],
         home.out)
    key = "LCSC" if factory == "jlcpcb" else "MPN"
    return {"zip": str(target), "folder": str(out), "draft_because": draft,
            f"parts_without_{key}": [line["refs"] for line in lines if not line[key]],
            "factory_cannot_make": beyond(FABS[factory], facts), "order_as": facts, "order_at": order["site"],
            "how_to_upload": order["steps"], "parts_placed": len(spots), "buy_and_solder_by_hand": hand,
            "unverified": [*unsure, "part rotations: compare each polarised part with the factory's placement preview"]}


def edge(shape, along, vertical, last):
    """Where a board's first or last edge lies at one position along it."""
    box = shape.BBox()
    low, high = (box.GetTop(), box.GetBottom()) if vertical else (box.GetLeft(), box.GetRight())
    step = MM // 50
    for at in range(high - step, low, -step) if last else range(low + step, high, step):
        if shape.Contains(pcbnew.VECTOR2I(*((along, at) if vertical else (at, along)))):
            return at
    raise ValueError("The board outline leaves no place for a panel tab")


def tab_places(board, box, vertical):
    """Positions for tabs along the top and bottom edges, or left and right, clear of the parts beside them."""
    start, length = (box.GetLeft(), box.GetWidth()) if vertical else (box.GetTop(), box.GetHeight())
    low, high = (box.GetTop(), box.GetBottom()) if vertical else (box.GetLeft(), box.GetRight())
    blocked = []
    for part in board.GetFootprints():
        for body, room in [(part.GetBoundingBox(False), -0.5 * MM),
                           *((pad.GetBoundingBox(), 0.7 * MM) for pad in part.Pads())]:
            x, y = (body.GetLeft(), body.GetRight()), (body.GetTop(), body.GetBottom())
            span, reach = (x, y) if vertical else (y, x)
            if reach[0] < low + room or reach[1] > high - room:
                blocked.append(span)
    count = max(1, round(length / (40 * MM)) + (length > 20 * MM))
    free = [at for at in range(start + 3 * MM, start + length - 3 * MM + 1, MM // 2)
            if all(at + 3 * MM < a or at - 3 * MM > b for a, b in blocked)]
    if not free:
        return []
    ideal = [start + length * (2 * i + 1) / (2 * count) for i in range(count)]
    return sorted({min(free, key=lambda at: abs(at - want)) for want in ideal})


def add_pad(board, at, size, drill=0, layer=pcbnew.F_Cu):
    """A tooling hole or mouse bite when drilled, otherwise a fiducial."""
    part = pcbnew.FOOTPRINT(board)
    pad = pcbnew.PAD(part)
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(pcbnew.VECTOR2I(size, size))
    if drill:
        pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        pad.SetDrillSize(pcbnew.VECTOR2I(drill, drill))
        pad.SetLayerSet(pcbnew.PAD.UnplatedHoleMask())
    else:
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        layers = pcbnew.LSET()
        layers.AddLayer(layer)
        layers.AddLayer(pcbnew.F_Mask if layer == pcbnew.F_Cu else pcbnew.B_Mask)
        pad.SetLayerSet(layers)
        pad.SetLocalSolderMaskMargin(size // 2)
        pad.SetLocalClearance(size // 2)
    part.Add(pad)
    part.SetAttributes(pcbnew.FP_EXCLUDE_FROM_POS_FILES | pcbnew.FP_EXCLUDE_FROM_BOM | pcbnew.FP_BOARD_ONLY)
    part.Reference().SetVisible(False)
    part.Value().SetVisible(False)
    part.SetPosition(pcbnew.VECTOR2I(*map(round, at)))
    board.Add(part)


def draw(board, layer, points, width):
    for a, b in zip(points, points[1:]):
        add_shape(board, pcbnew.SHAPE_T_SEGMENT, layer, *(pcbnew.VECTOR2I(*map(round, p)) for p in (a, b)), width=width)


def panelize(project: str, rows: int = 2, cols: int = 2, method: str = "mousebites", rail_mm: float = 5) -> dict:
    """Put several copies of the board on one sheet with rails, fiducials and tooling holes, and write its board file,
    gerbers.zip, bom.csv and cpl.csv to output/panel. method is mousebites (small tabs that snap off, any outline)
    or vscore (straight cut lines, rectangular boards only)."""
    home = Project(project)
    board, out = home.load(), home.out / "panel"
    factory, score = home.spec.get("fab", "jlcpcb"), method == "vscore"
    everything = [*board.GetFootprints(), *board.GetTracks(), *board.Zones(), *board.GetDrawings()]
    if not score and not tab_places(board, outline(board).BBox(), True):
        centre = outline(board).BBox().Centre()
        for item in everything:
            item.Rotate(centre, pcbnew.EDA_ANGLE(90, pcbnew.DEGREES_T))
        if not tab_places(board, outline(board).BBox(), True):
            raise ValueError("Parts fill every edge, so there is no place for panel tabs; ask the factory to panel it")
    shape = outline(board)
    (lines, hand), (spots, unsure) = bom_lines(home, board, rows * cols), placements(home, board, factory)
    box = shape.BBox()
    width, height, gap, rail = box.GetWidth(), box.GetHeight(), 0 if score else 2 * MM, round(rail_mm * MM)
    if score and shape.Outline(0).Area() < 0.999 * width * height:
        raise ValueError("V-score needs a rectangular board; use mousebites")
    over = [f.GetReference() for f in board.GetFootprints() if any(
        d > gap / 2 for d in (box.GetLeft() - f.GetBoundingBox(False).GetLeft(),
                              f.GetBoundingBox(False).GetRight() - box.GetRight(),
                              box.GetTop() - f.GetBoundingBox(False).GetTop(),
                              f.GetBoundingBox(False).GetBottom() - box.GetBottom()))]
    down, across = ([] if score else tab_places(board, box, vertical) for vertical in (True, False))

    for part in board.GetFootprints():
        for item in list(part.GraphicalItems()):
            if item.GetLayer() == pcbnew.Edge_Cuts:
                part.Delete(item)
    items = [item for item in everything if item.GetLayer() != pcbnew.Edge_Cuts]
    for item in list(board.GetDrawings()):
        if item.GetLayer() == pcbnew.Edge_Cuts:
            board.Delete(item)
    nets = [net for net in board.GetNetsByName().values() if net.GetNetname()]
    sheet, all_spots, bites = pcbnew.SHAPE_POLY_SET(shape), list(spots), []
    for index in range(1, rows * cols):
        dx, dy = index % cols * (width + gap), index // cols * (height + gap)
        move, own = pcbnew.VECTOR2I(dx, dy), {}
        for net in nets:
            own[net.GetNetname()] = pcbnew.NETINFO_ITEM(board, f"{net.GetNetname()}#{index + 1}")
            board.Add(own[net.GetNetname()])
        for item in items:
            twin = pcbnew.BOARD_ITEM.Duplicate(item)
            twin.Move(move)
            for part in twin.Pads() if isinstance(twin, pcbnew.FOOTPRINT) else [twin]:
                if isinstance(part, pcbnew.BOARD_CONNECTED_ITEM) and part.GetNetname():
                    part.SetNet(own[part.GetNetname()])
            board.Add(twin)
        copy = pcbnew.SHAPE_POLY_SET(shape)
        copy.Move(move)
        sheet.BooleanAdd(copy)
        all_spots += [[copy_name(ref, index), round(x + dx / MM, 4), round(y - dy / MM, 4), side, angle]
                      for ref, x, y, side, angle in spots]

    left, top = box.GetLeft(), box.GetTop()
    right = left + cols * width + (cols - 1) * gap
    bottom = top + rows * height + (rows - 1) * gap
    ends = (top - gap - rail, bottom + gap + rail)
    for low, high in ((ends[0], top - gap), (bottom + gap, ends[1])):
        sheet.BooleanAdd(rectangles([(left, low, right, high)]))
    half = 2.5 * MM
    for vertical, places, count, lanes, size in ((True, down, rows, cols, height), (False, across, cols, rows, width)):
        for place in places:
            near, far = (max(edge(shape, round(place + d), vertical, False) for d in (-half, 0, half)),
                         min(edge(shape, round(place + d), vertical, True) for d in (-half, 0, half)))
            for lane in range(lanes):
                offset = lane * ((width if vertical else height) + gap)
                for seam in range(0 if vertical else 1, count + (1 if vertical else 0)):
                    shift = seam * (size + gap)
                    first = far + shift - size - gap if seam else ends[0] + rail
                    second = near + shift if seam < count else ends[1] - rail
                    a, b = place + offset - half, place + offset + half
                    sheet.BooleanAdd(rectangles([(a, first, b, second) if vertical else (first, a, second, b)]))
                    for step in range(7):
                        at = round(place + (step - 3) * 0.8 * MM)
                        for own, last, base in ((seam, True, shift - size - gap), (seam < count, False, shift)):
                            if own:
                                beyond_edge = MM // 4 if last else -MM // 4
                                spot = (at + offset, edge(shape, at, vertical, last) + beyond_edge + base)
                                bites.append(spot if vertical else spot[::-1])
    sheet.Simplify()
    for i in range(sheet.OutlineCount()):
        for chain in [sheet.Outline(i), *(sheet.Hole(i, h) for h in range(sheet.HoleCount(i)))]:
            points = [(chain.CPoint(k).x, chain.CPoint(k).y) for k in range(chain.PointCount())]
            draw(board, pcbnew.Edge_Cuts, [*points, points[0]], MM // 20)
    for spot in bites:
        add_pad(board, spot, MM // 2, MM // 2)
    for x, y in ((left, top), (right, top), (left, bottom), (right, bottom)):
        inward, outer = (1 if x == left else -1), y == top
        middle = ends[0] + rail / 2 if outer else ends[1] - rail / 2
        add_pad(board, (x + inward * 2.5 * MM, middle), 2 * MM, 2 * MM)
        if (x, y) != (right, bottom):
            for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
                add_pad(board, (x + inward * 7 * MM, middle), MM, layer=layer)
    if score:
        for i in range(rows + 1):
            draw(board, pcbnew.Cmts_User, [(left, top + i * height), (right, top + i * height)], MM // 10)
        for i in range(1, cols):
            draw(board, pcbnew.Cmts_User, [(left + i * width, ends[0]), (left + i * width, ends[1])], MM // 10)
        label = pcbnew.PCB_TEXT(board)
        label.SetText("V-CUT")
        label.SetLayer(pcbnew.Cmts_User)
        label.SetPosition(pcbnew.VECTOR2I(right + 6 * MM, top))
        board.Add(label)

    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    pcb = out / f"{home.name}-panel.kicad_pcb"
    pcbnew.SaveBoard(str(pcb), board, True)
    if home.pro.exists():
        shutil.copy(home.pro, pcb.with_suffix(".kicad_pro"))
    job = gerbers(pcb, out / "gerbers", out / "gerbers.zip", ["Cmts.User"] if score else [])
    write_bom(out / "bom.csv", lines, factory)
    write_placements(out / "cpl.csv", all_spots)
    size = [round((right - left) / MM, 2), round((ends[1] - ends[0]) / MM, 2)]
    notes = ["V-score panels must measure at least 70 x 70 mm at JLCPCB"] if score and min(size) < 70 else []
    if over:
        notes.append(f"{', '.join(over)} reach past the board edge and may hit the next board")
    return {"folder": str(out), "board": str(pcb), "boards": rows * cols, "size_mm": size,
            "layers": job["GeneralSpecs"]["LayerNumber"], "notes": notes, "buy_and_solder_by_hand": hand,
            "unverified": unsure}


def view(project: str, what: str = "3d", side: str = "top", page: int = 1, version: int = 0) -> Path:
    """A picture of the board: 3d, copper, or schematic (page is its sheet). side is top or bottom.
    version shows an earlier one from versions."""
    if version:
        with tempfile.TemporaryDirectory() as folder:
            picture = view(str(version_of(project, version, folder)), what, side, page)
            Project(project).out.mkdir(parents=True, exist_ok=True)
            return Path(shutil.copy(picture, Project(project).out / f"version-{version}-{picture.name}"))
    home = Project(project)
    home.out.mkdir(parents=True, exist_ok=True)
    target = home.out / f"{what}-{side if what != 'schematic' else page}.png"
    if what == "3d":
        run("pcb", "render", "--side", side, "-w", 1600, "-h", 1200, "--background", "opaque", "-o", target, home.pcb)
        return target
    sheet = target.with_suffix(".pdf")
    if what == "schematic":
        run("sch", "export", "pdf", "-o", sheet, home.sch)
    else:
        mark = "FB"[side == "bottom"]
        run("pcb", "export", "pdf", "--mode-single", "-l", f"{mark}.Cu,{mark}.Mask,{mark}.SilkS,Edge.Cuts", "-o",
            sheet, *(["--mirror"] if side == "bottom" else []), home.pcb)
    drawing = pypdfium2.PdfDocument(sheet)[page - 1 if what == "schematic" else 0]
    left, top, right, bottom = ImageOps.invert(drawing.render().to_pil().convert("L")).getbbox()
    width, height = drawing.get_size()
    crop = tuple(max(0, v - 5) for v in (left, height - bottom, width - right, top))
    scale = 2000 / max(right - left + 10, bottom - top + 10)
    drawing.render(scale=scale, crop=crop).to_pil().save(target)
    return target


TOOLS = [export_factory, panelize, view]
