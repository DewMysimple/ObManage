"""Isolated child for interruption tests. All hooks wrap real engine commit points."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from obmanage import engine as mirror
from obmanage.paths import canonical
from obmanage.store import BaselineStore
from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync


def simulate(root, point, behavior, mode, portable=None, source=None):
    src = Path(source) if source is not None else root / "source"
    state = root / "state"
    dst = Path(portable) if portable is not None else root / "target"
    if (root / ".interruption-fixture").read_bytes() != b"ObManage QA" or src.resolve() != src or dst.resolve() != dst:
        raise ValueError("Expected a disposable test fixture")
    engine = mirror.SyncEngine(state)
    labels = ("移动盘", "本机") if source is not None and src != root / "source" else ("本机", "移动盘")
    request = SyncRequest(str(src), str(dst), *labels, mode, SyncIntent.PREVIEW, reuse_attachments=True)
    reached = False
    def hit(name):
        nonlocal reached
        if name == point and not reached:
            reached = True
            if behavior == "kill":
                print("CHECKPOINT", name, os.getpid(), flush=True)
                sys.stdin.buffer.read(1)
                raise RuntimeError("The parent must terminate this child")
            print("CHECKPOINT", name, flush=True)
            if behavior == "physical":
                input("在专用测试盘执行物理断开，确认 Windows 已移除设备后按回车继续。")
                return
            raise OSError("Injected device I/O interruption")

    try:
        if behavior == "inspect":
            with closing(sqlite3.connect((state / "baselines.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                report = dict(integrity=db.execute("PRAGMA integrity_check").fetchone()[0],
                              owned=db.execute("SELECT COUNT(*) FROM owned_temps").fetchone()[0],
                              committed=[v for v, in db.execute("SELECT digest FROM baselines WHERE relative_path='copy.md'")])
            plan = run_sync(engine, request, Event(), None)
            report.update(items={i.relative_path: i.action for i in plan.items}, errors=plan.errors)
            print(json.dumps(report))
            return
        plan = run_sync(engine, request, Event(), None)
        assert plan.can_execute and plan.counts["update"] == 1 and plan.counts["delete"] == 2
        with ExitStack() as hooks:
            def wrap(owner, attr, callback):
                original = getattr(owner, attr)
                def wrapped(*args, **kwargs):
                    return callback(original, *args, **kwargs)
                hooks.enter_context(patch.object(owner, attr, wrapped))

            def before(name):
                def call(original, *args, **kwargs):
                    hit(name)
                    return original(*args, **kwargs)
                return call

            wrap(mirror.tempfile, "mkstemp", before("before_stage"))
            wrap(BaselineStore, "register_temp", before("before_registration"))

            class InterruptedStream:
                def __init__(self, stream):
                    self.stream = stream

                def readinto(self, buffer):
                    size = self.stream.readinto(buffer)
                    hit("source_read")
                    return size

                def write(self, block):
                    size = self.stream.write(block)
                    if point == "stage_write":
                        self.stream.flush()
                    hit("stage_write")
                    return size

            def copying(original, source, destination, *args, **kwargs):
                hit("before_source_read")
                return original(InterruptedStream(source), InterruptedStream(destination), *args, **kwargs)
            wrap(mirror, "copy_stream_and_hash", copying)
            def hash_stage(original, path, *args, **kwargs):
                is_stage = Path(path).name.startswith(".obmanage-")
                if is_stage:
                    hit("before_readback")
                result = original(path, *args, **kwargs)
                if is_stage:
                    hit("after_readback")
                return result
            wrap(mirror, "_hash_file", hash_stage)
            # Windows open_reviewed_file wraps a numeric fd. Use the active hash path.
            if point == "stage_readback":
                def read_stage(original, path, *args, **kwargs):
                    if Path(path).name.startswith(".obmanage-"):
                        base_hash = mirror.hash_stream
                        def interrupted(stream, size, *, check_cancel, progress):
                            def report(done):
                                hit("stage_readback")
                                if progress:
                                    progress(done)
                            return base_hash(stream, size, check_cancel=check_cancel, progress=report)
                        with patch.object(mirror, "hash_stream", interrupted):
                            return original(path, *args, **kwargs)
                    return original(path, *args, **kwargs)
                wrap(mirror, "_hash_file", read_stage)
            def publish(original, old, new, *args, **kwargs):
                ours = Path(canonical(new)) == dst / "copy.md"
                if ours:
                    hit("before_publish")
                value = original(old, new, *args, **kwargs)
                if ours:
                    hit("after_publish")
                return value
            wrap(mirror.os, "replace", publish)
            finalizing = False
            def finalize(original, *args, **kwargs):
                nonlocal finalizing
                finalizing = True
                try:
                    value = original(*args, **kwargs)
                    hit("after_baseline")
                    return value
                finally:
                    finalizing = False
            wrap(BaselineStore, "finalize_copy", finalize)
            class CommitBoundary(sqlite3.Connection):
                def commit(self):
                    if not finalizing or point != "sqlite_commit":
                        return super().commit()

                    def during_commit():
                        # SQLite has started the COMMIT VM and the write transaction is still open.
                        if self.in_transaction:
                            try:
                                hit("sqlite_commit")
                            except OSError:
                                return 1  # Interrupt this SQLite statement at its native progress callback.
                        return 0

                    self.set_progress_handler(during_commit, 1)
                    try:
                        return super().commit()
                    finally:
                        self.set_progress_handler(None, 0)
            def connect(original, *args, **kwargs):
                return original(*args, **dict(kwargs, factory=CommitBoundary))
            wrap(sqlite3, "connect", connect)
            def barrier(original, plan, cancel, progress, phase, *args):
                hit({"barrier_source": "delete_barrier", "post_delete_source": "after_deletes"}.get(phase))
                return original(plan, cancel, progress, phase, *args)
            wrap(mirror, "_require_current_source", barrier)
            def unlink(original, path, *args, **kwargs):
                ours = Path(canonical(path)).name.startswith("obsolete-")
                if ours:
                    hit("before_delete")
                value = original(path, *args, **kwargs)
                if ours:
                    hit("during_deletes")
                return value
            wrap(mirror.os, "unlink", unlink)
            wrap(mirror, "_verified_mirror_view", before("before_result"))
            result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
            assert reached
            print(json.dumps(dict(status=result.status, deleted=result.deleted_files, copied=result.copied_files)))
            return result
    finally:
        engine.content_cache.close()


def deploy(root, point):
    from obmanage.management import deployment
    if (root / ".interruption-fixture").read_bytes() != b"ObManage QA":
        raise ValueError("Expected a disposable test fixture")
    src, dst, state = (root / n for n in ("source", "target", "state"))
    engine = deployment.DeploymentEngine(state)
    original = deployment._rename_directory
    def rename(source, dest):
        original(source, dest)
        if ((point == "backup" and Path(dest).name.endswith(".backup")) or
                (point == "install" and Path(dest) == dst / ".obsidian")):
            print("CHECKPOINT", point, os.getpid(), flush=True)
            sys.stdin.buffer.read(1)
            raise RuntimeError("Parent must terminate the child")
    with patch.object(deployment, "_rename_directory", rename):
        plan = engine.analyze(deployment.DeploymentRequest((deployment.DeploymentSelection(
            deployment.DeploymentComponent.direct("obsidian", src, ".obsidian"),
            deployment.DeploymentTarget("qa", str(dst))),), label="comsync"))
        raise AssertionError(engine.execute(plan))


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve(strict=True)
    if sys.argv[2] == "deploy":
        deploy(root, sys.argv[3])
    else:
        simulate(root, *sys.argv[2:])
