import pytest
from test_fab import mm, project  # noqa: F401

from copperio import history


def move(home, ref, x, y):
    board = home.load()
    board.FindFootprintByReference(ref).SetPosition(mm(x, y))
    home.save(board)


def test_undo_redo_and_restore(project):
    path = str(project.dir)
    first = history.snapshot(path, "Placed")
    assert history.snapshot(path, "Nothing changed") == first
    original = project.pcb.read_bytes()
    move(project, "R1", 125, 120)
    (project.dir / "firmware").mkdir()
    (project.dir / "firmware/main.c").write_text("int main;")
    second = history.snapshot(path, "Moved R1")

    found = history.diff_versions(path)
    assert found["placement"]["R1"]["at"] == [[110, 110], [125, 120]] and "D1" not in found["placement"]
    assert found["files"] == ["demo.kicad_pcb", "firmware/main.c"]

    assert history.undo(path) == {"version": first, "undone": "Moved R1"}
    assert project.pcb.read_bytes() == original and not (project.dir / "firmware/main.c").exists()
    assert history.redo(path)["version"] == second
    assert (project.dir / "firmware/main.c").exists()
    with pytest.raises(ValueError):
        history.redo(path)

    assert history.restore_version(path, first)["version"] == 3
    assert project.pcb.read_bytes() == original
    assert history.undo(path)["version"] == second


def test_put_back_one_part_or_net(project):
    path = str(project.dir)
    first = history.snapshot(path, "Routed")
    move(project, "R1", 125, 120)
    move(project, "D1", 130, 105)
    board = project.load()
    for track in list(board.GetTracks()):
        board.Delete(track)
    project.save(board)
    history.restore_version(path, first, ["R1", "LED"])
    found = history.diff_versions(path, first)
    assert list(found["placement"]) == ["D1"]
    assert list(found["routing"]) == ["GND"]


def test_hand_edits_are_never_lost(project):
    path = str(project.dir)
    history.snapshot(path, "Placed")
    move(project, "R1", 125, 120)
    history.undo(path)
    history.redo(path)
    assert project.load().FindFootprintByReference("R1").GetPosition() == mm(125, 120)


def test_old_versions_go_unless_named(project):
    path, note = str(project.dir), project.dir / "note.txt"
    for i in range(35):
        note.write_text(str(i))
        history.snapshot(path, f"Edit {i}")
        if not i:
            history.name_version(path, "first")
    kept = history.versions(path)
    assert len(kept) == 32 and kept[-1]["name"] == "first"
    assert kept[-2]["parent"] == 1
    assert len(list((project.dir / ".copperio/objects").iterdir())) == 33
