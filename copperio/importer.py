"""Boards from other tools, turned into a KiCad project."""
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from . import drawing
from .history import new_net, project_files, snapshot
from .kicad import (FIELDS, MAJOR, MM, Project, board_netlist, edges, library_table, net_count, pcbnew, run, size_mm,
                    standard)
from .spec import record

LIBRARY = "imported"
LOAD = """
import os, sys, pcbnew
kinds = pcbnew.PCB_IO_MGR
board = kinds.Load(getattr(kinds, sys.argv[1]), sys.argv[2])
pcbnew.SaveBoard(sys.argv[3], board)
os._exit(0)
"""


def unpack(paths, folder):
    """Every file given, with folders and zips opened up."""
    found = []
    for path in map(lambda p: Path(p).expanduser().resolve(), paths):
        if not path.exists():
            raise FileNotFoundError(path)
        if path.is_dir():
            found += [p for p in path.rglob("*") if p.is_file()]
        elif (path.suffix.lower() == ".zip" and zipfile.is_zipfile(path)
              and "project.json" not in zipfile.ZipFile(path).namelist()):
            inner = Path(tempfile.mkdtemp(dir=folder))
            zipfile.ZipFile(path).extractall(inner)
            found += unpack([p for p in inner.rglob("*") if p.is_file()], folder)
        else:
            found.append(path)
    return found


def easyeda(path):
    """An EasyEDA Standard file's contents, taken out of the wrapper its server adds, or None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and "dataStr" in data:
        inner = data["dataStr"]
        data = {**(json.loads(inner) if isinstance(inner, str) else inner), "title": data.get("title", "Sheet")}
    return data if isinstance(data, dict) and ("head" in data or "schematics" in data) else None


def sort_out(files, work, wanted):
    """The board's KiCad importer and file, and a function that reads its schematic."""
    by = lambda suffix: sorted(p for p in files if p.suffix.lower() == suffix)
    if by(".pcbdoc"):
        return "ALTIUM_DESIGNER", pick(by(".pcbdoc"), wanted), by(".schdoc") and (
            lambda: drawing.read_altium(by(".schdoc")))
    if by(".brd"):
        return "EAGLE", (board := pick(by(".brd"), wanted)), by(".sch") and (
            lambda: drawing.read_eagle(next((p for p in by(".sch") if p.stem == board.stem), by(".sch")[0])))
    for path in by(".epro") + by(".zip"):
        return easyeda_pro(path, work, wanted)
    found = [(path, data) for path in by(".json") if (data := easyeda(path))]
    boards = [(path, data) for path, data in found if str(data.get("head", {}).get("docType")) == "3"]
    if boards:
        chosen = pick([path for path, _ in boards], wanted)
        plain = work / f"{chosen.stem}.json"
        plain.write_text(json.dumps(dict(boards)[chosen], ensure_ascii=False), encoding="utf-8")
        sheets = [page for _, data in found for page in data.get("schematics", [])]
        sheets += [{"title": data.get("title", path.stem), "dataStr": data} for path, data in found
                   if str(data.get("head", {}).get("docType")) == "1"]
        return "EASYEDA", plain, sheets and (lambda: drawing.read_easyeda({"schematics": sheets}))
    if by(".asc"):
        return "PADS", pick(by(".asc"), wanted), None
    if by(".pcb"):
        return "PCAD", pick(by(".pcb"), wanted), None
    raise ValueError("No board found. Give KiCad, Altium (.PcbDoc), EAGLE 6 or newer (.brd), EasyEDA (.json, .epro), "
                     "PADS ASCII (.asc) or P-CAD ASCII (.pcb) files, their folder, or a zip")


def pick(paths, wanted):
    chosen = [p for p in paths if p.stem == wanted] if wanted else paths
    if len(chosen) != 1:
        raise ValueError(f"Say which board to import: {', '.join(p.stem for p in paths)}")
    return chosen[0]


def easyeda_pro(path, work, wanted):
    """KiCad cannot choose between boards in a project, so give it a copy that holds only one."""
    archive = zipfile.ZipFile(path)
    project = json.loads(archive.read("project.json"))
    names = {key: value if isinstance(value, str) else value["title"] for key, value in project["pcbs"].items()}
    chosen = [key for key, name in names.items() if not wanted or name == wanted]
    if len(chosen) != 1:
        raise ValueError(f"Say which board to import: {', '.join(names.values())}")
    single = work / (re.sub(r"[^\w-]", "_", names[chosen[0]]) + ".epro")
    with zipfile.ZipFile(single, "w", zipfile.ZIP_DEFLATED) as copy:
        for name in archive.namelist():
            if name != "project.json":
                copy.writestr(name, archive.read(name))
        copy.writestr("project.json", json.dumps(project | {"pcbs": {chosen[0]: names[chosen[0]]}}))
    return "EASYEDAPRO", single, lambda: drawing.read_easyeda_pro(path, chosen[0])


def convert(kind, source, target):
    """Run KiCad's importer in its own process, because it can crash on a bad file."""
    if MAJOR != "9":
        report = target.with_suffix(".json")
        run("pcb", "import", "--report-format", "json", "--report-file", report, "-o", target, source, timeout=600)
        text = target.read_text(encoding="utf-8")
        lost = text.count('(layer "UNDEFINED")')
        target.write_text(text.replace('(layer "UNDEFINED")', '(layer "Dwgs.User")'), encoding="utf-8")
        return json.loads(report.read_text(encoding="utf-8"))["warnings"] + (
            [f"{lost} drawings from layers KiCad does not have were put on Dwgs.User"] if lost else [])
    if kind in ("EAGLE", "PADS"):
        raise ValueError(f"Importing {kind} boards needs KiCad 10")
    done = subprocess.run([sys.executable, "-c", LOAD, kind, str(source), str(target)], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=600)
    if not target.exists():
        raise ValueError(f"KiCad could not read {source.name}: {done.stderr.strip().splitlines()[-1:]}")
    said = Counter(re.findall(r"Warning: (.*)", done.stderr))
    skipped = [match[1] for text in list(said) if (match := re.match(r"Layer '(.*)' could not be mapped", text))
               and said.pop(text)]
    return [f"{text} ({count} times)" if count > 1 else text for text, count in said.items()] + (
        [f"layers without a KiCad match, left out if they held anything: {', '.join(skipped)}"] if skipped else [])


def close_outline(board):
    """Join the loose ends on Edge.Cuts, nearest first, and return the lines drawn. Draws none if that does not
    close it."""
    ends = Counter()
    for item in board.GetDrawings():
        if item.GetLayer() == pcbnew.Edge_Cuts and item.GetShape() in (pcbnew.SHAPE_T_SEGMENT, pcbnew.SHAPE_T_ARC):
            ends.update([tuple(item.GetStart()), tuple(item.GetEnd())])
    loose, lines = [p for p, count in ends.items() if count % 2], []
    while len(loose) > 1:
        a, b = min(((a, b) for i, a in enumerate(loose) for b in loose[i + 1:]), key=lambda pair: math.dist(*pair))
        line = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_SEGMENT)
        line.SetStart(pcbnew.VECTOR2I(*a))
        line.SetEnd(pcbnew.VECTOR2I(*b))
        line.SetLayer(pcbnew.Edge_Cuts)
        line.SetWidth(MM // 20)
        board.Add(line)
        loose = [p for p in loose if p not in (a, b)]
        lines.append(line)
    if edges(board).OutlineCount():
        return lines
    for line in lines:
        board.Delete(line)
    return []


def agree(home, board):
    """Check the schematic drawn for KiCad against the copper, name the board's nets as KiCad names the schematic's,
    and say where the two differ."""
    drawn, copper = home.netlist(), board_netlist(board)
    pairs, differ = defaultdict(Counter), []
    for ref in drawn.keys() & copper.keys():
        for pin, info in copper[ref]["pins"].items():
            other = drawn[ref]["pins"].get(pin)
            if info["net"] and other:
                pairs[info["net"]][other["net"]] += 1
            elif info["net"]:
                differ.append(f"{ref} pad {pin} is on net {info['net']} but has no pin in the schematic")
    joined = defaultdict(set)
    for net, names in pairs.items():
        joined[names.most_common(1)[0][0]].add(net)
        if len(names) > 1:
            differ.append(f"board net {net} is {len(names)} nets in the schematic: {', '.join(names)}")
    differ += [f"schematic net {name} is {len(nets)} nets on the board: {', '.join(sorted(nets))}"
               for name, nets in joined.items() if len(nets) > 1]
    for title, refs in (("schematic", drawn.keys() - copper.keys()), ("board", copper.keys() - drawn.keys() - {""})):
        if refs:
            differ.append(f"only in the {title}: {', '.join(sorted(refs))}")
    for part in board.GetFootprints():
        pins = drawn.get(part.GetReference(), {"pins": {}})["pins"]
        for pad in part.Pads():
            name = pins.get(pad.GetNumber(), {"net": ""})["net"]
            if not pad.GetNetname() and name.startswith("unconnected-"):
                pad.SetNet(board.FindNet(name) or new_net(board, name))
    for name, nets in joined.items():
        if len(nets) == 1:
            board.FindNet(*nets).SetNetname(name)
    return differ


def adopt(home, sheets, board):
    """Write the schematic and tie each footprint to its symbol."""
    for sheet in sheets:
        for part in sheet.parts:
            part.fields = standard(part.fields)
    sheets = [sheet for sheet in sheets if sheet.parts or sheet.wires]
    paths = drawing.Writer(sheets, home.dir, home.name, LIBRARY).write()
    library_table(home, "symbols", [f"{LIBRARY}:"])
    fields = {part.ref: part.fields for sheet in sheets for part in sheet.parts}
    values = {part.ref: part.value for sheet in sheets for part in sheet.parts}
    for part in board.GetFootprints():
        ref = part.GetReference()
        if ref in paths:
            part.SetPath(pcbnew.KIID_PATH(paths[ref]))
            if not part.Value().IsVisible() or part.Value().GetLayer() in (pcbnew.F_Fab, pcbnew.B_Fab):
                part.SetValue(values[ref])
        for name in FIELDS:
            if fields.get(ref, {}).get(name):
                part.SetField(name, fields[ref][name])
        for field in part.GetFields():
            if field.GetName() in FIELDS:
                field.SetVisible(False)


def keep_footprints(home, board):
    """Save the board's footprints as the project's own library, so parts can be placed again."""
    folder = home.dir / f"{LIBRARY}.pretty"
    folder.mkdir()
    for part in board.GetFootprints():
        name = drawing.tidy(str(part.GetFPID().GetLibItemName())) or "Footprint"
        part.SetFPID(pcbnew.LIB_ID(LIBRARY, name))
        if not (folder / f"{name}.kicad_mod").exists():
            spare = pcbnew.BOARD_ITEM.Duplicate(part)
            if spare.IsFlipped():
                spare.Flip(spare.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            spare.SetOrientationDegrees(0)
            spare.SetPosition(pcbnew.VECTOR2I(0, 0))
            for pad in spare.Pads():
                pad.SetNetCode(0)
            pcbnew.PCB_IO_KICAD_SEXPR().FootprintSave(str(folder), spare)
    library_table(home, "footprints", [f"{LIBRARY}:"])


def import_design(paths: list[str], project: str, board: str = "", close: bool = False) -> dict:
    """Bring a finished design into a new project folder. paths are files, a folder or a zip from KiCad 6 or newer,
    Altium Designer, EAGLE 6 or newer, Fusion Electronics, EasyEDA (JSON or .epro), PADS ASCII or P-CAD ASCII.
    Give the schematic with the board: without it only the parts and connections in the copper are known. The originals
    are not touched and nothing is moved. board names one when the files hold several. close joins the loose ends of
    an outline that does not close. differs lists where schematic and board disagree; unverified lists what the import
    could not carry over or confirm."""
    folder = Path(project).expanduser().resolve()
    if folder.exists() and any(folder.iterdir()):
        raise ValueError(f"{folder} is not empty")
    differs, unverified = [], []
    with tempfile.TemporaryDirectory() as work:
        files = unpack(paths, work)
        own = [p for p in files if p.suffix == ".kicad_pcb"]
        if own:
            own = own if board else [p for p in own if len(p.parts) == min(len(q.parts) for q in own)]
            source, kind = Project(pick(own, board)), "KICAD"
            folder.mkdir(parents=True, exist_ok=True)
            for path in project_files(source):
                (folder / path.relative_to(source.dir)).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, folder / path.relative_to(source.dir))
            home = Project(folder / f"{source.name}.kicad_pro")
            layout = home.load()
        else:
            kind, source, read = sort_out(files, Path(work), board)
            raw = Path(work) / "raw.kicad_pcb"
            unverified += convert(kind, source, raw)
            sheets = read() if read else []
            folder.mkdir(parents=True, exist_ok=True)
            home = Project(folder / (re.sub(r"[^\w-]", "_", source.stem) + ".kicad_pro"))
            layout = pcbnew.LoadBoard(str(raw))
            keep_footprints(home, layout)
            if sheets:
                adopt(home, sheets, layout)
                differs = agree(home, layout)
            pcbnew.SaveBoard(str(home.pcb), layout)
            before, after = (len(re.findall(r"\(teardrop\s", path.read_text(encoding="utf-8")))
                             for path in (raw, home.pcb))
            if after < before:
                unverified.append(f"KiCad removed {before - after} of {before} teardrops, which can open a connection")
            layout = home.load()
    if close and not edges(layout).OutlineCount():
        unverified += [f"joined a {line.GetLength() / MM:.2f} mm gap in the outline" for line in close_outline(layout)]
    copper = [zone for zone in layout.Zones() if not zone.GetIsRuleArea()]
    empty = [zone for zone in copper if not zone.IsFilled()]
    if empty and kind != "KICAD":
        for rank, zone in enumerate(sorted(copper, key=lambda z: (z.GetAssignedPriority(), -z.Outline().Area()))):
            zone.SetAssignedPriority(rank)
        pcbnew.ZONE_FILLER(layout).Fill(pcbnew.ZONES(empty))
        unverified.append(f"{len(empty)} copper areas came without their fill, so KiCad poured them")
    if kind != "KICAD" or close:
        home.save(layout)
    if not home.sch.exists():
        unverified.append("no schematic was given, so parts and connections come from the copper alone")
    if not edges(layout).OutlineCount():
        drawn = [f.GetReference() for f in layout.GetFootprints()
                 if any(item.GetLayer() == pcbnew.Edge_Cuts for item in f.GraphicalItems())]
        unverified.append("the board outline does not close" + (
            ", even with its loose ends joined; correct it in KiCad" if close else
            "; import again with close to join it")
            + (f". These parts also draw on it: {', '.join(drawn)}" if drawn else ""))
    shape = edges(layout)
    layout.BuildConnectivity()
    tracks = [t for t in layout.GetTracks() if t.Type() != pcbnew.PCB_VIA_T]
    record(str(home.pro), {"imported": True})
    snapshot(str(home.pro), f"Imported {Path(source.pcb if kind == 'KICAD' else source).name}")
    return {"project": str(home.dir), "from": kind.lower(), "stage": "routed" if tracks else "placed",
            "size_mm": size_mm(shape.BBox() if shape.OutlineCount() else layout.GetBoardEdgesBoundingBox()),
            "layers": layout.GetCopperLayerCount(), "parts": len(layout.GetFootprints()),
            "nets": net_count(layout), "tracks": len(tracks),
            "open_connections": layout.GetConnectivity().GetUnconnectedCount(False),
            "schematic": home.sch.exists(), "differs": differs, "unverified": unverified}


TOOLS = [import_design]
