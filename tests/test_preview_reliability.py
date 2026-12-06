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


@pytest.fixture
def tracked_disk(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows file oplocks")
    from obmanage import paths
    original = paths.volume_identity
    disk = tmp_path / "disk"
    def volume(path):
        value = original(path)
        return value.rsplit(":", 1)[0] + ":exfat" if Path(path) == disk else value
    monkeypatch.setattr(paths, "volume_identity", volume)
    hashed = []
    original_hash = mirror._hash_file
    def record(path, *args, **kwargs):
        hashed.append(Path(paths.canonical(path)))
        return original_hash(path, *args, **kwargs)
    monkeypatch.setattr(mirror, "_hash_file", record)
    return disk, hashed


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("reverse", [False, True])
def test_cold_preview_checks_notes_and_resolves_attachment_history_before_writing(
        tmp_path, tracked_disk, mode, reverse):
    disk, hashed = tracked_disk
    first, req, src, dst = endpoints(tmp_path, mode, reverse)
    req = replace(req, reuse_attachments=False)
    data = b"A" * (128 * 1024)
    for root in (src, dst):
        for name in ("note.md", "view.canvas", "settings.json", "large.bin", "short.bin", "movie.mp4"):
            (root / name).write_bytes(data if name != "short.bin" else b"short")
    # Seed only the reverse direction, then discard all live leases, as on desktop restart.
    assert first.analyze(str(dst), str(src), mode=mode).can_execute
    first.content_cache.close()
    (src / "new").write_bytes(b"new")
    (dst / "old").write_bytes(b"obsolete")
    edit_preserving_times(disk / "note.md", b"N" + data[1:])
    engine = mirror.SyncEngine(first.state_dir)
    try:
        hashed.clear()
        plan = run_sync(engine, req, Event(), None)
        expected = {"large.bin", "movie.mp4"} if mode == "mirror" else {"large.bin"}
        assert {row.relative_path for row in plan.items if row.action == "verify"} == expected
        assert not any(disk / name in hashed for name in expected)
        assert {disk / name for name in ("note.md", "view.canvas", "settings.json", "short.bin")} <= set(hashed)
        assert plan.counts["update"] == plan.counts["delete"] == plan.counts["add"] == 1
        weak = "source" if reverse else "target"
        assert all(name not in plan.context[weak + "_proofs"] for name in expected)
        assert "正文待复核" in plan.analysis_summary
        hashed.clear()
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None,
                          confirm=lambda _: pytest.fail("second confirmation"))
        assert result.status == "success" and result.deleted_files == 1, result.errors
        assert all(hashed.count(disk / name) == 1 for name in expected)
        assert result.remaining_plan.counts["verify"] == 0 and not result.remaining_plan.has_changes
        assert (src / "note.md").read_bytes() == (dst / "note.md").read_bytes()
        assert result.skipped_files == plan.counts["skip"] + len(expected)
        hashed.clear()
        warm = run_sync(engine, req, Event(), None)
        assert warm.can_execute and not warm.has_changes and not warm.counts["verify"]
        assert not any(disk / name in hashed for name in expected)
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("actual_writes", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_unobserved_attachment_never_authorizes_skipping_hidden_edits(tmp_path, tracked_disk,
                                                                     actual_writes, changed):
    disk, hashed = tracked_disk
    first, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=False)
    data = b"A" * 131072
    for root in (src, dst):
        (root / "attachment").write_bytes(data)
    assert run_sync(first, req, Event(), None).counts["skip"] == 1
    first.content_cache.close()
    if actual_writes:
        (src / "new").write_bytes(b"new")
        (dst / "extra").write_bytes(b"keep")
    if changed:
        edit_preserving_times(disk / "attachment", data[:70000] + b"B" + data[70001:])
    engine = mirror.SyncEngine(first.state_dir)
    try:
        hashed.clear()
        quick = run_sync(engine, req, Event(), None)
        assert quick.can_execute and quick.counts["verify"] == 1 and quick.counts["skip"] == 0
        assert quick.has_changes == actual_writes and disk / "attachment" not in hashed
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=quick), Event(), None)
        if changed:
            assert result.preflight_failed and result.status == "failed" and result.copied_files == result.deleted_files == 0
            assert result.remaining_plan.counts["update"] == 1 and not result.remaining_plan.counts["verify"]
            assert (dst / "extra").exists() == actual_writes and not (dst / "new").exists()
            assert (disk / "attachment").read_bytes()[70000] == ord("B")
            assert run_sync(engine, req, Event(), None).counts["update"] == 1
        elif actual_writes:
            assert result.status == "success" and result.skipped_files == 1
        else:
            assert result.counts["skip"] == 1 and not result.counts["verify"] and engine.prepared(result)
        assert disk / "attachment" in hashed
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("direct", [False, True])
def test_daily_sync_after_exit_copies_notes_without_reading_unchanged_assets(
        tmp_path, tracked_disk, mode, reverse, direct):
    disk, hashed = tracked_disk
    first, req, src, dst = endpoints(tmp_path, mode, reverse)
    req = replace(req, reuse_attachments=True)
    for root in (src, dst):
        (root / "asset.bin").write_bytes(b"A" * 131072)
        (root / "clip.mp4").write_bytes(b"V" * 131072)
        (root / "edit.md").write_bytes(b"before")
    assert first.analyze(str(dst), str(src), mode=mode).can_execute
    first.content_cache.close()
    (src / "edit.md").write_bytes(b"after")
    (src / "new.md").write_bytes(b"new")
    (dst / "obsolete.md").write_bytes(b"old")
    retained = {"asset.bin"} if mode == "no_video" else {"asset.bin", "clip.mp4"}
    again = mirror.SyncEngine(first.state_dir)
    try:
        hashed.clear()
        plan = None if direct else run_sync(again, req, Event(), None)
        approvals = []
        def approve(review):
            approvals.append(review.counts["baseline"])
            return True
        result = run_sync(again, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan),
                          Event(), None, confirm=approve)
        assert approvals == ([len(retained)] if direct else [])
        assert result.status == "success" and (result.copied_files, result.deleted_files) == (2, 1), result.errors
        assert result.baseline_files == len(retained) and result.skipped_files == 0
        assert {i.relative_path for i in result.remaining_plan.items if i.action == "baseline"} == retained
        assert result.remaining_plan.counts["skip"] == 2 and not result.remaining_plan.has_changes
        assert not any(p.name in retained for p in hashed)
        assert dst / "obsolete.md" in hashed and (dst / "edit.md").read_bytes() == b"after"
        assert (dst / "new.md").read_bytes() == b"new"
        assert not (dst / "obsolete.md").exists()
        assert (disk / "asset.bin").read_bytes() == b"A" * 131072
    finally:
        again.content_cache.close()


@pytest.mark.parametrize("change", ["asset_after_preview", "note_while_closed", "guard_denied", "device_removal"])
def test_daily_preflight_detects_changes_before_writing(tmp_path, tracked_disk, monkeypatch, change):
    disk, _ = tracked_disk
    first, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    monkeypatch.setattr(mirror, "_HISTORY_READ_FILES", 0)
    for root in (src, dst):
        for name in ("note.md", "asset.bin"):
            (root / name).write_bytes(b"same")
    assert run_sync(first, req, Event(), None).can_execute
    first.content_cache.close()
    (src / "new").write_bytes(b"new")
    (dst / "old").write_bytes(b"keep")
    changed = "note.md" if change == "note_while_closed" else "asset.bin"
    if change in ("note_while_closed", "guard_denied"):
        edit_preserving_times(disk / changed, b"edit")
    if change == "guard_denied":
        watch = mirror.FileContentLeases.watch_files
        def without_guard(observer, root, names, *, metadata_guard=False):
            if not metadata_guard:
                watch(observer, root, names)
        monkeypatch.setattr(mirror.FileContentLeases, "watch_files", without_guard)
    engine = mirror.SyncEngine(first.state_dir)
    try:
        plan = run_sync(engine, req, Event(), None)
        assert plan.counts["baseline"] == int(change != "guard_denied")
        assert plan.counts["verify"] >= 1
        if change == "device_removal":
            plan.context["content_observers"]["target"].cache.disable()
        if change in ("asset_after_preview", "device_removal"):
            edit_preserving_times(disk / changed, b"edit")
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        assert result.status == "failed" and result.preflight_failed and result.copied_files == result.deleted_files == 0
        assert (dst / "old").exists() and not (dst / "new").exists()
        assert (disk / changed).read_bytes() == b"edit"
        assert (changed, "update") in {(i.relative_path, i.action) for i in result.remaining_plan.items}
    finally:
        engine.content_cache.close()


def test_daily_noop_leaves_offline_attachment_unverified_until_full_check(tmp_path, tracked_disk):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    data = b"A" * 131072
    try:
        for root in (src, dst):
            (root / "asset").write_bytes(data)
        baseline = run_sync(engine, req, Event(), None)
        engine.content_cache.close()
        edit_preserving_times(disk / "asset", data[:-1] + b"B")
        hashed.clear()
        direct = run_sync(engine, replace(req, intent=SyncIntent.MANUAL), Event(), None,
                          confirm=lambda _: pytest.fail("no writes to confirm"))
        assert direct.counts["baseline"] == 1 and not direct.counts["skip"]
        assert "asset" not in direct.context["target_proofs"] and disk / "asset" not in hashed
        observed = direct.context["content_observers"]["target"]
        assert observed.evidence("asset", snapshot(disk / "asset")) is None
        store = BaselineStore(engine.state_dir)
        try:
            assert store.records(baseline.pair_id)["asset"][2] == hashlib.sha256(data).hexdigest()
        finally:
            store.close()
        realtime = engine.analyze(str(src), str(dst), for_review=True, collect_agreement=True,
                                  allow_history=True, reuse_attachments=True)
        assert realtime.counts["update"] == 1 and not realtime.context["agreement"].digests
        hashed.clear()
        checked = run_sync(engine, replace(req, deep=True), Event(), None)
        assert checked.counts["update"] == 1 and not checked.counts["baseline"]
        assert all(root / "asset" in hashed for root in (src, dst))
        assert run_sync(engine, req, Event(), None).counts["update"] == 1
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_retained_attachment_changed_during_copy_stops_remaining_deletion(tmp_path, tracked_disk, reverse):
    disk, _ = tracked_disk
    engine, req, src, dst = endpoints(tmp_path, reverse=reverse)
    req = replace(req, reuse_attachments=True)
    data = b"A" * 131072
    try:
        for root in (src, dst):
            (root / "asset").write_bytes(data)
            (root / "quiet").write_bytes(data)
        assert run_sync(engine, req, Event(), None).counts["skip"] == 2
        engine.content_cache.close()
        (src / "new").write_bytes(b"new")
        (dst / "old").write_bytes(b"keep")
        plan = run_sync(engine, req, Event(), None)
        assert plan.counts["baseline"] == 2
        def during_copy(event):
            if event.phase == "copied":
                edit_preserving_times(disk / "asset", data[:-1] + b"B")
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), during_copy)
        assert result.status == "failed" and result.copied_files == 1 and not result.deleted_files
        assert (dst / "old").read_bytes() == b"keep" and result.remaining_plan.counts["update"] == 1
    finally:
        engine.content_cache.close()


def test_partial_daily_sync_keeps_baseline_during_whole_tree_display_refresh(tmp_path, tracked_disk):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    data = b"A" * 131072
    try:
        for root in (src, dst):
            for group in ("one", "two"):
                (root / group / ".obsidian").mkdir(parents=True)
                (root / group / "asset").write_bytes(data)
        assert run_sync(engine, req, Event(), None).counts["skip"] == 2
        engine.content_cache.close()
        for group in ("one", "two"):
            (src / group / "new.md").write_bytes(b"new")
        plan = run_sync(engine, req, Event(), None)
        hashed.clear()
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan,
                                         selected_vaults=frozenset({"one"})), Event(), None)
        assert result.status == "success" and result.copied_files == result.baseline_files == 1
        assert result.remaining_plan.counts["baseline"] == 2 and result.remaining_plan.counts["add"] == 1
        assert (disk / "one/new.md").exists() and not (disk / "two/new.md").exists()
        assert not any(path.name == "asset" for path in hashed)
    finally:
        engine.content_cache.close()


def test_deep_and_background_analysis_require_bytes_after_restart(tmp_path, tracked_disk):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "attachment").write_bytes(b"A" * 131072)
    try:
        assert run_sync(engine, req, Event(), None).can_execute
        for options in (dict(deep=True, for_review=True), dict(for_execution=True),
                        dict(for_review=True, collect_agreement=True), {}):
            engine.content_cache.close()
            hashed.clear()
            plan = engine.analyze(str(src), str(dst), allow_history=True, **options)
            assert plan.can_execute and plan.counts["skip"] == 1 and not plan.counts["verify"]
            assert disk / "attachment" in hashed
            if options.get("deep"):
                assert src / "attachment" in hashed
    finally:
        engine.content_cache.close()


def test_cold_read_budget_advances_and_always_checks_changed_paths(tmp_path, tracked_disk, monkeypatch):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    monkeypatch.setattr(mirror, "_HISTORY_READ_FILES", 2)
    monkeypatch.setattr(mirror, "_HISTORY_READ_BYTES", 8)
    for root in (src, dst):
        for i in range(7):
            (root / f"{i}.md").write_bytes(b"same")
    try:
        assert run_sync(engine, req, Event(), None).counts["skip"] == 7
        engine.content_cache.close()
        (disk / "6.md").write_bytes(b"changed")
        (disk / "extra").write_bytes(b"extra")
        hashed.clear()
        first = run_sync(engine, req, Event(), None)
        verified = {p for p in hashed if p.parent == disk}
        assert first.counts["verify"] == 4 and first.counts["skip"] == 2
        assert first.counts["update"] == first.counts["delete"] == 1
        assert len(verified) == 4 and {disk / "6.md", disk / "extra"} <= verified
        hashed.clear()
        second = run_sync(engine, req, Event(), None)
        assert second.counts["verify"] == 2 and second.counts["skip"] == 4
        newly_read = {p for p in hashed if p.parent == disk}
        assert len(newly_read) == 2 and verified.isdisjoint(newly_read)
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("open_writer", [False, True])
def test_ntfs_metadata_hint_cannot_certify_bytes(tmp_path, tracked_disk, monkeypatch, open_writer):
    disk, _ = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    data = b"A" * 131072
    for root in (src, dst):
        (root / "asset").write_bytes(data)
    try:
        old = run_sync(engine, req, Event(), None)
        old_version = old.context["source_proofs"]["asset"].version
        engine.content_cache.close()
        (dst / "extra").write_bytes(b"keep")
        if open_writer:
            # A metadata query may see a writer's previous version before close.
            monkeypatch.setattr(mirror, "preview_version_hint", lambda *args: old_version)
            with (src / "asset").open("r+b", buffering=0) as stream:
                quick = run_sync(engine, req, Event(), None)
                assert quick.counts["baseline"] == 1 and "asset" not in quick.context["source_proofs"]
                stream.write(b"B")
                result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=quick), Event(), None)
                assert result.preflight_failed and not result.deleted_files
                assert (disk / "extra").read_bytes() == b"keep"
        else:
            edit_preserving_times(src / "asset", data[:70000] + b"B" + data[70001:])
            quick = run_sync(engine, req, Event(), None)
            assert quick.counts["update"] == 1 and not quick.counts["verify"]
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("cancelled", [False, True])
def test_history_preflight_reads_each_large_file_once_and_stops_before_delete(
        tmp_path, tracked_disk, monkeypatch, cancelled):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=False)
    for i in range(68):
        for root in (src, dst):
            (root / f"{i}.bin").write_bytes(b"A" * 65536)
    try:
        run_sync(engine, req, Event(), None)
        engine.content_cache.close()
        (dst / "extra").write_bytes(b"keep")
        plan = run_sync(engine, req, Event(), None)
        assert plan.can_execute and plan.counts["verify"] == 68
        hashed.clear()
        stop = Event()
        original = mirror._hash_file
        def read(path, *args, **kwargs):
            digest = original(path, *args, **kwargs)
            if cancelled and Path(path).suffix == ".bin":
                stop.set()
            return digest
        monkeypatch.setattr(mirror, "_hash_file", read)
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), stop, None)
        assert result.status == ("cancelled" if cancelled else "success"), result.errors
        assert (disk / "extra").exists() == cancelled
        if not cancelled:
            assert sorted(p.name for p in hashed if p.parent == disk and p.suffix == ".bin") == sorted(
                f"{i}.bin" for i in range(68))
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_scoped_history_never_reads_or_updates_unselected_vault(tmp_path, tracked_disk, reverse):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path, reverse=reverse)
    req = replace(req, reuse_attachments=False)
    data = b"A" * 131072
    for root in (src, dst):
        for name in ("one", "two"):
            (root / name / ".obsidian").mkdir(parents=True)
            (root / name / "file.bin").write_bytes(data)
    try:
        run_sync(engine, req, Event(), None)
        engine.content_cache.close()
        edit_preserving_times(disk / "two/file.bin", data[:-1] + b"B")
        (src / "one/new.md").write_bytes(b"new")
        plan = run_sync(engine, req, Event(), None)
        assert plan.counts["verify"] == 2
        hashed.clear()
        # A partial execution may run a separate whole-tree read-only refresh
        # afterwards. Keep preflight evidence separate from that display refresh.
        observed_at_write = []
        def progress(event):
            if event.phase == "copied":
                observed_at_write.extend(hashed)
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan,
                                         selected_vaults=frozenset({"one"})), Event(), progress)
        assert result.status == "success" and result.skipped_files == 1, result.errors
        assert disk / "one/file.bin" in observed_at_write and disk / "two/file.bin" not in observed_at_write
        assert (disk / "two/file.bin").read_bytes()[-1:] == b"B"
        assert result.remaining_plan.counts["update"] == 1 and not result.remaining_plan.counts["verify"]
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
@pytest.mark.parametrize("reverse", [False, True])
def test_continuous_disk_observation_serves_preview_sync_and_next_preview(tmp_path, tracked_disk, mode, reverse):
    disk, hashed = tracked_disk
    engine, request, src, dst = endpoints(tmp_path, mode, reverse)
    for root in (src, dst):
        (root / "stable").write_bytes(b"unchanged")
        (root / "video.mp4").write_bytes(b"video")
    (src / "add").write_bytes(b"new")
    (dst / "extra").write_bytes(b"remove")
    try:
        plan = run_sync(engine, request, Event(), None)
        assert plan.can_execute and disk / "stable" in hashed
        hashed.clear()
        result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        assert result.status == "success" and result.copied_files == result.deleted_files == 1, result.errors
        assert all(p.name not in ("stable", "video.mp4") for p in hashed)
        assert dst / "extra" in hashed  # Fresh bytes at the destructive operation.
        assert (dst / "add").read_bytes() == b"new" and not (dst / "extra").exists()
        hashed.clear()
        after = run_sync(engine, replace(request, source=str(dst), target=str(src)), Event(), None)
        assert after.can_execute and not after.has_changes and not hashed
        deep = run_sync(engine, replace(request, deep=True), Event(), None)
        assert deep.can_execute
        assert {p.name for p in hashed if p.parent == disk} == (
            {"stable", "add", "video.mp4"} if mode == "mirror" else {"stable", "add"})
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
def test_realtime_reuses_page_reads_and_confirms_its_own_plan(tmp_path, tracked_disk, mode):
    from obmanage.realtime import enable_realtime

    disk, hashed = tracked_disk
    engine, request, src, dst = endpoints(tmp_path, mode)
    for root in (src, dst):
        (root / "stable.md").write_bytes(b"same")
    (src / "new.md").write_bytes(b"new")
    try:
        preview = run_sync(engine, request, Event(), None)
        assert engine.prepared(preview) and disk / "stable.md" in hashed
        hashed.clear()
        confirmed = []
        def approve(plan):
            assert plan is not preview and not engine.prepared(plan)
            confirmed.append(plan.counts["add"])
            return True

        token = enable_realtime(engine.state_dir, str(src), str(dst), mode, Event(), None, approve,
                                content_cache=engine.content_cache)
        assert token and confirmed == [1] and (dst / "new.md").read_bytes() == b"new"
        assert disk / "stable.md" not in hashed and engine.prepared(preview)
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("change", ["write", "replace", "move_parent", "mapped_write"])
def test_one_external_edit_invalidates_only_its_file_or_moved_subtree(tmp_path, tracked_disk, change):
    import mmap
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "folder").mkdir()
        (root / "folder" / "edit").write_bytes(b"good")
        (root / "quiet").write_bytes(b"same")
    try:
        plan = run_sync(engine, req, Event(), None)
        assert plan.can_execute
        p = disk / "folder" / "edit"
        if change == "move_parent":
            p.parent.rename(disk / "renamed")
            p.parent.mkdir()
            p.write_bytes(b"edit")
        elif change == "replace":
            temp = disk / "replacement"
            temp.write_bytes(b"edit")
            os.replace(temp, p)
        elif change == "mapped_write":
            before = p.stat()
            with p.open("r+b") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_WRITE) as mapping:
                mapping[:] = b"edit"
            os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))
        else:
            edit_preserving_times(p, b"edit")
        hashed.clear()
        again = run_sync(engine, req, Event(), None)
        assert again.can_execute and again.counts["update"] == 1, again.errors
        assert p in hashed and disk / "quiet" not in hashed
        assert again.context["target_proofs"][os.path.normcase("folder/edit")].digest == hashlib.sha256(b"edit").hexdigest()
    finally:
        engine.content_cache.close()


def test_eject_releases_leases_and_stale_plan_rereads_bytes(tmp_path, tracked_disk):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "keep").write_bytes(b"same")
    (dst / "old").write_bytes(b"stay")
    try:
        plan = run_sync(engine, req, Event(), None)
        observer = plan.context["content_observers"]["target"]
        assert observer.intact("keep") and observer.removal is not None
        observer.removal.callback(None, None, 2, None, 0)
        assert observer.cache.disabled and not observer.intact("keep")
        edit_preserving_times(disk / "keep", b"edit")
        hashed.clear()
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        assert result.status == "failed" and result.preflight_failed
        assert disk / "keep" in hashed and (disk / "old").read_bytes() == b"stay"
        assert result.remaining_plan.counts["update"] == 1
    finally:
        engine.content_cache.close()


def test_handle_budget_protects_largest_files_and_rechecks_others(tmp_path, tracked_disk, monkeypatch):
    import obmanage.source_recheck as tracking
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    monkeypatch.setattr(tracking, "_HANDLE_LIMIT", 1)
    for root in (src, dst):
        (root / "a").write_bytes(b"x")
        (root / "z").write_bytes(b"large" * 1024)
    try:
        assert run_sync(engine, req, Event(), None).can_execute
        hashed.clear()
        second = run_sync(engine, req, Event(), None)
        assert second.counts["skip"] == 2 and hashed == [disk / "a"]
        engine.content_cache.close()
        hashed.clear()
        third = run_sync(engine, req, Event(), None)
        assert third.counts["skip"] == 2 and set(hashed) == {disk / "a", disk / "z"}
    finally:
        engine.content_cache.close()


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


def test_large_tree_reuses_ntfs_versions_and_resamples_only_edited_files(tmp_path, tracked_disk, monkeypatch):
    disk, hashed = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    for i in range(1024):
        for root in (src, dst):
            (root / f"{i:04}.md").write_bytes(b"same")
    try:
        assert run_sync(engine, req, Event(), None).counts["skip"] == 1024
        versions = []
        original = mirror.file_version
        def record(path, state, volume):
            if volume.lower().endswith(":ntfs"):
                versions.append(Path(path).name)
            return original(path, state, volume)
        monkeypatch.setattr(mirror, "file_version", record)
        hashed.clear()
        warm = run_sync(engine, req, Event(), None)
        assert warm.counts["skip"] == 1024 and not versions and not hashed
        edit_preserving_times(src / "0010.md", b"edit")
        edit_preserving_times(disk / "0020.md", b"edit")
        changed = run_sync(engine, req, Event(), None)
        assert changed.counts["update"] == 2
        assert set(versions) == {"0010.md"}
        assert set(hashed) == {src / "0010.md", disk / "0020.md"}
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=changed), Event(), None)
        assert result.status == "success" and result.copied_files == 2
        assert (dst / "0010.md").read_bytes() == b"edit" and (dst / "0020.md").read_bytes() == b"same"
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("cancel_read", [False, True])
def test_parallel_preview_reopens_broken_grant_and_joins_workers(tmp_path, tracked_disk, monkeypatch, cancel_read):
    import threading
    from obmanage.models import SyncCancelled
    disk, _ = tracked_disk
    engine, req, src, dst = endpoints(tmp_path, "no_video")
    for root in (src, dst):
        for i in range(80):
            (root / f"{i:02}.md").write_bytes(b"same")
        (root / "ignored.mp4").write_bytes(b"video")
    original = mirror._hash_file
    stop = Event()
    changed = False
    def change(path, *args, **kwargs):
        nonlocal changed
        assert Path(path).suffix != ".mp4"
        value = original(path, *args, **kwargs)
        if Path(path) == disk / "01.md" and not changed:
            assert threading.current_thread().name.startswith("obmanage-preview-read")
            changed = True
            if cancel_read:
                stop.set()
            else:
                edit_preserving_times(disk / "01.md", b"edit")
        return value
    monkeypatch.setattr(mirror, "_hash_file", change)
    try:
        if cancel_read:
            with pytest.raises(SyncCancelled):
                run_sync(engine, req, stop, None)
        else:
            plan = run_sync(engine, replace(req, deep=True), stop, None)
            assert plan.can_execute and plan.counts["update"] == 1 and plan.counts["skip"] == 79, plan.errors
        assert changed
        assert not any(t.name.startswith("obmanage-preview-read") for t in threading.enumerate())
        assert (src / "01.md").read_bytes() == b"same"
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("suffix", ["md", "bin"])
@pytest.mark.parametrize("change", ["same_size", "replace", "rename_back"])
def test_changed_nonoperation_file_invalidates_outstanding_destructive_plan(tmp_path, tracked_disk, suffix, change):
    disk, _ = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    name = "untouched." + suffix
    original = b"A" * 131072
    for root in (src, dst):
        (root / name).write_bytes(original)
    try:
        assert run_sync(engine, req, Event(), None).can_execute
        engine.content_cache.close()
        (src / "add.md").write_bytes(b"new")
        (dst / "delete.md").write_bytes(b"keep")
        plan = run_sync(engine, req, Event(), None)
        row = next(i for i in plan.items if i.relative_path == name)
        assert row.action == ("baseline" if suffix == "bin" else "skip")
        path = disk / name
        before = path.stat()
        changed = b"B" + original[1:]
        if change == "replace":
            swapped = disk / "replacement"
            swapped.write_bytes(changed)
            os.replace(swapped, path)
        elif change == "rename_back":
            moved = path.rename(disk / "moved")
            moved.write_bytes(changed)
            moved.rename(path)
        else:
            path.write_bytes(changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        assert result.status == "failed" and result.preflight_failed
        assert (dst / "delete.md").read_bytes() == b"keep" and not (dst / "add.md").exists()
        assert path.read_bytes() == changed
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("future", ["update", "delete"])
def test_offline_retained_asset_requires_new_bytes_for_future_destruction(tmp_path, tracked_disk, future):
    disk, reads = tracked_disk
    engine, req, src, dst = endpoints(tmp_path)
    req = replace(req, reuse_attachments=True)
    original = b"A" * 131072
    for root in (src, dst):
        (root / "asset.bin").write_bytes(original)
        (root / "keep.md").write_bytes(b"keep")
    try:
        assert run_sync(engine, req, Event(), None).can_execute
        engine.content_cache.close()

        asset = disk / "asset.bin"
        edit_preserving_times(asset, b"B" + original[1:])
        no_change = run_sync(engine, req, Event(), None)
        row = next(i for i in no_change.items if i.relative_path == "asset.bin")
        assert row.action == "baseline" and row.target_check == "retained_attachment"
        assert "asset.bin" not in no_change.context["target_proofs"]
        if future == "update":
            (src / "asset.bin").write_bytes(b"source replacement")
        else:
            (src / "asset.bin").unlink()
        reads.clear()
        plan = run_sync(engine, req, Event(), None)
        assert next(i.action for i in plan.items if i.relative_path == "asset.bin") == future
        assert asset in reads
        edit_preserving_times(asset, b"C" + original[1:])
        stopped = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        assert stopped.status == "failed" and not (stopped.copied_files or stopped.deleted_files)
        assert asset.read_bytes() == b"C" + original[1:]
    finally:
        engine.content_cache.close()

@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("interruption", ["none", "new_generation", "unreadable_journal", "replaced_grant"])
def test_cold_strict_version_is_bound_to_the_original_live_grant(
        tmp_path, monkeypatch, tracked_disk, reverse, interruption):
    from obmanage import content_evidence
    from obmanage.models import EvidenceKind

    _, reads = tracked_disk
    engine, req, src, dst = endpoints(tmp_path, reverse=reverse)
    req = replace(req, reuse_attachments=True)
    monkeypatch.setattr(mirror, "_HISTORY_READ_FILES", 0)
    name = "reviewed.bin"
    strong = dst if reverse else src
    side = "target" if reverse else "source"
    for root in (src, dst):
        (root / name).write_bytes(b"same")
        # Trigger the real NTFS session policy with just one history candidate.
        for i in range(1023):
            (root / str(i)).mkdir()
    try:
        assert run_sync(engine, req, Event(), None).counts["skip"] == 1
        engine.content_cache.close()
        (src / "new.md").write_bytes(b"new")
        (dst / "extra.md").write_bytes(b"keep")
        version = mirror.file_version
        observations = []
        def inspect(path, state, volume):
            value = version(path, state, volume)
            if Path(path) == strong / name:
                observations.append(value)
                if interruption == "replaced_grant" and len(observations) == 1:
                    obs = next(o for key, o in engine.content_cache._observers.items() if key[0] == str(strong))
                    old = obs.leases[name]
                    obs.release_file(name)
                    edit_preserving_times(strong / name, b"edit")
                    assert obs.watch_file(name, path) is not old
            return value
        monkeypatch.setattr(mirror, "file_version", inspect)
        plan = run_sync(engine, req, Event(), None)
        assert plan.can_execute and len(observations) == 1 and observations[0]
        row = next(item for item in plan.items if item.relative_path == name)
        proof = plan.context[side + "_proofs"].get(name)
        if interruption == "replaced_grant":
            assert proof is None and getattr(row, side + "_check") == EvidenceKind.HINT
        else:
            assert proof.version == observations[0] and getattr(row, side + "_check") == EvidenceKind.VERSION
        if interruption in ("new_generation", "unreadable_journal"):
            generation = content_evidence.journal_generation(str(strong))
            monkeypatch.setattr(content_evidence, "_journal_id", lambda _: (
                generation + 1 if interruption == "new_generation" else None))
        reads.clear()
        result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
        if interruption == "replaced_grant":
            assert result.preflight_failed and not result.copied_files and not result.deleted_files
            assert (strong / name).read_bytes() == b"edit" and (dst / "extra.md").exists()
            assert not (dst / "new.md").exists()
        else:
            assert result.status == "success", result.errors
            if interruption == "none":
                assert len(observations) == 1 and strong / name not in reads
            else:
                assert strong / name in reads
                obs = plan.context["content_observers"][side]
                current = obs.evidence(name, snapshot(strong / name))
                assert current is None or current.version != observations[0]
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("change", ["before_open", "at_open", "after_read", "none"])
def test_prefetch_keeps_the_leaf_handle_and_end_checks(tmp_path, monkeypatch, change):
    from obmanage import reading
    path = tmp_path / "note.md"
    path.write_bytes(b"old")
    state = snapshot(path)
    observations = {"scope": 0, "end": 0}
    def observed(label):
        def record(leaf):
            value = snapshot(leaf)
            if os.path.normcase(str(leaf)) == os.path.normcase(str(path)):
                observations[label] += 1
            return value
        return record
    monkeypatch.setattr(reading, "snapshot", observed("scope"))
    monkeypatch.setattr(mirror, "snapshot", observed("end"))
    def modify():
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"new")
        os.replace(replacement, path)
    if change == "before_open":
        modify()
    elif change == "at_open":
        original = mirror.open_reviewed_file
        def replace_before_handle(*args, **kwargs):
            modify()
            return original(*args, **kwargs)
        monkeypatch.setattr(mirror, "open_reviewed_file", replace_before_handle)
    elif change == "after_read":
        original = mirror._require_state
        def replace_after_close(*args, **kwargs):
            modify()
            return original(*args, **kwargs)
        monkeypatch.setattr(mirror, "_require_state", replace_after_close)
    def read():
        return mirror._hash_file(str(path), state, Event(), None, path.name, read_scope=reading.ReadScope(str(tmp_path)))
    if change == "none":
        assert read() == hashlib.sha256(b"old").hexdigest()
        assert observations == {"scope": 1, "end": 1}
    else:
        with pytest.raises(mirror.FileChanged):
            read()
        assert path.read_bytes() == b"new"
