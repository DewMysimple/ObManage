"""Compare reviewed daily mirrors in fresh Windows processes on disposable twin datasets.

prepare creates a new private work directory and unique directories on both volumes.
run takes LABEL=CODE_DIRECTORY revisions, rotating their order on every round.
Only the anonymous JSONL samples are suitable for a public report.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread

FILES, NOTES, SMALL_ATTACHMENTS, DIRECTORIES = 28681, 14717, 13900, 128
SCENARIOS = ("restart0", "restart3", "restart100", "deep")
FUNCTIONAL_CASES = ("add_update", "delete_only", "mixed", "target_edit", "source_edit", "restored_target", "after_preview")
PHASES = frozenset(("planning", "execute_preflight", "final_barrier", "delete_stage",
                    "post_delete_revalidation", "copy_pipeline", "postwrite_recheck"))


@contextmanager
def measurement_slot(work):
    """Serialize even separately launched comparisons. The OS releases the slot on exit."""
    with (work / "measurement.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


@contextmanager
def reporting_control(control):
    """Remove only explanatory work in a private control process, never in the application."""
    if control == "normal":
        yield
        return
    from unittest.mock import patch
    from obmanage import engine, sync_progress
    from obmanage.content_evidence import FileEvidence
    from obmanage.scanning.metrics import ScanMetrics
    def forward(activity, event):
        if activity.callback is not None:
            activity.callback(event)
    with ExitStack() as restore:
        restore.enter_context(patch.object(sync_progress.SyncActivity, "report", forward))
        if control == "no_reporting":
            restore.enter_context(patch.object(sync_progress, "checkpoint", lambda *args, **kwargs: None))
            restore.enter_context(patch.object(ScanMetrics, "add", lambda *args: None))
            restore.enter_context(patch.object(engine, "_describe_evidence", lambda item, plan: item))
            restore.enter_context(patch.object(FileEvidence, "observed", lambda self, kind: self))
        yield


def row(index):
    suffix = ("md" if index < NOTES else "png" if index < NOTES + SMALL_ATTACHMENTS
              else "mp4" if index < FILES - 17 else "bin")
    return Path(f"group_{index % DIRECTORIES:03d}") / f"file_{index:05d}.{suffix}"


def populate(root, gib):
    for index in range(DIRECTORIES):
        (root / f"group_{index:03d}").mkdir()
    block = b"0123456789ABCDEF" * 65536
    large, extra = divmod((gib << 30) - NOTES * 8192 - SMALL_ATTACHMENTS * 4096, 64)
    for index in range(FILES):
        length = (8192 if index < NOTES else 4096 if index < NOTES + SMALL_ATTACHMENTS else
                  large + int(index - NOTES - SMALL_ATTACHMENTS < extra))
        with (root / row(index)).open("xb") as output:
            while length:
                size = min(len(block), length)
                output.write(block[:size])
                length -= size


def prepare(args):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.benchmark_sandbox import test_parent

    if args.gib < 1 or args.work.exists() or len(set(args.labels)) != len(args.labels):
        raise ValueError("Choose a new work directory, unique labels and at least 1 GiB")
    parents = [test_parent(p)[0] for p in (args.local_parent, args.portable_parent)]
    test_parent(args.work.parent)
    if not all(label.replace(".", "").isalnum() for label in args.labels):
        raise ValueError("Use simple version labels")
    for parent in parents:
        if shutil.disk_usage(parent).free < (args.gib * len(args.labels) + 4) << 30:
            raise ValueError("Insufficient free space for independent fixtures")
    args.work.mkdir()
    fixtures = {}
    for label in args.labels:
        token = uuid.uuid4().hex
        ends = []
        for parent in parents:
            outer = Path(tempfile.mkdtemp(prefix="ObManage-qa-" + token + "-", dir=parent))
            (outer / ".fixture").write_text(token, encoding="ascii")
            vault = outer / "vault"
            vault.mkdir()
            info = vault.stat()
            ends.append([str(outer), info.st_dev, info.st_ino])
        fixtures[label] = dict(token=token, ends=ends)
        (args.work / "fixtures.json").write_text(json.dumps(fixtures), encoding="utf-8")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda end: populate(Path(end[0]) / "vault", args.gib), ends))
        print("prepared", label, FILES, args.gib, "GiB per endpoint", flush=True)


def endpoints(work, label):
    fixture = json.loads((work / "fixtures.json").read_text(encoding="utf-8"))[label]
    roots = []
    for directory, device, inode in fixture["ends"]:
        outer = Path(directory)
        token = fixture["token"]
        root = outer / "vault"
        if (not outer.name.startswith("ObManage-qa-" + token + "-") or outer.resolve() != outer
                or (outer / ".fixture").read_text(encoding="ascii") != token
                or root.resolve() != root or (root.stat().st_dev, root.stat().st_ino) != (device, inode)):
            raise ValueError("Isolated fixture identity changed")
        roots.append(root)
    return roots


def save_trials(args, stream, rows):
    """Append a complete child run together; resuming a partial older run keeps its verified rows."""
    path = args.work / (stream + ".jsonl")
    if not rows:
        return
    if getattr(args, "resume", False) and path.is_file():
        def key(row):
            return (row["version"], row["round"], row["scenario"], row["diagnostics"],
                    row.get("control", "normal"), row.get("variant", ""), row.get("mode"), row.get("reverse"))
        wanted = {key(row) for row in rows}
        with path.open(encoding="utf-8") as source:
            for line in source:
                previous = json.loads(line)
                if previous["verified"]:
                    wanted.discard(key(previous))
        rows = [row for row in rows if key(row) in wanted]
    if rows:
        with path.open("a", encoding="utf-8") as output:
            output.write("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))


def functional(args, roots, code_id):
    from obmanage.engine import SyncEngine
    from obmanage.scanning.metrics import ScanMetrics
    from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync
    from mirror_probe import probe

    samples = []
    for mode in ("mirror", "no_video"):
        for reverse in (False, True):
            for case in FUNCTIONAL_CASES:
                a, b = reversed(roots) if reverse else roots
                with (tempfile.TemporaryDirectory(dir=a.parent, prefix="qa-case-") as s,
                      tempfile.TemporaryDirectory(dir=b.parent, prefix="qa-case-") as t,
                      tempfile.TemporaryDirectory(dir=args.work, prefix="qa-state-") as st):
                    src, dst = Path(s).resolve(strict=True), Path(t).resolve(strict=True)
                    if src.parent != a.parent or dst.parent != b.parent:
                        raise ValueError("Unexpected temporary directory")
                    for root in (src, dst):
                        (root / "keep.md").write_bytes(b"same")
                        (root / "edit.md").write_bytes(b"old!")
                    e = SyncEngine(st)
                    req = SyncRequest(str(src), str(dst), "来源", "目标", mode, SyncIntent.PREVIEW, reuse_attachments=True)
                    try:
                        assert run_sync(e, req, Event(), None).can_execute
                        e.content_cache.close()

                        if case in ("mixed", "add_update", "source_edit"):
                            (src / "edit.md").write_bytes(b"new!")
                        if case in ("mixed", "add_update", "after_preview"):
                            (src / "added.md").write_bytes(b"insert")
                        if case in ("mixed", "delete_only", "after_preview"):
                            (dst / "extra.md").write_bytes(b"remove")
                        if mode == "no_video":
                            (dst / "protected.mp4").write_bytes(b"do not change")
                        def edit_target():
                            path = dst / "edit.md"
                            before = path.stat()
                            path.write_bytes(b"disk")
                            if case in ("restored_target", "after_preview"):
                                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                        if case in ("target_edit", "restored_target"):
                            edit_target()
                        original = {p.name: p.read_bytes() for p in src.iterdir()}
                        metrics = ScanMetrics(detail_phases=PHASES) if args.detail else None
                        observations = (probe(metrics, src, dst, {"edit.md", "extra.md", "added.md"})
                                        if args.probe else nullcontext())
                        result = None
                        with observations, metrics.activate() if metrics is not None else nullcontext():
                            start = time.perf_counter()
                            plan = run_sync(e, req, Event(), lambda _: None)
                            mid = time.perf_counter()
                            assert plan.can_execute, plan.errors
                            if case in ("target_edit", "restored_target"):
                                assert plan.counts["update"] == 1 and (dst / "edit.md").read_bytes() == b"disk"
                                status = "detected_in_preview"
                            else:
                                if case == "after_preview":
                                    edit_target()
                                result = run_sync(e, replace(req, reviewed_plan=plan, intent=SyncIntent.MANUAL),
                                                  Event(), lambda _: None)
                                status = result.status
                                if case == "after_preview":
                                    assert status == "failed" and result.preflight_failed
                                    assert not (result.copied_files or result.deleted_files)
                                    assert (dst / "extra.md").exists() and (dst / "edit.md").read_bytes() == b"disk"
                                else:
                                    assert status == "success" and not result.remaining_plan.has_changes
                                    assert {p.name: p.read_bytes() for p in dst.iterdir()
                                            if p.suffix != ".mp4"} == original
                            elapsed = time.perf_counter() - start
                        assert {p.name: p.read_bytes() for p in src.iterdir()} == original
                        if mode == "no_video":
                            assert (dst / "protected.mp4").read_bytes() == b"do not change"
                        sample = dict(version=args.label, engine_id=code_id, variant=args.variant,
                                      scenario=case, mode=mode, reverse=reverse, round=args.round,
                                      diagnostics=diagnostics(args), total_s=elapsed, preview_s=mid-start, status=status,
                                      verified=True, preview_summary=plan.analysis_summary)
                        if result is not None:
                            sample["execution_summary"] = result.timing_summary
                        if metrics is not None:
                            sample["metrics"] = metrics.report()
                        samples.append(sample)
                    finally:
                        e.content_cache.close()
    save_trials(args, "functional", samples)


def progress_trial(args):
    from PySide6.QtWidgets import QApplication
    from obmanage.models import Progress, SyncStage
    from obmanage.scanning.metrics import ScanMetrics
    from obmanage.sync_progress import SyncActivity
    from obmanage.tasking import FeatureWorker

    app = QApplication.instance() or QApplication([])
    worker = FeatureWorker(lambda *_: None)
    seen = []
    worker.progress.connect(lambda event: seen.append(event))
    metrics = ScanMetrics(detail_phases=frozenset({"gui_progress"}) if args.detail else frozenset())
    offered = FILES + 1
    def produce():
        with metrics.activate():
            activity = SyncActivity(worker._progress, metrics, deep=False)
            activity.stage = SyncStage.COMPARE
            for i in range(FILES):
                if i % 64 == 0:
                    metrics.add("source_hash_bytes", 8)
                activity.report(Progress("compare", relative_path=str(i), completed_files=i + 1, total_files=FILES))
            activity.report(Progress("cancelled", stage=SyncStage.FINALIZE))
    start = time.perf_counter()
    thread = Thread(target=produce)
    thread.start()
    thread.join()
    app.processEvents()
    elapsed = time.perf_counter() - start
    assert len(seen) == 1 and seen[0].phase == "cancelled" and seen[0].activity.source_bytes == ((FILES + 63) // 64) * 8
    sample = dict(version=args.label, scenario="progress", round=args.round, variant=args.variant, verified=True,
                  diagnostics="detail" if args.detail else "off", total_s=elapsed, events=offered,
                  delivered=len(seen), coalesced=offered-len(seen), metrics=metrics.report())
    save_trials(args, "progress", [sample])
    worker.deleteLater()

def run_child(args):
    sys.path.insert(0, str(args.code.resolve(strict=True)))
    from obmanage import __version__
    from obmanage.engine import SyncEngine
    from obmanage.scanning.metrics import ScanMetrics
    from obmanage.sync_workflow import SyncIntent, SyncRequest, run_sync

    if args.scenario == "progress":
        return progress_trial(args)
    code_id = hashlib.sha256()
    for name in ("engine.py", "source_recheck.py", "store.py", "sync_progress.py", "scanning/metrics.py"):
        module = args.code / "obmanage" / name
        if module.is_file():
            code_id.update(module.read_bytes().replace(b"\r\n", b"\n"))
    source, target = endpoints(args.work, args.label)
    if args.scenario == "functional":
        return functional(args, (source, target), code_id.hexdigest())
    engine = SyncEngine(args.work / ("state-" + args.label))
    request = SyncRequest(str(source), str(target), "本机", "移动盘", "mirror",
                          SyncIntent.PREVIEW, reuse_attachments=True)
    samples = []

    def measure(scenario, edits):
        for index in range(edits):
            note = source / row(index)
            if note.resolve(strict=True) != note or note.stat().st_size != 8192:
                raise ValueError("Unexpected fixture note")
            with note.open("r+b") as file:
                first = file.read(1)
                file.seek(0)
                file.write(bytes([first[0] ^ 1]))
        metrics = ScanMetrics(detail_phases=PHASES) if args.detail else None
        if args.probe:
            from mirror_probe import probe
            observations = probe(metrics, source, target, {os.path.normcase(str(row(i))) for i in range(edits)})
        else:
            observations = nullcontext()
        last = None
        events = 0
        def progress(event):
            nonlocal last, events
            last = event
            events += 1
        with observations, metrics.activate() if metrics else nullcontext(), reporting_control(args.control):
            started_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
            cpu_started = time.process_time()
            start = time.perf_counter()
            plan = run_sync(engine, replace(request, deep=scenario == "deep"), Event(), progress)
            after_preview = time.perf_counter()
            assert plan.can_execute and plan.counts["update"] == edits, plan.errors
            preview_summary = plan.analysis_summary
            preview_counts = getattr(plan, "sync_counts", None)
            retained = plan.counts["baseline"]
            result = None
            if scenario not in ("deep", "seed"):
                result = run_sync(engine, replace(request, intent=SyncIntent.MANUAL, reviewed_plan=plan),
                                  Event(), progress)
                if edits:
                    assert result.status == "success" and result.copied_files == edits, result.errors
                    assert not result.remaining_plan.has_changes
                else:
                    assert result.can_execute and not result.has_changes
            elapsed = time.perf_counter() - start
            cpu_seconds = time.process_time() - cpu_started
        if scenario == "seed":
            return
        if scenario == "deep":
            assert plan.counts["skip"] == FILES and not plan.has_changes and retained == 0
            size = sum(s["size"] for s in plan.context["source_entries"].values() if s["kind"] == "file")
            if preview_counts is not None:
                assert preview_counts.source_bytes == preview_counts.target_bytes == size
                assert preview_counts.hashes == 2 * FILES and preview_counts.staged_bytes == preview_counts.published_bytes == 0
            elif metrics is not None:
                assert metrics.counts["hash_files"] == 2 * FILES and metrics.counts["hash_bytes"] == 2 * size
        sample = dict(version=args.label, code_version=__version__, engine_id=code_id.hexdigest(),
                      scenario=scenario, round=args.round, started_utc=started_utc,
                      diagnostics="probe" if args.probe else "detail" if metrics else "off", control=args.control,
                      variant=args.variant,
                      total_s=elapsed, cpu_s=cpu_seconds, preview_s=after_preview-start, events=events,
                      retained_paths=retained, changed=edits, verified=True, preview_frozen=True,
                      preview_summary=preview_summary)
        if preview_counts is not None:
            sample["preview_counts"] = asdict(preview_counts)
        if result is not None:
            sample["execution_summary"] = getattr(result, "timing_summary", "") or getattr(result, "analysis_summary", "")
            if (counts := getattr(result, "sync_counts", None)) is not None:
                sample["execution_counts"] = asdict(counts)
        if metrics:
            sample["metrics"] = metrics.report()
        samples.append(sample)
        print(args.label, scenario, args.round, sample["diagnostics"], round(elapsed, 3), flush=True)

    try:
        edits = int(args.scenario[7:]) if args.scenario.startswith("restart") else 0
        measure(args.scenario, edits)
        if args.scenario == "restart0":
            measure("warm0", 0)
            measure("warm3", 3)
        save_trials(args, "samples", samples)
    finally:
        engine.content_cache.close()


def diagnostics(args):
    return "probe" if args.probe else "detail" if args.detail else "off"


def completed_samples(args):
    complete = set()
    for file in ("samples", "functional", "progress"):
        path = args.work / (file + ".jsonl")
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            s = json.loads(line)
            if (s["verified"] and s["diagnostics"] == diagnostics(args)
                    and s.get("control", "normal") == args.control and s.get("variant", "") == args.variant):
                case = (s["scenario"], s["mode"], s["reverse"]) if file == "functional" else s["scenario"]
                complete.add((s["version"], s["round"], case))
    return complete


def run(args):
    if args.probe and not args.detail:
        raise ValueError("The suboperation probe requires --detail")
    versions = [v.split("=", 1) for v in args.versions]
    complete = completed_samples(args) if args.resume else set()
    for round_no in range(args.first_round, args.first_round + args.rounds):
        for label, code in (versions if round_no % 2 else reversed(versions)):
            for scenario in args.scenarios:
                cases = ("restart0", "warm0", "warm3") if scenario == "restart0" else (scenario,)
                if scenario == "functional":
                    cases = ((case, mode, reverse) for case in FUNCTIONAL_CASES
                             for mode in ("mirror", "no_video") for reverse in (False, True))
                if all((label, round_no, case) in complete for case in cases):
                    continue
                command = [sys.executable, "-X", "utf8", __file__, "child", str(args.work),
                           label, code, scenario, str(round_no)]
                if args.resume:
                    command.append("--resume")
                if args.detail:
                    command.append("--detail")
                if args.probe:
                    command.append("--probe")
                if args.control != "normal":
                    command.extend(("--control", args.control))
                if args.variant:
                    command.extend(("--variant", args.variant))
                subprocess.run(command, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    init = actions.add_parser("prepare")
    init.add_argument("work", type=Path)
    init.add_argument("local_parent", type=Path)
    init.add_argument("portable_parent", type=Path)
    init.add_argument("labels", nargs="+")
    init.add_argument("--gib", type=int, default=1)
    runner = actions.add_parser("run")
    runner.add_argument("work", type=Path)
    runner.add_argument("versions", nargs="+")
    runner.add_argument("--rounds", type=int, default=10)
    runner.add_argument("--first-round", type=int, default=1)
    runner.add_argument("--resume", action="store_true", help="Skip verified complete version/round/scenario groups")
    runner.add_argument("--scenarios", nargs="+", choices=(*SCENARIOS, "seed", "functional", "progress"), default=SCENARIOS)
    child = actions.add_parser("child")
    child.add_argument("work", type=Path)
    child.add_argument("label")
    child.add_argument("code", type=Path)
    child.add_argument("scenario", choices=(*SCENARIOS, "seed", "functional", "progress"))
    child.add_argument("round", type=int)
    child.add_argument("--resume", action="store_true")
    for command in (child, runner):
        command.add_argument("--detail", action="store_true")
        command.add_argument("--probe", action="store_true")
        command.add_argument("--control", choices=("normal", "no_snapshots", "no_reporting"), default="normal")
        command.add_argument("--variant", default="", help="Public label for a single-cost-point experiment")
    args = parser.parse_args()
    if args.action == "child":
        with measurement_slot(args.work) if args.scenario != "progress" else nullcontext():
            run_child(args)
    else:
        {"prepare": prepare, "run": run}[args.action](args)


if __name__ == "__main__":
    main()
