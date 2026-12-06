"""Task-local progress for a mirror. Counters come from the actual I/O and evidence branches."""
from __future__ import annotations

import time
import threading
from contextvars import ContextVar

from .models import Progress, SyncCounts, SyncStage


ACTIVE: ContextVar[SyncActivity | None] = ContextVar("mirror_activity", default=None)
HASH_CHANNEL = ContextVar("mirror_hash_channel", default="target")
_COUNTERS = ("source_hash_bytes", "target_hash_bytes", "source_read_bytes", "stage_write_bytes",
             "staged_hash_bytes", "published_bytes", "stable_hashes", "copy_hashes", "digest_matches",
             "version_hits", "watch_hits", "retained_checks", "ntfs_version_queries")


class SyncActivity:
    """One owning worker publishes events. I/O pool threads contribute only locked counters."""

    def __init__(self, callback, metrics, *, deep):
        self.callback = callback
        self.deep = deep
        self.audit_bytes = 0
        self.audit_files = 0
        self.owner = threading.get_ident()
        self.stage = SyncStage.ROOTS
        self.side = ""
        self.files = self.total = 0
        self.detail = ""
        self.next_update = 0.0
        self.last_key = None
        self.last_activity = 0.0
        self.metrics = metrics
        self.count_revision, self.initial = self.metrics.changed_tally(_COUNTERS, None)
        self.last_counts = SyncCounts()

    def counts(self):
        self.count_revision, c = self.metrics.changed_tally(_COUNTERS, self.count_revision)
        if c is None:
            return self.last_counts
        for key, value in self.initial.items():
            c[key] -= value
        self.last_counts = SyncCounts(c["source_hash_bytes"] + c["source_read_bytes"], c["target_hash_bytes"],
                                      c["stage_write_bytes"], c["staged_hash_bytes"], c["published_bytes"],
                                      c["stable_hashes"] + c["copy_hashes"], c["digest_matches"], c["version_hits"],
                                      c["watch_hits"], c["retained_checks"], c["ntfs_version_queries"])
        return self.last_counts

    def begin(self, stage, side="", detail=""):
        self.stage, self.side, self.detail = stage, side, detail
        self.files = self.total = 0
        self.report(Progress("activity", detail))

    def checkpoint(self, path, completed, total, detail="", evidence=None):
        self.files, self.total = completed, total
        if self.callback is None:
            return
        now = time.monotonic()
        if (total and completed == total) or now >= self.next_update:
            self.next_update = now + 0.08
            self.report(Progress("activity", detail, path, completed_files=completed, total_files=total,
                                 evidence=evidence))

    def report(self, event):
        if self.callback is None:
            return
        stage = event.stage or self.stage
        event.stage = stage
        event.side = event.side or self.side
        event.activity = counts = self.counts()
        if event.phase in ("hash", "recheck"):
            event.work_bytes, event.work_total = event.completed_bytes, event.total_bytes
            event.byte_scope = "本文件"
            event.completed_files, event.total_files = self.files, self.total
        elif event.phase == "compare":
            self.files, self.total = event.completed_files, event.total_files
        if stage == SyncStage.DEEP and self.audit_bytes:
            event.work_bytes = counts.source_bytes + counts.target_bytes
            event.work_total = self.audit_bytes if event.work_bytes <= self.audit_bytes else None
            event.byte_scope = "本阶段"
            event.completed_files, event.total_files = counts.hashes, self.audit_files
        if not event.message:
            event.message = self.detail
        now = time.monotonic()
        key = (stage, event.side, event.relative_path, event.completed_files, event.work_bytes, counts)
        if key != self.last_key:
            self.last_key, self.last_activity = key, now
        event.last_activity = self.last_activity
        self.callback(event)


def begin(stage, side="", detail=""):
    if (active := ACTIVE.get()) is not None:
        active.begin(stage, side, detail)


def checkpoint(path, completed, total, detail="", evidence=None):
    if (active := ACTIVE.get()) is not None:
        active.checkpoint(path, completed, total, detail, evidence)


def section(default):
    """Keep the outer destructive/closing barrier visible during its nested observations."""
    active = ACTIVE.get()
    if active and active.stage in (SyncStage.BARRIER, SyncStage.FINALIZE, SyncStage.REFRESH):
        return active.stage
    return default


def callback():
    active = ACTIVE.get()
    return active.report if active and active.callback and active.owner == threading.get_ident() else None
