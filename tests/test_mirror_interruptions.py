import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from queue import Queue
from threading import Event, Thread

import pytest


WORKER = Path(__file__).resolve().parents[1] / "tools" / "mirror_interruption_worker.py"
POINTS = ("before_stage", "before_registration", "before_source_read", "source_read", "stage_write",
          "before_readback", "stage_readback", "after_readback", "before_publish", "after_publish",
          "sqlite_commit", "after_baseline", "delete_barrier", "before_delete", "during_deletes",
          "after_deletes", "before_result")


def interrupt(command, point):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8") as child:
        arrived = Queue()
        reader = Thread(target=lambda: arrived.put(child.stdout.readline()), daemon=True)
        reader.start()
        try:
            marker = arrived.get(timeout=30).strip().split()
            assert len(marker) == 3 and marker[:2] == ["CHECKPOINT", point], marker
            pid = int(marker[2])
            if os.name == "nt":
                terminate_windows_interpreter(pid)
            else:
                import signal
                assert pid == child.pid
                os.kill(pid, signal.SIGKILL)
            child.wait(timeout=10)
            assert child.returncode != 0
        finally:
            if child.poll() is None:
                child.kill()
            reader.join(timeout=2)


def terminate_windows_interpreter(pid):
    """A Windows venv redirector can have a different PID from the interpreter holding the stage."""
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = w.DWORD, w.BOOL, w.DWORD
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)
    kernel.TerminateProcess.argtypes = w.HANDLE, w.UINT
    kernel.WaitForSingleObject.argtypes = w.HANDLE, w.DWORD
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = w.HANDLE, ctypes.POINTER(w.DWORD)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    handle = kernel.OpenProcess(0x100000 | 0x1000 | 1, False, pid)  # SYNCHRONIZE, QUERY_LIMITED, TERMINATE
    assert handle, ctypes.WinError(ctypes.get_last_error())
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = w.DWORD(len(buf))
        assert kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        assert any(os.path.samefile(buf.value, exe) for exe in (sys.executable, sys._base_executable))
        assert kernel.TerminateProcess(handle, 2118), ctypes.WinError(ctypes.get_last_error())
        assert kernel.WaitForSingleObject(handle, 10_000) == 0
        code = w.DWORD()
        assert kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 2118
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.parametrize("behavior", ["error", "kill"])
@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("mode", ["mirror", "no_video"])
def test_interrupted_mirror_restarts_from_actual_files(tmp_path, point, behavior, mode, interruption_endpoints):
    (tmp_path / ".interruption-fixture").write_bytes(b"ObManage QA")
    src, dst = interruption_endpoints
    src.mkdir()
    dst.mkdir()
    payload = b"N" * (6 * 1024**2 + 7)
    (src / "copy.md").write_bytes(payload)
    (dst / "copy.md").write_bytes(b"old")
    extras = {"obsolete-1.md": b"first original", "obsolete-2.md": b"second original"}
    for name, data in extras.items():
        (dst / name).write_bytes(data)
    if mode == "no_video":
        (dst / "protected.mp4").write_bytes(b"independent video")
    command = [sys.executable, "-X", "utf8", str(WORKER), str(tmp_path), point]
    if behavior == "kill":
        interrupt([*command, behavior, mode, str(dst), str(src)], point)
    else:
        run = subprocess.run([*command, behavior, mode, str(dst), str(src)], capture_output=True,
                             text=True, encoding="utf8", timeout=40)
        assert run.returncode == 0, run.stderr
        assert "CHECKPOINT " + point in run.stdout
        assert json.loads(run.stdout.splitlines()[-1])["status"] == "failed"
    index = POINTS.index(point)
    published = index >= POINTS.index("after_publish")
    assert (dst / "copy.md").read_bytes() == (payload if published else b"old")
    assert (src / "copy.md").read_bytes() == payload and list(src.iterdir()) == [src / "copy.md"]
    expected_extras = ({} if point in ("after_deletes", "before_result") else
                       {"obsolete-2.md": extras["obsolete-2.md"]} if point == "during_deletes" else extras)
    assert {p.name: p.read_bytes() for p in dst.glob("obsolete-*.md")} == expected_extras
    if mode == "no_video":
        assert (dst / "protected.mp4").read_bytes() == b"independent video"
    temps = list(dst.glob(".obmanage-*.tmp"))
    was_staged = POINTS.index("before_registration") <= index < POINTS.index("after_publish")
    assert len(temps) == int(behavior == "kill" and was_staged)
    # A new process sees the SQLite state before its first read-only preview.
    # An edit made after the interruption cannot be replayed over on startup.
    (dst / "post-crash.md").write_bytes(b"independent work")
    before = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in dst.iterdir()}
    restart = subprocess.run([*command, "inspect", mode, str(dst), str(src)], capture_output=True,
                             text=True, encoding="utf8", timeout=30)
    assert restart.returncode == 0, restart.stderr
    state = json.loads(restart.stdout)
    assert state["integrity"] == "ok"
    # A handled failure triggers a fresh remaining-difference scan. A killed
    # process cannot take this path or publish a baseline for unverified bytes.
    known = published if behavior == "error" else index >= POINTS.index("after_baseline")
    assert state["committed"] == ([hashlib.sha256(payload).hexdigest()] if known else [])
    registered = POINTS.index("before_source_read") <= index < POINTS.index("after_baseline")
    assert state["owned"] == int(behavior == "kill" and registered)
    assert state["items"]["post-crash.md"] == "delete"
    assert state["items"]["copy.md"] == ("skip" if published else "update")
    complete_stage = index >= POINTS.index("before_readback")
    assert all(state["items"][p.name] == ("delete" if complete_stage else "error") for p in temps)
    assert bool(state["errors"]) == bool(temps and not complete_stage)
    assert before == {p.name: hashlib.sha256(p.read_bytes()).digest() for p in dst.iterdir()}


@pytest.fixture
def interruption_endpoints(tmp_path):
    parent = os.environ.get("OBMANAGE_QA_EXFAT_PARENT")
    if parent is None:
        yield tmp_path / "source", tmp_path / "target"
        return
    from obmanage.paths import volume_identity
    portable = Path(parent).resolve(strict=True)
    assert volume_identity(portable).lower().endswith(":exfat") and volume_identity(tmp_path) != volume_identity(portable)
    with tempfile.TemporaryDirectory(dir=portable, prefix="ObManage-qa-fault-") as generated:
        role = os.environ.get("OBMANAGE_QA_USB_ROLE", "target")
        assert role in ("source", "target")
        if role == "source":
            yield Path(generated) / "source", tmp_path / "target"
        else:
            yield tmp_path / "source", Path(generated) / "target"


@pytest.mark.parametrize("point", ["backup", "install"])
def test_killed_deployment_has_recoverable_authenticated_record(tmp_path, point):
    from obmanage.management.deployment import DeploymentEngine
    from obmanage.management.recovery import require_recovery_clear
    from obmanage.models import SyncError

    (tmp_path / ".interruption-fixture").write_bytes(b"ObManage QA")
    src, dst, state = tmp_path / "source", tmp_path / "target" / ".obsidian", tmp_path / "state"
    src.mkdir()
    dst.mkdir(parents=True)
    (dst / "old.json").write_bytes(b"original")
    (src / "new.json").write_bytes(b"published")
    interrupt([sys.executable, "-X", "utf8", str(WORKER), str(tmp_path), "deploy", point], point)
    engine = DeploymentEngine(state)
    batch, = engine.list_batches()
    with pytest.raises(SyncError):
        require_recovery_clear(state)
    if dst.exists():
        (dst / "after-crash.md").write_bytes(b"new user work")
    preview = engine.inspect_recovery(batch.batch_id)
    result = engine.rollback(batch.batch_id, preview=preview)
    assert result.success, result.errors
    assert (dst / "old.json").read_bytes() == b"original"
    assert (src / "new.json").read_bytes() == b"published"
    if point == "install":
        preserved, = (state / "backups").rglob("after-crash.md")
        assert preserved.read_bytes() == b"new user work"
    require_recovery_clear(state)


@pytest.mark.parametrize("point,alter,can_clean", [
    ("before_registration", False, False), ("stage_write", False, False),
    ("after_readback", False, True), ("after_readback", True, False),
])
def test_recovery_preview_binds_stage_to_original_expected_bytes(tmp_path, point, alter, can_clean):
    import os
    from obmanage.engine import SyncEngine
    from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync

    (tmp_path / ".interruption-fixture").write_bytes(b"ObManage QA")
    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    (src / "copy.md").write_bytes(b"N" * (6 * 1024**2 + 7))
    (dst / "copy.md").write_bytes(b"old")
    for n in (1, 2):
        (dst / f"obsolete-{n}.md").write_bytes(b"old extra")
    interrupt([sys.executable, "-X", "utf8", str(WORKER), str(tmp_path), point, "kill", "mirror"], point)
    stage, = dst.glob(".obmanage-*.tmp")
    if alter:
        original = stage.stat()
        with stage.open("r+b") as handle:
            handle.write(b"independent")
        os.utime(stage, ns=(original.st_atime_ns, original.st_mtime_ns))
    expected = stage.read_bytes()
    engine = SyncEngine(tmp_path / "state")
    req = SyncRequest(str(src), str(dst), "本机", "移动盘", "mirror", SyncIntent.PREVIEW, reuse_attachments=True)
    try:
        plan = run_sync(engine, req, Event(), None)
        assert any(i.relative_path == stage.name for i in plan.items), plan.errors
        row = next(i for i in plan.items if i.relative_path == stage.name)
        if can_clean:
            assert plan.can_execute and row.action == "delete" and "暂存" in row.reason
            result = run_sync(engine, replace(req, intent=SyncIntent.MANUAL, reviewed_plan=plan), Event(), None)
            assert result.status == "success" and not stage.exists()
            assert (dst / "copy.md").read_bytes() == (src / "copy.md").read_bytes()
        else:
            assert not plan.can_execute and row.action == "error" and "暂存" in row.reason
            result = engine.execute(plan)
            assert result.status == "failed" and not result.deleted_files
            assert stage.read_bytes() == expected and (dst / "copy.md").read_bytes() == b"old"
            assert all((dst / f"obsolete-{n}.md").exists() for n in (1, 2))
    finally:
        engine.content_cache.close()


@pytest.mark.parametrize("invalid", ["legacy", "changed_parent", "changed_volume", "wrong_size", "absent"])
def test_recovery_respects_legacy_records_and_original_location(tmp_path, invalid):
    from contextlib import closing
    from obmanage.engine import SyncEngine, _stage_expectation
    from obmanage.paths import identity, native, snapshot
    from obmanage.store import BaselineStore

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (target / "folder").mkdir()
    (source / "keep.md").write_bytes(b"unchanged")
    (target / "keep.md").write_bytes(b"unchanged")
    engine = SyncEngine(tmp_path / "state")
    try:
        plan = engine.analyze(str(source), str(target))
        stage = target / "folder" / ".obmanage-legacy.tmp"
        stage.write_bytes(b"residue")
        expected = _stage_expectation(plan, str(stage), 7, hashlib.sha256(b"residue").hexdigest())
        if invalid == "changed_parent":
            expected["location"][-1][-1] += 1
        elif invalid == "changed_volume":
            expected["location"][1] += "-other"
        elif invalid == "wrong_size":
            expected["size"] += 1
        with closing(BaselineStore(engine.state_dir)) as store:
            store.register_temp(plan.pair_id, native(stage), identity(snapshot(stage)),
                                expectation=None if invalid == "legacy" else expected)
        if invalid == "absent":
            stage.unlink()
        updated = engine.analyze(str(source), str(target))
        with closing(BaselineStore(engine.state_dir)) as store:
            assert len(store.temps(plan.pair_id)) == (0 if invalid == "absent" else 1)
        if invalid == "absent":
            assert updated.can_execute and not any(row.relative_path.endswith(".tmp") for row in updated.items)
        else:
            assert not updated.can_execute and any(row.action == "error" for row in updated.items)
            assert engine.execute(updated).status == "failed" and stage.read_bytes() == b"residue"
    finally:
        engine.content_cache.close()
