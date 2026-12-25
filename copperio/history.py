"""Versions of a project: undo, redo, compare, restore a whole version or one part of it."""
import hashlib
import json
import re
import tempfile
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pcbnew

from .kicad import MM, Project

KEEP = 30
SKIP = re.compile(r"(^|/)(output|\..*|.*-backups|fp-info-cache|~.*\.lck|.*\.kicad_prl)(/|$)")


def project_files(home):
    return sorted(p for p in home.dir.rglob("*")
                  if p.is_file() and not SKIP.search(p.relative_to(home.dir).as_posix()))


class Log:
    def __init__(self, project):
        self.home = Project(project)
        self.store = self.home.dir / ".copperio"
        self.file = self.store / "versions.json"
        self.head, self.versions = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else (0, [])

    def get(self, number):
        found = next((v for v in self.versions if v["version"] == number), None)
        if not found:
            raise ValueError(f"No version {number}; versions lists them")
        return found

    def save(self):
        loose = [v for v in self.versions if not v["name"] and v["version"] != self.head][:-KEEP]
        for old in loose:
            self.versions.remove(old)
            for later in self.versions:
                if later["parent"] == old["version"]:
                    later["parent"] = old["parent"]
        used = {key for v in self.versions for key in v["files"].values()}
        for item in (self.store / "objects").iterdir():
            if item.name not in used:
                item.unlink()
        self.file.write_text(json.dumps([self.head, self.versions], ensure_ascii=False), encoding="utf-8")

    def record(self, label):
        (self.store / "objects").mkdir(parents=True, exist_ok=True)
        files = {}
        for path in project_files(self.home):
            data = path.read_bytes()
            key = hashlib.sha1(data).hexdigest()
            files[path.relative_to(self.home.dir).as_posix()] = key
            if not (self.store / "objects" / key).exists():
                (self.store / "objects" / key).write_bytes(zlib.compress(data))
        if self.head and self.get(self.head)["files"] == files:
            return self.head
        number = max((v["version"] for v in self.versions), default=0) + 1
        self.versions.append({"version": number, "parent": self.head, "label": label, "name": "",
                              "time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": files})
        self.head = number
        self.save()
        return number

    def write(self, number, folder):
        for name, key in self.get(number)["files"].items():
            path = Path(folder) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(zlib.decompress((self.store / "objects" / key).read_bytes()))

    def switch(self, number):
        wanted = self.get(number)["files"]
        for path in project_files(self.home):
            if path.relative_to(self.home.dir).as_posix() not in wanted:
                path.unlink()
        self.write(number, self.home.dir)


def snapshot(project, label):
    """Record the project's files as a version, unless nothing changed. Returns the current version's number."""
    return Log(project).record(label)


def version_of(project, number, folder):
    """Write an earlier version into a folder and return the project's path there."""
    log = Log(project)
    log.write(number, folder)
    return Path(folder) / f"{log.home.name}.kicad_pro"


def versions(project: str, find: str = "") -> list[dict]:
    """Every kept version, newest first, optionally only those whose label or name contains some text."""
    log = Log(project)
    return [{k: v for k, v in version.items() if k != "files"} | {"current": version["version"] == log.head}
            for version in reversed(log.versions) if find.lower() in (version["label"] + version["name"]).lower()]


def name_version(project: str, name: str, version: int = 0) -> dict:
    """Name a version, the current one by default, so it is kept for good. The last 30 unnamed ones are kept."""
    log = Log(project)
    number = version or log.record("Edited by hand")
    log.get(number)["name"] = name
    log.save()
    return {"version": number, "name": name}


def undo(project: str) -> dict:
    """Go back to the version before the current one. Covers the whole project: board, case and firmware."""
    log = Log(project)
    current = log.get(log.record("Edited by hand"))
    if not any(v["version"] == current["parent"] for v in log.versions):
        raise ValueError("Nothing to undo")
    log.head = current["parent"]
    log.switch(log.head)
    log.save()
    return {"version": log.head, "undone": current["label"]}


def redo(project: str) -> dict:
    """Bring back what undo last took away."""
    log = Log(project)
    later = [v for v in log.versions if v["parent"] == log.record("Edited by hand")]
    if not later:
        raise ValueError("Nothing to redo")
    log.head = later[-1]["version"]
    log.switch(log.head)
    log.save()
    return {"version": log.head, "redone": later[-1]["label"]}


def layout(home):
    """What a board holds, by part and by net, in a form that compares."""
    if not home.pcb.exists():
        return {}, {}, {}
    board = home.load()
    parts = {f.GetReference(): {"at": [round(v / MM, 3) for v in f.GetPosition()],
                                "angle": f.GetOrientationDegrees(), "side": board.GetLayerName(f.GetLayer()),
                                "footprint": f.GetFPIDAsString(), "value": f.GetValue()} for f in board.GetFootprints()}
    nets = defaultdict(lambda: {"length_mm": 0, "vias": 0, "copper": set()})
    for track in board.GetTracks():
        net = nets[track.GetNetname()]
        net["copper"].add((track.GetLayer(), track.GetWidth(pcbnew.F_Cu) if track.Type() == pcbnew.PCB_VIA_T else
                           track.GetWidth(), *sorted((tuple(track.GetStart()), tuple(track.GetEnd())))))
        if track.Type() == pcbnew.PCB_VIA_T:
            net["vias"] += 1
        else:
            net["length_mm"] = round(net["length_mm"] + track.GetLength() / MM, 3)
    box = board.GetBoardEdgesBoundingBox()
    whole = {"size_mm": [round(box.GetWidth() / MM, 2), round(box.GetHeight() / MM, 2)],
             "layers": board.GetCopperLayerCount(), "zones": len(board.Zones())}
    return parts, nets, whole


def circuit(home):
    if not home.sch.exists():
        return {}
    return {ref: {"value": p["value"], "footprint": p["footprint"], "dnp": p["dnp"], **p["fields"],
                  **{f"pin {n}": info["net"] for n, info in p["pins"].items()}} for ref, p in home.netlist().items()}


def compare(before, after):
    changed = {}
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old is None or new is None:
            changed[key] = "added" if old is None else "removed"
        elif old != new:
            changed[key] = {k: [old.get(k), new.get(k)] for k in sorted(old.keys() | new.keys())
                            if old.get(k) != new.get(k)}
    return changed


def diff_versions(project: str, before: int = 0, after: int = 0) -> dict:
    """What changed between two versions, as [before, after] by part and by net. Without numbers, compares the version
    before the current one with the project as it is now."""
    log = Log(project)
    after = after or log.record("Edited by hand")
    before = before or log.get(after)["parent"]
    with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
        a, b = (Project(version_of(project, n, f)) for n, f in ((before, old), (after, new)))
        (parts, nets, whole), (parts2, nets2, whole2) = layout(a), layout(b)
        schematic = compare(circuit(a), circuit(b))
    routing = compare(nets, nets2)
    for change in routing.values():
        if isinstance(change, dict) and change.pop("copper", None) and not change:
            change["path"] = "moved"
    files = [log.get(n)["files"] for n in (before, after)]
    found = {"schematic": schematic, "placement": compare(parts, parts2), "routing": routing,
             "board": compare({"board": whole}, {"board": whole2}).get("board", {}),
             "files": sorted(k for k in files[0].keys() | files[1].keys() if files[0].get(k) != files[1].get(k))}
    return {"before": before, "after": after} | {k: v for k, v in found.items() if v}


def put_back(home, old, names):
    """Return parts and nets to how another copy of the project has them."""
    board, source = home.load(), old.load()
    for name in names:
        now, then = board.FindFootprintByReference(name), source.FindFootprintByReference(name)
        net = source.FindNet(name)
        if now or then:
            taken = [now] if now else []
            given = [then] if then else []
        elif net or board.FindNet(name):
            taken = [t for t in board.GetTracks() if t.GetNetname() == name]
            given = [t for t in source.GetTracks() if t.GetNetname() == name]
        else:
            raise ValueError(f"{name} is not a part, net or file in either version")
        for item in taken:
            board.Delete(item)
        for item in given:
            twin = pcbnew.BOARD_ITEM.Duplicate(item)
            for piece in twin.Pads() if then else [twin]:
                if piece.GetNetname():
                    piece.SetNet(board.FindNet(piece.GetNetname()) or new_net(board, piece.GetNetname()))
            board.Add(twin)
    home.save(board)


def new_net(board, name):
    net = pcbnew.NETINFO_ITEM(board, name)
    board.Add(net)
    return net


def restore_version(project: str, version: int, only: list[str] | None = None) -> dict:
    """Bring an earlier version back as a new one, so this can be undone too. only limits it to single changes:
    file or folder names (board.kicad_sch, firmware/), or parts and nets on the board (U1, /SDA)."""
    log = Log(project)
    home, current = log.home, log.record("Edited by hand")
    then, now = log.get(version)["files"], log.get(current)["files"]
    if not only:
        log.switch(version)
    else:
        with tempfile.TemporaryDirectory() as folder:
            old = Project(version_of(project, version, folder))
            names = []
            for name in only:
                files = {f for f in then.keys() | now.keys() if f == name or f.startswith(name.rstrip("/") + "/")}
                for file in files:
                    if file in then:
                        (home.dir / file).parent.mkdir(parents=True, exist_ok=True)
                        (home.dir / file).write_bytes((old.dir / file).read_bytes())
                    else:
                        (home.dir / file).unlink()
                if not files:
                    names.append(name)
            if names:
                put_back(home, old, names)
    what = f" ({', '.join(only)})" if only else ""
    return {"version": snapshot(project, f"Restored version {version}{what}"), "restored": version}


TOOLS = [versions, name_version, diff_versions, restore_version, undo, redo]
