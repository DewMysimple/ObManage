"""Measure desktop mirror previews on an immutable engine and two disposable trees."""
from __future__ import annotations

import argparse
import importlib
import multiprocessing
import os
import platform
import shutil
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from obmanage.scanning.metrics import latency_summary
from tools.benchmark_sandbox import sandbox
from tools.benchmark_scanning import ROOT, benchmark_device, reference_package, report_destination, write_report

BASELINE = "dce94576b93a4ed3b3bb43f21191e89e4f2d4981"
FILE_BYTES = 256
PHASES = frozenset(("source_scan", "target_scan", "source_sha256", "target_sha256"))


def filename(index):
    return f"vault-{index % 4}/part-{index // 200:04}/note-{index:06}.md"


def content(index, changed=False):
    line = f"{'B' if changed else 'A'}{index:06d} ".encode("ascii")
    return line * (FILE_BYTES // len(line))


def fixture_shape(files):
    directories = 8 + sum(min(4, files - i) for i in range(0, files, 200))
    return {"files": files, "directories": directories, "bytes": files * FILE_BYTES}


def make_fixture(source, target, files):
    for root in (source, target):
        for i in range(4):
            (root / f"vault-{i}" / ".obsidian").mkdir(parents=True)
        for i in range(files):
            path = root / filename(i)
            if i % 200 < 4:
                path.parent.mkdir()
            path.write_bytes(content(i))


def rewrite(path, data):
    before = path.stat()
    path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise RuntimeError("Fixture could not preserve file size and mtime on this volume")


def worker(package_dir, source, target, state, files, diagnostic, restart, launch_ns):
    # The new interpreter imports the archived commit, including its own metrics context.
    sys.path.insert(0, str(package_dir))
    mirror = importlib.import_module("scan_reference.engine")
    metrics_type = importlib.import_module("scan_reference.scanning.metrics").ScanMetrics
    engine = mirror.SyncEngine(state)
    names = None
    rows = {}

    def preview(label, changes, *, deep=False, timed=True):
        nonlocal names
        metrics = metrics_type(label, detail_phases=PHASES) if diagnostic and timed else None
        with metrics.activate() if metrics else nullcontext():
            start = time.perf_counter_ns()
            plan = engine.analyze(str(source), str(target), for_review=True, deep=deep)
            finish = time.perf_counter_ns()
        if not plan.can_execute or not engine.prepared(plan):
            raise RuntimeError(f"Invalid benchmark preview in {label}: {plan.errors}")
        if names is None:
            names = {filename(i) for i in range(files)}
        items = {item.relative_path: item.action for item in plan.items}
        different = {name: action for name, action in items.items() if action != "skip"}
        copy_bytes = plan.bytes_to_copy
        expected_bytes = FILE_BYTES * sum(action in ("add", "update") for action in changes.values())
        if (different != changes or len(items) != len(plan.items)
                or items.keys() != names | changes.keys() or copy_bytes != expected_bytes):
            raise RuntimeError(f"Unexpected paths, actions or copy size in {label}")
        if not timed:
            return
        row = {"actions": {action: n for action, n in plan.counts.items() if n},
               "copy_bytes": copy_bytes}
        if metrics:
            row["diagnostics"] = metrics.report()
        else:
            row["scan_ms"] = (finish - start) / 1e6
            if label in ("first", "cold_start"):
                row["process_to_preview_ms"] = (finish - launch_ns) / 1e6
        rows[label] = row

    try:
        if restart:
            preview("cold_start", {})
            return rows
        preview("first", {})
        preview("warm", {})

        old = source / filename(0)
        rewrite(old, content(0, changed=True))
        preview("single_same_mtime", {filename(0): "update"})
        rewrite(old, content(0))
        preview("restore_single", {}, timed=False)
        batch = list(range(min(100, files)))
        for i in batch:
            rewrite(source / filename(i), content(i, changed=True))
        preview("batch", {filename(i): "update" for i in batch})
        for i in batch:
            rewrite(source / filename(i), content(i))
        preview("restore_edits", {}, timed=False)

        renamed = old.with_name("renamed.md")
        old.rename(renamed)
        preview("rename", {filename(0): "delete", renamed.relative_to(source).as_posix(): "add"})
        renamed.rename(old)
        preview("restore_rename", {}, timed=False)
        old.unlink()
        preview("delete", {filename(0): "delete"})
        old.write_bytes(content(0))
        preview("deep", {}, deep=True)
        return rows
    finally:
        engine.content_cache.close()


def fresh_worker(*args):
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(worker, *args, time.perf_counter_ns()).result()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=1000, help="Exact files per side (4–100000)")
    parser.add_argument("--repeats", type=int, default=10, help="Independent uninstrumented rounds")
    parser.add_argument("--diagnostic-rounds", type=int, default=1, help="Separate instrumented rounds")
    parser.add_argument("--engine-ref", default=BASELINE, help="Git revision of the measured engine")
    parser.add_argument("--source-parent", type=Path, help="Existing fixture parent outside vaults")
    parser.add_argument("--target-parent", type=Path, help="Existing fixture parent outside vaults")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 4 <= args.files <= 100000 or args.repeats < 1 or args.diagnostic_rounds < 0:
        parser.error("Expected 4–100000 files, positive repeats and nonnegative diagnostic rounds")
    report_destination(args.output)
    commit = subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options",
                                      args.engine_ref + "^{commit}"], cwd=ROOT, text=True).strip()
    with (sandbox(args.source_parent) as source_scratch, sandbox(args.target_parent) as target_scratch,
          sandbox() as scratch):
        endpoints = (source_scratch, target_scratch)
        devices = [benchmark_device(path) for path in endpoints]
        dataset = fixture_shape(args.files)
        required_by_volume = {}
        for root, device in zip(endpoints, devices):
            allocation = device.get("allocation_unit_bytes") or FILE_BYTES
            volume = root.stat().st_dev
            required = args.files * max(FILE_BYTES, allocation) + (dataset["directories"] + 1) * allocation
            required_by_volume[volume] = required_by_volume.get(volume, 0) + required
            if shutil.disk_usage(root).free < required_by_volume[volume]:
                parser.error("Insufficient free space for the requested fixture")
        source, target = source_scratch / "source", target_scratch / "target"
        make_fixture(source, target, args.files)
        report = {"format": 1, "engine_commit": commit, "workload": "mirror_preview", "dataset_per_endpoint": dataset,
                  "environment": {"platform": platform.platform(), "python": platform.python_version(),
                                  "cpu": platform.processor(), "source": devices[0], "target": devices[1],
                                  "os_cache": "uncontrolled", "physical_replug": "not exercised"},
                  "timing": [], "diagnostics": []}
        with reference_package(commit, work_dir=scratch):
            for round_index in range(args.repeats + args.diagnostic_rounds):
                measured = round_index < args.repeats
                with sandbox() as round_scratch:
                    common = (scratch, source, target, round_scratch / "state", args.files, not measured)
                    sample = fresh_worker(*common, False)
                    # The first process has exited. Only its SQLite baseline persists.
                    sample.update(fresh_worker(*common, True))
                group = "timing" if measured else "diagnostics"
                report[group].append(sample)
                print(f"{args.files} files: {group} round {len(report[group])} complete", flush=True)
        report["summary_ms"] = {label: latency_summary(row[label]["scan_ms"] for row in report["timing"])
                                for label in report["timing"][0]}
        report["process_to_preview_ms"] = {
            label: latency_summary(row[label]["process_to_preview_ms"] for row in report["timing"])
            for label in ("first", "cold_start")}
    write_report(args.output, report)


if __name__ == "__main__":
    main()
