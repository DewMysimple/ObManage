"""File effects of a frozen vault selection, including shared directory structure."""
import os
import zipfile
from dataclasses import replace
from threading import Event

import pytest

from obmanage.engine import SyncEngine
from obmanage.management.archive import ArchiveEngine
from obmanage.models import SyncCancelled, SyncError
from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync
from obmanage.vault_scope import VaultLayout, VaultScope, path_key
from test_incremental import tree, vault


def test_vaults_use_live_markers_and_the_closest_relative_path():
    marker_names = ["Home", "Home/section/Twin", "Other/Twin", "Home/.trash/retired", "Home/.obsidian/mock"]
    layout = VaultLayout.from_entries([(n + "/.obsidian", {"kind": "dir"}) for n in marker_names]
                                      + [("Plain/.obsidian", {"kind": "file"})])
    assert set(layout.roots) == set(marker_names[:3])
    assert layout.owner("loose.md") == ""
    for name in marker_names[:3]:
        assert layout.owner(name + "/a/note.md") == path_key(name)
    assert layout.owner("Home/.trash/retired/file") == path_key("Home")
    assert VaultLayout.from_entries([(".obsidian", {"kind": "dir"})]).label("", "C:/Notes") == "Notes"


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("direct", [False, True])
def test_chosen_vault_copies_updates_and_deletes_without_touching_omitted(tmp_path, direct, mode):
    src, dst = tmp_path / "src", tmp_path / "dst"
    wanted = "section/Twin"
    vault(src, wanted, {"add.md": b"yes", "edit.md": b"new data", "clip.mp4": b"new video"})
    vault(dst, wanted, {"edit.md": b"old", "del.md": b"old", "clip.mp4": b"old video"})
    for name in ("other/Twin", wanted + "/nested"):
        vault(src, name, {"add.md": b"source", "edit.md": b"new"})
        vault(dst, name, {"del.md": b"keep", "edit.md": b"keep"})
    (dst / "root.md").write_bytes(b"untouched")
    before = {name: tree(dst / name) for name in ("other/Twin", wanted + "/nested")}
    source_before = tree(src)
    engine = SyncEngine(tmp_path / "state")
    request = SyncRequest(str(src), str(dst), "本机", "移动硬盘", mode, SyncIntent.MANUAL)
    chosen = frozenset({path_key(wanted)})
    if direct:
        result = run_sync(engine, request, Event(), None, confirm=lambda plan: chosen)
    else:
        plan = run_sync(engine, replace(request, intent=SyncIntent.PREVIEW), Event(), None)
        result = run_sync(engine, replace(request, reviewed_plan=plan, selected_vaults=chosen), Event(), None,
                          confirm=lambda _: pytest.fail("repeated confirmation"))
    assert result.status == "success", result.errors
    assert not (dst / wanted / "del.md").exists()
    assert (dst / wanted / "edit.md").read_bytes() == b"new data"
    assert (dst / wanted / "add.md").read_bytes() == b"yes"
    assert (dst / wanted / "clip.mp4").read_bytes() == (b"new video" if mode == "mirror" else b"old video")
    assert tree(src) == source_before
    assert all(tree(dst / name) == contents for name, contents in before.items())
    assert (dst / "root.md").read_bytes() == b"untouched"


def test_parent_creation_and_empty_target_confirmation_are_scoped(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    vault(src, "parent", {"private": b"parent"})
    vault(src, "parent/folder/child", {"note": b"child"})
    vault(dst, "old", {"note": b"old"})
    engine = SyncEngine(tmp_path / "state")
    req = SyncRequest(str(src), str(dst), "", "", "mirror", SyncIntent.PREVIEW)
    plan = run_sync(engine, req, Event(), None)
    assert engine.execute(engine.select_vaults(plan, frozenset({"parent/folder/child"}))).status == "success"
    assert tree(dst / "parent/folder/child") == tree(src / "parent/folder/child")
    assert not (dst / "parent/.obsidian").exists() and not (dst / "parent/private").exists()
    plan = run_sync(engine, req, Event(), None)
    req = replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan, selected_vaults=frozenset({"old"}))
    prompts = []
    with pytest.raises(SyncCancelled):
        run_sync(engine, req, Event(), None, confirm=lambda p: prompts.append(p) or False)
    assert len(prompts) == 1 and prompts[0].source_empty
    assert (dst / "old/note").read_bytes() == b"old"
    plan = engine.analyze(str(src), str(dst))
    for invalid in (frozenset(), frozenset({"unknown"})):
        with pytest.raises(SyncError):
            engine.select_vaults(plan, invalid)


@pytest.mark.skipif(os.name != "nt", reason="Windows case-only directory rename")
def test_deselected_nested_vault_prevents_ancestor_case_rename(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    vault(src, "Parent", {"A.md": b"new"})
    vault(dst, "PARENT", {"a.md": b"old bytes"})
    vault(dst, "PARENT/keep", {"old": b"left alone"})
    engine = SyncEngine(tmp_path / "state")
    plan = engine.select_vaults(engine.analyze(str(src), str(dst)), frozenset({"parent"}))
    result = engine.execute(plan)
    assert result.status == "success", result.errors
    assert [p.name for p in dst.iterdir()] == ["PARENT"]
    assert (dst / "PARENT/A.md").read_bytes() == b"new"
    assert (dst / "PARENT/keep/old").read_bytes() == b"left alone"


def test_archive_subset_includes_empty_dirs_and_only_required_ancestors(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    vault(src, "Parent", {"outside.md": b"not chosen"})
    child = vault(src, "Parent/layer/Child", {"note.md": b"chosen", "clip.mp4": b"video"})
    (child / "empty").mkdir()
    out.mkdir()
    engine = ArchiveEngine(tmp_path / "state")
    plan = engine.analyze(str(src), str(out), exclude_videos=True)
    selected = frozenset({path_key("Parent/layer/Child")})
    result = engine.execute(plan, selected_vaults=selected)
    with zipfile.ZipFile(result.output) as archive:
        assert set(archive.namelist()) == {"Parent/", "Parent/layer/", "Parent/layer/Child/",
            "Parent/layer/Child/.obsidian/", "Parent/layer/Child/empty/", "Parent/layer/Child/note.md"}
        assert archive.read("Parent/layer/Child/note.md") == b"chosen"


def test_scoped_conflict_can_be_omitted_but_later_changes_still_stop_writes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    vault(src, "work", {"note": b"add"})
    vault(dst, "work", {})
    vault(src, "other", {"shape": b"file"})
    vault(dst, "other", {})
    (dst / "other/shape").mkdir()
    req = SyncRequest(str(src), str(dst), "", "", "mirror", SyncIntent.MANUAL)
    engine = SyncEngine(tmp_path / "state")
    def select(plan):
        assert not plan.can_execute and plan.can_select_vaults
        return frozenset({"work"})
    assert run_sync(engine, req, Event(), None, confirm=select).status == "success"
    assert (dst / "other/shape").is_dir()
    (src / "work/note").write_bytes(b"update")
    plan = run_sync(engine, replace(req, intent=SyncIntent.PREVIEW), Event(), None)
    (dst / "work/unexpected").write_bytes(b"keep")
    result = run_sync(engine, replace(req, reviewed_plan=plan, selected_vaults=frozenset({"work"})), Event(), None)
    assert result.preflight_failed and (dst / "work/note").read_bytes() == b"add"


def test_partial_schedule_keeps_unchecked_subtrees_even_after_marker_changes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    for root in (src, dst):
        vault(root, "parent", {"note.md": b"same"})
        vault(root, "parent/child", {"protected": b"original"})
    engine = SyncEngine(tmp_path / "state")
    seen = engine.analyze(str(src), str(dst))
    binding = VaultScope.from_record(VaultScope(seen.vaults, frozenset({"parent"})).record())
    for root in (src, dst):
        (root / "parent/child/.obsidian").rmdir()
    (src / "parent/child/protected").unlink()
    vault(src, "parent/new-vault", {"future": b"new"})
    (src / "parent/note.md").write_bytes(b"selected")
    req = SyncRequest(str(src), str(dst), "", "", "mirror", SyncIntent.SCHEDULED, scheduled_scope=binding)
    assert run_sync(engine, req, Event(), None).status == "success"
    assert (dst / "parent/child/protected").read_bytes() == b"original"
    assert (dst / "parent/note.md").read_bytes() == b"selected"
    assert not (dst / "parent/new-vault").exists()
