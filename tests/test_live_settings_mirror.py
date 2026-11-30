"""Exercise the desktop mirror/backup workflow with an independent Obsidian-like writer."""
import os
from dataclasses import replace
from threading import Event

import pytest

import obmanage.engine as module
from obmanage.engine import SyncEngine
from obmanage.store import BaselineStore
from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync
from test_engine import put


VAULT = "Group/Vault"
CONFIG = VAULT + "/.obsidian/"
WORKSPACE = CONFIG + "workspace.json"
SETTINGS = [CONFIG + p for p in ("app.json", "appearance.json", "community-plugins.json",
            "core-plugins.json", "plugins/one/data.json", "plugins/two/data.json",
            "plugins/three/data.json", "workspace.json")]


def touch(path):
    state = path.stat()
    os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns + 5_000_000_000))


def request(source, target, mode="mirror"):
    return SyncRequest(str(source), str(target), "来源", "目标", mode, SyncIntent.MANUAL)


def preview(engine, req, *, deep=False):
    plan = run_sync(engine, replace(req, intent=SyncIntent.PREVIEW, deep=deep), Event(), None)
    assert plan.can_execute, plan.errors
    return plan


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("direct", [False, True])
def test_nine_snapshot_changes_in_open_vault_need_no_new_review(tmp_path, mode, reverse, direct, monkeypatch):
    local, portable = tmp_path / "computer", tmp_path / "portable"
    src, dst = (portable, local) if reverse else (local, portable)
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst, mode)
    for root in (src, dst):
        for name in SETTINGS:
            put(root, name, b"stable")
    put(src, SETTINGS[0], b"source config")   # Unequal sizes in the original plan.
    put(dst, SETTINGS[1], b"before")          # Equal sizes, unequal content.
    put(src, "note.md", b"new")
    put(dst, "old.md", b"old")
    put(dst, "clip.mp4", b"video")
    preview(engine, req)  # Warm both equality and inequality paths.
    def save_and_confirm(plan):
        touch(local / VAULT)
        for name in SETTINGS:
            touch(local / name)
        reads.clear()
        return True
    reads = []
    original = module._hash_file
    def read(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(module, "_hash_file", read)
    if direct:
        result = run_sync(engine, req, Event(), None, confirm=save_and_confirm)
    else:
        plan = preview(engine, req, deep=reverse)
        save_and_confirm(plan)
        result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None,
                          confirm=lambda _: pytest.fail("the reviewed plan should run directly"))
    assert result.status == "success", result.errors
    assert set(str(local / n) for n in SETTINGS) <= set(reads)
    assert result.copied_files == 3 and not result.pending_settings
    assert (dst / "note.md").read_bytes() == b"new" and not (dst / "old.md").exists()
    assert (dst / "clip.mp4").exists() == (mode == "no_video")
    assert all((dst / n).read_bytes() == (src / n).read_bytes() for n in SETTINGS)


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("when", ["preflight", "stage", "before_delete", "after_delete"])
def test_real_live_setting_edit_is_retained_and_remaining_work_is_reported(tmp_path, side, when):
    src, dst = tmp_path / "source", tmp_path / "target"
    root = src if side == "source" else dst
    put(src, WORKSPACE, b"source")
    put(dst, WORKSPACE, b"target")
    put(src, "note.md", b"new")
    put(dst, "old.md", b"old")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    changed = False
    def edit():
        nonlocal changed
        (root / WORKSPACE).write_bytes(b"edited")  # Same size, genuine change.
        touch(root / WORKSPACE)
        changed = True
    if when == "preflight":
        edit()
    def progress(e):
        if changed:
            return
        if ((when == "stage" and e.phase == "copy" and e.relative_path == WORKSPACE)
                or (when == "before_delete" and e.phase == "copied" and e.relative_path == WORKSPACE)
                or (when == "after_delete" and e.phase == "delete")):
            edit()
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), progress)
    assert changed and result.status == "pending", result.errors
    assert result.pending_settings == [WORKSPACE] and not result.errors
    assert result.pending_deletions == int(when != "after_delete")
    assert result.deleted_files == int(when == "after_delete")
    assert (dst / "old.md").exists() == bool(result.pending_deletions)
    assert (root / WORKSPACE).read_bytes() == b"edited" and (dst / "note.md").read_bytes() == b"new"
    store = BaselineStore(engine.state_dir)
    try:
        for pair in (plan.pair_id, plan.context["reverse_pair_id"]):
            assert WORKSPACE not in store.records(pair)
        assert not store.temps(plan.pair_id)
    finally:
        store.close()
    assert not list(dst.rglob(".obmanage-*.tmp"))
    # A fresh review after the save applies the stable configuration and remaining deletions.
    next_plan = preview(engine, req)
    assert run_sync(engine, replace(req, reviewed_plan=next_plan), Event(), None).status == "success"
    assert (dst / WORKSPACE).read_bytes() == (src / WORKSPACE).read_bytes()
    assert not (dst / "old.md").exists()


def test_unselected_open_vault_cannot_hold_deletion_in_selected_vault(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "target"
    for root in (src, dst):
        put(root, WORKSPACE, b"old")
        put(root, "Work/.obsidian/app.json", b"same")
    put(src, "Work/new.md", b"copy")
    put(dst, "Work/old.md", b"delete")
    req = request(src, dst)
    engine = SyncEngine(tmp_path / "state")
    plan = preview(engine, req)
    put(dst, WORKSPACE, b"saved while open")
    touch(dst / VAULT)
    chosen = frozenset({plan.vaults.owner("Work/new.md")})
    result = run_sync(engine, replace(req, reviewed_plan=plan, selected_vaults=chosen), Event(), None)
    assert result.status == "success" and result.deleted_files == 1
    assert (dst / WORKSPACE).read_bytes() == b"saved while open"


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("stage", ["copy", "copied", "delete"])
def test_touch_during_copy_or_either_barrier_uses_the_current_content_proof(tmp_path, side, stage):
    src, dst = tmp_path / "source", tmp_path / "target"
    root = src if side == "source" else dst
    put(src, WORKSPACE, b"release")
    put(dst, WORKSPACE, b"older")
    put(dst, "old.md", b"old")
    req = request(src, dst)
    engine = SyncEngine(tmp_path / "state")
    plan = preview(engine, req)
    touches = []
    def save(e):
        if not touches and e.phase == stage:
            touches.append(e.relative_path)
            touch(root / WORKSPACE)
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), save)
    assert touches and result.status == "success", result.errors
    assert result.copied_files == result.deleted_files == 1 and not result.pending_settings
    assert (dst / WORKSPACE).read_bytes() == b"release"


@pytest.mark.parametrize("change", ["note", "unknown_json", "script", "directory_replaced", "rename", "new_file"])
def test_structural_and_other_changes_still_stop_before_any_write(tmp_path, change):
    src, dst = tmp_path / "source", tmp_path / "target"
    names = {"note": "user.md", "unknown_json": CONFIG + "custom.json",
             "script": CONFIG + "plugins/one/main.js"}
    for root in (src, dst):
        for name in (WORKSPACE, *names.values()):
            put(root, name, b"same")
    put(src, "new.md", b"new")
    put(dst, "old.md", b"old")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    if change in names:
        touch(dst / names[change])
    elif change == "directory_replaced":
        (dst / CONFIG).rename(tmp_path / "old-config")
        for name in (WORKSPACE, names["unknown_json"], names["script"]):
            put(dst, name, b"same")
    elif change == "new_file":
        put(dst, CONFIG + "late.json", b"new")
    else:
        (dst / WORKSPACE).rename(dst / CONFIG / "moved.json")
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == "failed" and result.preflight_failed
    assert not (dst / "new.md").exists() and (dst / "old.md").exists()


@pytest.mark.parametrize("side", ["source", "target"])
def test_atomic_config_save_retains_the_new_object_even_if_bytes_match_review(tmp_path, side):
    src, dst = tmp_path / "source", tmp_path / "target"
    put(src, WORKSPACE, b"source")
    put(dst, WORKSPACE, b"target")
    put(src, "new.md", b"new")
    put(dst, "old.md", b"old")
    root = src if side == "source" else dst
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    incoming = put(root, "editor-save", (root / WORKSPACE).read_bytes())
    os.replace(incoming, root / WORKSPACE)
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == "pending" and result.pending_settings == [WORKSPACE]
    assert result.pending_deletions == 1 and (dst / WORKSPACE).read_bytes() == b"target"
    assert (dst / "new.md").is_file() and (dst / "old.md").is_file()


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("real_change", [False, True])
def test_setting_only_on_one_side_binds_reviewed_add_or_delete(tmp_path, side, real_change):
    src, dst = tmp_path / "source", tmp_path / "target"
    for root in (src, dst):
        (root / CONFIG).mkdir(parents=True)
    root = src if side == "source" else dst
    path = put(root, WORKSPACE, b"before")
    put(src, "note.md", b"stable")
    put(dst, "old.md", b"old")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    if real_change:
        path.write_bytes(b"edited")
    touch(path)
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == ("pending" if real_change else "success"), result.errors
    assert (dst / "note.md").read_bytes() == b"stable"
    assert (dst / "old.md").exists() == real_change
    assert (dst / WORKSPACE).exists() == ((side == "source") != real_change)


@pytest.mark.parametrize("filename", ["workspace.json", "workspace-mobile.json", "workspaces.json"])
def test_reviewed_noop_with_changed_config_does_not_report_equality(tmp_path, filename):
    src, dst = tmp_path / "source", tmp_path / "target"
    name = CONFIG + filename
    for root in (src, dst):
        put(root, name, b"same")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    put(dst, name, b"edit")
    touch(dst / name)
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == "pending" and result.pending_settings == [name]
    assert result.skipped_files == 0 and (dst / name).read_bytes() == b"edit"


def test_repeated_saves_during_preview_appear_as_pending_and_do_not_block_notes(tmp_path, monkeypatch):
    src, dst = tmp_path / "source", tmp_path / "target"
    for root in (src, dst):
        put(root, WORKSPACE, b"same")
    put(src, "new.md", b"add")
    put(dst, "old.md", b"hold")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    original = module._hash_file
    attempts = []
    def save_during_read(path, state, *args, **kwargs):
        if path == str(src / WORKSPACE):
            touch(src / WORKSPACE)
            attempts.append(path)
        return original(path, state, *args, **kwargs)
    monkeypatch.setattr(module, "_hash_file", save_during_read)
    plan = preview(engine, req, deep=True)
    assert len(attempts) == 2 and plan.counts["defer"] == 1
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == "pending" and result.pending_settings == [WORKSPACE]
    assert (dst / "new.md").exists() and (dst / "old.md").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing modes")
def test_windows_open_target_handle_stays_open_while_other_changes_sync(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "target"
    put(src, WORKSPACE, b"source settings")
    path = put(dst, WORKSPACE, b"live")
    put(src, "note.md", b"new")
    put(dst, "old.md", b"hold")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    with path.open("rb") as reader:  # Windows CRT shares reads/writes but denies delete/replace.
        result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
        assert result.status == "pending" and result.pending_settings == [WORKSPACE], result.errors
        assert reader.read() == b"live" and path.read_bytes() == b"live"
        assert (dst / "note.md").read_bytes() == b"new" and (dst / "old.md").exists()
        assert not list(dst.rglob(".obmanage-*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing modes")
def test_real_exclusive_read_lock_during_deep_preview_is_isolated(tmp_path):
    import ctypes
    from ctypes import wintypes as w

    src, dst = tmp_path / "source", tmp_path / "target"
    for root in (src, dst):
        put(root, WORKSPACE, b"same")
    put(dst, "old.md", b"hold")
    put(src, "note.md", b"other work")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    handle = kernel.CreateFileW(str(dst / WORKSPACE), 0x80000000, 0, None, 3, 0x00200000, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        plan = preview(engine, req, deep=True)
        assert plan.pending_settings == [WORKSPACE]
        result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
        assert result.pending_settings == [WORKSPACE] and result.pending_deletions == 1
        assert (dst / "note.md").read_bytes() == b"other work" and (dst / "old.md").exists()
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows metadata and error codes")
@pytest.mark.parametrize("change", ["hidden_bytes", "access_denied"])
def test_config_write_rechecks_target_bytes_and_distinguishes_real_access_errors(tmp_path, monkeypatch, change):
    src, dst = tmp_path / "source", tmp_path / "target"
    put(src, WORKSPACE, b"source")
    path = put(dst, WORKSPACE, b"target")
    put(dst, "old.md", b"keep")
    engine = SyncEngine(tmp_path / "state")
    req = request(src, dst)
    plan = preview(engine, req)
    if change == "hidden_bytes":
        state = path.stat()
        path.write_bytes(b"edited")
        os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns))
    else:
        def denied(source, destination):
            raise OSError(13, "simulated access denial", source, 5, destination)
        monkeypatch.setattr(os, "replace", denied)
    result = run_sync(engine, replace(req, reviewed_plan=plan), Event(), None)
    assert result.status == ("pending" if change == "hidden_bytes" else "failed"), result.errors
    assert result.pending_settings == ([WORKSPACE] if change == "hidden_bytes" else [])
    assert path.read_bytes() == (b"edited" if change == "hidden_bytes" else b"target")
    assert (dst / "old.md").exists() and not list(dst.rglob(".obmanage-*.tmp"))
