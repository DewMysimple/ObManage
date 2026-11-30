"""Exercise content-preserving timestamps through the desktop mirror/backup workflow."""
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

import obmanage.engine as mirror
from obmanage.paths import snapshot
from obmanage.store import BaselineStore
from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync


def endpoints(tmp_path, mode="mirror", reverse=False):
    local, disk = tmp_path / "local", tmp_path / "disk"
    local.mkdir()
    disk.mkdir()
    src, dst = (disk, local) if reverse else (local, disk)
    engine = mirror.SyncEngine(tmp_path / "state")
    request = SyncRequest(str(src), str(dst), "来源", "目标", mode, SyncIntent.PREVIEW)
    return engine, request, src, dst


def edit_preserving_times(path, data):
    before = snapshot(path)
    times = path.stat()
    assert len(data) == times.st_size
    path.write_bytes(data)
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    if os.name == "nt":
        assert snapshot(path) == before


def test_new_target_created_at_publication_survives_reviewed_add(tmp_path, monkeypatch):
    engine, request, src, dst = endpoints(tmp_path)
    (src / "note").write_bytes(b"source")
    (dst / "old").write_bytes(b"keep")
    plan = run_sync(engine, request, Event(), None)
    publish = mirror._publish_new_file
    def concurrent_create(staged, path):
        Path(path).write_bytes(b"independent")
        publish(staged, path)
    monkeypatch.setattr(mirror, "_publish_new_file", concurrent_create)
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
    assert result.status == "failed" and result.copied_files == result.deleted_files == 0
    assert (dst / "note").read_bytes() == b"independent" and (dst / "old").exists()
    assert result.remaining_plan.counts["update"] == result.remaining_plan.counts["delete"] == 1


@pytest.mark.skipif(os.name != "nt", reason="windowed Windows preview")
def test_windowed_preview_returns_utf8_json_to_redirected_output(tmp_path):
    _, _, src, dst = endpoints(tmp_path)
    (dst / "目标.md").write_bytes(b"keep")
    script = "import sys; sys.stdout=sys.stderr=None; from obmanage.app import main; sys.exit(main())"
    run = subprocess.run([sys.executable, "-c", script, "--preview", "--deep", "--source", str(src),
                          "--target", str(dst), "--state-dir", str(tmp_path / "state")],
                         capture_output=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    plan = json.loads(run.stdout[run.stdout.index("{\n"):])
    assert plan["changes"][0]["relative_path"] == "目标.md" and plan["counts"]["delete"] == 1
    assert (dst / "目标.md").read_bytes() == b"keep"


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("change_source", [False, True])
@pytest.mark.parametrize("weak_disk", [False, True])
def test_quick_preview_detects_preserved_time_and_converges(tmp_path, monkeypatch, mode, reverse,
                                                           change_source, weak_disk):
    engine, request, src, dst = endpoints(tmp_path, mode, reverse)
    if weak_disk:
        version = mirror.file_version
        monkeypatch.setattr(mirror, "file_version", lambda path, state, volume:
                            None if Path(path).is_relative_to(tmp_path / "disk") else version(path, state, volume))
    for root in (src, dst):
        (root / "note.bin").write_bytes(b"0123456789")
    # Warm the reverse direction, then change only interior bytes in place.
    assert engine.analyze(str(dst), str(src), mode=mode).counts["skip"] == 1
    edit_preserving_times((src if change_source else dst) / "note.bin", b"012XX56789")
    for _ in range(2):
        plan = run_sync(engine, request, Event(), None)
        assert plan.can_execute and plan.counts["update"] == 1
    source_bytes = (src / "note.bin").read_bytes()
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
    assert result.status == "success" and result.copied_files == 1
    assert (dst / "note.bin").read_bytes() == (src / "note.bin").read_bytes() == source_bytes
    assert not result.remaining_plan.has_changes and not engine.prepared(result.remaining_plan)
    assert run_sync(engine, replace(request, deep=True), Event(), None).counts["skip"] == 1


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize(("side", "name"), [
    ("source", "add.bin"), ("source", "update.bin"), ("target", "update.bin"),
    ("target", "extra.bin"), ("target", "equal.bin"), ("source", "equal.bin"),
])
def test_review_cannot_overwrite_or_delete_after_hidden_edit(tmp_path, mode, deep, side, name):
    engine, request, src, dst = endpoints(tmp_path, mode)
    for item in ("add.bin", "update.bin", "equal.bin"):
        (src / item).write_bytes(b"src1")
    for item in ("extra.bin", "update.bin", "equal.bin"):
        (dst / item).write_bytes(b"src1" if item == "equal.bin" else b"dst2")
    plan = run_sync(engine, replace(request, deep=deep), Event(), None)
    path = (src if side == "source" else dst) / name
    edit_preserving_times(path, b"edit")
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
    assert result.status == "failed" and result.preflight_failed, result.errors
    assert result.copied_files == result.deleted_files == 0
    assert path.read_bytes() == b"edit" and (dst / "extra.bin").is_file()
    assert not (dst / "add.bin").exists() and result.remaining_plan.can_execute
    assert not engine.prepared(result.remaining_plan)


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
def test_deep_reads_singletons_size_mismatches_and_never_executes(tmp_path, monkeypatch, mode):
    engine, request, src, dst = endpoints(tmp_path, mode)
    files = {src / "add": b"new", dst / "only": b"keep", src / "diff": b"new version",
             dst / "diff": b"x", src / "same": b"abc", dst / "same": b"abc", dst / "video.mp4": b"movie"}
    for path, content in files.items():
        path.write_bytes(content)
    engine.analyze(str(src), str(dst), mode=mode)
    seen = set()
    original = mirror._hash_file

    def observe(path, *args, **kwargs):
        seen.add(Path(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(mirror, "_hash_file", observe)
    monkeypatch.setattr(engine, "execute", lambda *a, **kw: pytest.fail("read-only verification wrote files"))
    plan = run_sync(engine, replace(request, deep=True), Event(), None,
                    confirm=lambda _: pytest.fail("read-only verification requested a write"))
    assert plan.can_execute and seen == {p for p in files if mode == "mirror" or p.suffix != ".mp4"}
    assert {p: p.read_bytes() for root in (src, dst) for p in root.iterdir()} == files


def test_legacy_equivalence_record_cannot_hide_wrong_bytes(tmp_path):
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note").write_bytes(b"good")
    first = run_sync(engine, request, Event(), None)
    edit_preserving_times(dst / "note", b"evil")
    store = BaselineStore(engine.state_dir)
    try:
        store.save(first.pair_id, "note", snapshot(src / "note"), snapshot(dst / "note"),
                   hashlib.sha256(b"good").hexdigest())
    finally:
        store.close()
    assert run_sync(engine, request, Event(), None).counts["update"] == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows case-only rename")
def test_edit_after_rename_digest_cannot_be_cached_as_equal(tmp_path, monkeypatch):
    engine, request, src, dst = endpoints(tmp_path)
    (src / "NOTE").write_bytes(b"note")
    (dst / "note").write_bytes(b"note")
    (dst / "old").write_bytes(b"keep")
    plan = run_sync(engine, request, Event(), None)
    assert plan.counts["rename"] == 1
    checked = mirror._check_file_content
    changed = False
    def change_after_read(plan, side, name, state, cancel, **options):
        nonlocal changed
        checked(plan, side, name, state, cancel, **options)
        if side == "target" and name == "NOTE" and options.get("force") and not changed:
            changed = True
            edit_preserving_times(dst / "NOTE", b"edit")
    monkeypatch.setattr(mirror, "_check_file_content", change_after_read)
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
    assert changed and result.status == "failed" and (dst / "old").exists()
    assert result.remaining_plan.counts["update"] == 1 and (dst / "NOTE").read_bytes() == b"edit"


def test_source_reappearance_during_last_delete_hash_preserves_both_files(tmp_path, monkeypatch):
    engine, request, src, dst = endpoints(tmp_path)
    (src / "copy").write_bytes(b"new")
    (dst / "old").write_bytes(b"keep")
    plan = run_sync(engine, request, Event(), None)
    original = mirror._check_file_content

    def reappear(plan, side, name, state, cancel, **kwargs):
        original(plan, side, name, state, cancel, **kwargs)
        if side == "target" and name == "old" and kwargs.get("force"):
            (src / "old").write_bytes(b"returned")

    monkeypatch.setattr(mirror, "_check_file_content", reappear)
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
    assert result.status == "failed" and result.copied_files == 1 and result.deleted_files == 0
    assert (src / "old").read_bytes() == b"returned" and (dst / "old").read_bytes() == b"keep"
    assert [(i.action, i.relative_path) for i in result.remaining_plan.items if i.action != "skip"] == [
        ("update", "old")]


@pytest.mark.skipif(os.name != "nt", reason="Windows writer sharing and read-cache oplocks")
@pytest.mark.parametrize("edit_skipped", [False, True])
def test_exfat_target_reuses_only_continuously_protected_bytes(tmp_path, monkeypatch, edit_skipped):
    from obmanage.scanning.metrics import ScanMetrics
    from obmanage.source_recheck import FileContentLeases

    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "keep").write_bytes(b"same")
    (src / "add").write_bytes(b"new")
    (dst / "old").write_bytes(b"old")
    version = mirror.file_version
    monkeypatch.setattr(mirror, "file_version", lambda path, state, volume:
                        None if Path(path).is_relative_to(dst) else version(path, state, volume))
    plan = run_sync(engine, request, Event(), None)
    enable = FileContentLeases.for_target
    monkeypatch.setattr(FileContentLeases, "for_target", staticmethod(lambda plan: enable(
        replace(plan, context={**plan.context, "target_volume": r"\\?\Volume{fixture}\:0:exfat"}))))
    metrics = ScanMetrics(detail_phases=frozenset(("barrier_target",)))
    def edit(event):
        if edit_skipped and event.phase == "copied":
            edit_preserving_times(dst / "keep", b"edit")

    with metrics.activate():
        result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), edit)
    assert result.status == ("failed" if edit_skipped else "success"), result.errors
    assert (dst / "old").exists() == edit_skipped
    assert (dst / "keep").read_bytes() == (b"edit" if edit_skipped else b"same")
    if not edit_skipped:
        # The newly published file and the scheduled deletion have no skip lease.
        assert metrics.report()["scopes"]["barrier_target"]["hash_files"] == 2


@pytest.mark.skipif(os.name != "nt", reason="Windows defers timestamps while a writer is open")
def test_open_ordinary_writer_cannot_authorize_skipping_or_deletion(tmp_path):
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note").write_bytes(b"same")
    (dst / "old").write_bytes(b"keep")
    warm = run_sync(engine, request, Event(), None)
    with (src / "note").open("r+b", buffering=0) as writer:
        writer.write(b"edit")
        result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=warm), Event(), None)
        assert result.status == "failed" and result.preflight_failed and (dst / "old").exists()
        assert not run_sync(engine, replace(request, deep=True), Event(), None).can_execute
    assert run_sync(engine, request, Event(), None).counts["update"] == 1


@pytest.mark.skipif(os.name != "nt", reason="NTFS journal generations are Windows-specific")
@pytest.mark.parametrize("generation", [2, None])
def test_changed_or_unavailable_journal_retires_cached_equality(tmp_path, monkeypatch, generation):
    from obmanage import content_evidence
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note").write_bytes(b"same")
    monkeypatch.setattr(content_evidence, "_journal_id", lambda handle: 1)
    warm = run_sync(engine, request, Event(), None)
    assert warm.context["source_proofs"]["note"].version is not None
    monkeypatch.setattr(content_evidence, "_journal_id", lambda handle: generation)
    reads = []
    original = mirror._hash_file
    def counted(path, *args, **kwargs):
        reads.append(Path(path))
        return original(path, *args, **kwargs)
    monkeypatch.setattr(mirror, "_hash_file", counted)
    again = run_sync(engine, request, Event(), None)
    assert again.counts["skip"] == 1 and set(reads) == {src / "note", dst / "note"}


@pytest.mark.parametrize("leased", [False, True])
def test_deep_closing_inventory_detects_hidden_edit_after_file_was_hashed(tmp_path, monkeypatch, leased):
    from obmanage import paths
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note").write_bytes(b"same")
    volume = paths.volume_identity
    def weak_target(path):
        original = volume(path)
        if Path(path) == dst:
            return original.rsplit(":", 1)[0] + (":exfat" if leased else ":unknown-test-volume")
        return original
    monkeypatch.setattr(paths, "volume_identity", weak_target)
    if not leased:
        monkeypatch.setattr(mirror.FileContentLeases, "for_volume", lambda *a: None)
    def edit(event):
        if event.phase == "compare" and event.relative_path == "note":
            edit_preserving_times(dst / "note", b"edit")
    plan = run_sync(engine, replace(request, deep=True), Event(), edit)
    assert not plan.can_execute and not engine.prepared(plan)
    assert (dst / "note").read_bytes() == b"edit"
    assert run_sync(engine, request, Event(), None).counts["update"] == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS change journal")
def test_ntfs_journal_detects_even_a_restored_native_change_time(tmp_path):
    import ctypes
    import msvcrt
    from ctypes import wintypes as w
    from obmanage.content_evidence import _FileBasicInfo
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note").write_bytes(b"same")
    original = run_sync(engine, request, Event(), None)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get, put = kernel.GetFileInformationByHandleEx, kernel.SetFileInformationByHandle
    for api in (get, put):
        api.argtypes = w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD
        api.restype = w.BOOL
    path = dst / "note"
    with path.open("rb") as f:
        before = _FileBasicInfo()
        assert get(msvcrt.get_osfhandle(f.fileno()), 0, ctypes.byref(before), ctypes.sizeof(before))
    path.write_bytes(b"edit")
    with path.open("r+b") as f:
        assert put(msvcrt.get_osfhandle(f.fileno()), 0, ctypes.byref(before), ctypes.sizeof(before))
    with path.open("rb") as f:
        after = _FileBasicInfo()
        assert get(msvcrt.get_osfhandle(f.fileno()), 0, ctypes.byref(after), ctypes.sizeof(after))
    assert (after.changed, after.written) == (before.changed, before.written)
    assert snapshot(path) == original.context["target_entries"]["note"]
    assert run_sync(engine, request, Event(), None).counts["update"] == 1
