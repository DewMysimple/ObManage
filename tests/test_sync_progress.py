from dataclasses import replace
from threading import Event, Thread
import time

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from obmanage import engine as mirror
from obmanage.models import EvidenceKind, Progress, SyncCounts, SyncStage
from obmanage.pages.sync_status import ByteRate
from obmanage.scanning.metrics import ScanMetrics
from obmanage.sync_workflow import SyncIntent, run_sync
from obmanage.tasking import FeatureWorker
from test_preview_reliability import endpoints


@pytest.mark.parametrize("mode", ["mirror", "no_video"])
def test_stream_and_operation_counters_match_independent_io_totals(tmp_path, mode):
    engine, request, source, target = endpoints(tmp_path, mode)
    data = b"x" * (9 * 1024**2 + 7)
    (source / "large.bin").write_bytes(data)
    (target / "old.md").write_bytes(b"old")
    events = []
    metrics = ScanMetrics()
    with metrics.activate():
        plan = run_sync(engine, replace(request, deep=True, reuse_attachments=True), Event(), events.append)
    audit = [e for e in events if e.stage == SyncStage.DEEP and e.phase == "hash"]
    assert plan.can_execute and plan.items[0].source_check == EvidenceKind.DEEP
    assert all(e.work_total == len(data) + 3 and e.total_files == 2 for e in audit)
    assert len({e.work_bytes for e in audit if 0 < e.work_bytes < len(data)}) >= 2
    assert events[-1].activity == plan.sync_counts
    assert plan.sync_counts.source_bytes + plan.sync_counts.target_bytes == metrics.counts["hash_bytes"]
    events.clear()
    metrics = ScanMetrics()
    with metrics.activate():
        result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan,
                                          reuse_attachments=True), Event(), events.append)
    assert result.status == "success", result.errors
    assert (target / "large.bin").read_bytes() == data and not (target / "old.md").exists()
    stages = {e.stage for e in events}
    assert {SyncStage.ROOTS, SyncStage.INVENTORY, SyncStage.CONTENT, SyncStage.COPY, SyncStage.VERIFY,
            SyncStage.PUBLISH, SyncStage.BARRIER, SyncStage.DELETE, SyncStage.FINALIZE} <= stages
    assert SyncStage.REFRESH not in stages
    totals = result.sync_counts
    assert events[-1].activity == totals and events[-1].phase == "done"
    assert totals.staged_bytes == totals.readback_bytes == totals.published_bytes == len(data)
    assert totals.source_bytes + totals.target_bytes + totals.readback_bytes == (
        metrics.counts["source_read_bytes"] + metrics.counts["hash_bytes"])
    assert totals.hashes == metrics.counts["hash_files"] + 1
    assert all(e.work_total == len(data) for e in events if e.stage in (SyncStage.COPY, SyncStage.VERIFY))
    engine.content_cache.close()


def test_version_only_preflight_updates_item_and_path(tmp_path, monkeypatch):
    engine, request, source, target = endpoints(tmp_path)
    for i in range(12):
        for root in (source, target):
            (root / f"note{i}.md").write_bytes(b"identical")
    plan = run_sync(engine, request, Event(), None)
    check = mirror._check_file_content
    def slow_metadata(*args, **kwargs):
        time.sleep(0.022)
        return check(*args, **kwargs)
    monkeypatch.setattr(mirror, "_check_file_content", slow_metadata)
    events = []
    result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), events.append)
    hits = [e for e in events if e.stage == SyncStage.CONTENT and e.side == "source" and e.relative_path]
    assert len({e.relative_path for e in hits}) >= 3
    assert hits[-1].completed_files == hits[-1].total_files == 12
    assert hits[-1].last_activity > hits[0].last_activity
    if result.sync_counts.version_hits:
        assert result.sync_counts.version_hits == 24 and result.sync_counts.hashes == 0
    engine.content_cache.close()


def test_cancelled_while_hashing_reports_actual_partial_bytes_and_releases_tracking(tmp_path):
    engine, req, src, dst = endpoints(tmp_path)
    (src / "large.bin").write_bytes(b"x" * 12 * 1024**2)
    stop, events = Event(), []
    def progress(event):
        events.append(event)
        if event.activity.source_bytes:
            stop.set()
    from obmanage.models import SyncCancelled
    with pytest.raises(SyncCancelled):
        run_sync(engine, req, stop, progress)
    assert events[-1].phase == "cancelled"
    assert 0 < events[-1].activity.source_bytes < (src / "large.bin").stat().st_size
    assert events[-1].activity.hashes == 0 and not list(dst.iterdir())
    assert not engine.content_cache._observers
    assert run_sync(engine, req, Event(), None).can_execute
    engine.content_cache.close()


def test_eta_depends_on_recent_bytes_and_resets_for_a_new_scope():
    rate = ByteRate()
    event = Progress("hash", stage=SyncStage.DEEP, work_total=2000, byte_scope="本阶段")
    def sample(second, size):
        return rate.estimate(replace(event, last_activity=second, work_bytes=size))
    assert sample(10, 0) is None and sample(10.5, 100) is None
    assert sample(11, 200) == (200, 9)
    speed, eta = sample(12, 300)
    assert 100 < speed < 200 and 9 < eta < 17
    assert rate.estimate(replace(event, stage=SyncStage.CONTENT, last_activity=13)) is None
    assert rate.estimate(replace(event, work_total=None, last_activity=14)) is None


def test_unchanged_counter_snapshots_preserve_new_paths_and_observe_cross_thread_increments():
    from obmanage.scanning.metrics import ScanMetrics
    from obmanage.sync_progress import SyncActivity

    events = []
    metrics = ScanMetrics()
    metrics.add("source_hash_bytes", 29)
    activity = SyncActivity(events.append, metrics, deep=False)
    for name in ("first", "next"):
        activity.report(Progress("compare", relative_path=name))
    assert events[0].relative_path != events[1].relative_path and events[0].activity is events[1].activity
    reader = Thread(target=lambda: metrics.add("source_hash_bytes", 7))
    reader.start()
    reader.join()
    activity.report(Progress("cancelled"))
    assert events[0].activity.source_bytes == 0 and events[-1].activity.source_bytes == 7


def test_busy_gui_coalesces_to_one_latest_snapshot_including_terminal_state():
    from obmanage.scanning.metrics import ScanMetrics

    app = QApplication.instance() or QApplication([])
    worker = FeatureWorker(lambda *_: None)
    seen = []
    metrics = ScanMetrics(detail_phases=frozenset({"gui_progress"}))
    worker.progress.connect(lambda event: seen.append((event, QThread.currentThread())))
    def produce():
        with metrics.activate():
            for i in range(2500):
                worker._progress(Progress("compare", relative_path=str(i), stage=SyncStage.COMPARE, activity=SyncCounts()))
            worker._progress(Progress("cancelled", stage=SyncStage.FINALIZE, activity=SyncCounts()))
    thread = Thread(target=produce)
    thread.start()
    thread.join()
    assert not seen
    app.processEvents()
    assert len(seen) == 1 and seen[0][0].phase == "cancelled" and seen[0][1] == app.thread()
    result = metrics.report()
    assert result["counts"] == {"gui_offered": 2501, "gui_merged": 2500, "gui_delivered": 1}
    assert result["seconds"]["gui_offer"] >= 0 and result["seconds"]["gui_delivery"] >= 0
    worker.deleteLater()


def test_last_path_in_a_burst_reaches_gui_while_worker_is_blocked():
    app = QApplication.instance() or QApplication([])
    worker = FeatureWorker(lambda *_: None)
    paths = []
    worker.progress.connect(lambda event: paths.append(event.relative_path))
    for name in ("first", "last"):
        worker._progress(Progress("recheck", relative_path=name, stage=SyncStage.CONTENT, activity=SyncCounts()))
    deadline = time.monotonic() + 2
    while paths != ["first", "last"] and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert paths == ["first", "last"]
    worker.deleteLater()


def test_evidence_labels_follow_each_endpoint_and_failed_read(tmp_path, monkeypatch):
    engine, request, src, dst = endpoints(tmp_path)
    for root in (src, dst):
        (root / "note.md").write_bytes(b"equal")
    item = run_sync(engine, request, Event(), None).items[0]
    assert item.source_check == item.target_check == EvidenceKind.MISSING
    warmed = run_sync(engine, request, Event(), None).items[0]
    assert warmed.source_check in (EvidenceKind.VERSION, EvidenceKind.WATCH, EvidenceKind.INVALID)
    (src / "note.md").write_bytes(b"changed")
    changed = run_sync(engine, request, Event(), None).items[0]
    assert changed.action == "update" and changed.source_check == EvidenceKind.CHANGED
    original = mirror.open_reviewed_file
    def deny(path, **kwargs):
        if str(path) == str(src / "note.md"):
            raise PermissionError("denied")
        return original(path, **kwargs)
    monkeypatch.setattr(mirror, "open_reviewed_file", deny)
    events = []
    failed = run_sync(engine, replace(request, deep=True), Event(), events.append)
    assert not failed.can_select_vaults and events[-1].phase == "error"
    assert failed.items[-1].source_check == EvidenceKind.READ_ERROR
    engine.content_cache.close()
