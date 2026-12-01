"""Compare initial copy and its rescans on generated Windows data only."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from obmanage.scanning.metrics import latency_summary
from tools.benchmark_readonly_paths import Directory, system_temp
from tools.benchmark_sandbox import sandbox
from tools.benchmark_scanning import ROOT, api, benchmark_device, reference_package, report_destination, write_report
from tools.experiment_initial_sync import audit, inventory, projection, totals


BASELINE = "b77fb441f6cbc4d4347694f5ca4b38e17a368bdd"


def fixture(source, files):
    scopes = tuple(f"vault_{i + 1:03}" for i in range(4))
    for scope in scopes:
        (source / scope / ".obsidian").mkdir(parents=True)
        (source / scope / "empty").mkdir()
    for index in range(files):
        file = source / scopes[index % len(scopes)] / f"dir_{index % 16}" / f"{index:05}.md"
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(hashlib.sha256(str(index).encode()).digest() * 64)
    (source / scopes[-1] / "media.bin").write_bytes(bytes(range(256)) * 32768)
    return scopes


def sample(modules, source, target, state, expected, scopes, *, diagnostics=False, create_only=False):
    target.mkdir()
    engine = modules["management.incremental"].IncrementalEngine(state)
    metric_type = modules["metrics"].ScanMetrics

    def run(name, action):
        metrics = metric_type(name) if diagnostics else None
        started = time.perf_counter_ns()
        with metrics.activate() if metrics else nullcontext():
            value = action()
        return value, (time.perf_counter_ns() - started) / 1e9, metrics.report() if metrics else None

    def analyze(deep=False):
        return engine.analyze(str(source), str(target), deep=deep)

    initial, preview_seconds, preview_metrics = run("initial_preview", analyze)
    choices = {path: "local" for path in scopes}
    pairs = modules["management.incremental"].selected_plans(initial, choices)
    for pair, plan in pairs:
        relative = pair.relative_path + "/"
        actions = {item.relative_path: (item.action, item.size) for item in plan.items}
        assert actions == {p[len(relative):]: ("add" if s["kind"] == "file" else "mkdir", s["size"])
                           for p, s in expected.items() if p.startswith(relative)}
    kwargs = {"create_only": True} if create_only else {}
    result, execute_seconds, metrics = run("execute", lambda: engine.execute(initial, choices, **kwargs))
    assert result.status == "success", result.errors
    assert len(result.outcomes) == len(scopes)
    assert not any(o.result.deleted_files or o.result.deleted_dirs or o.result.renamed_items
                   for o in result.outcomes)
    assert sum(o.result.copied_bytes for o in result.outcomes) == totals(expected)["bytes"]
    verification = {}
    audit(source, target, expected, Event(), verification)
    rescans = {}
    for label, deep in (("warm", False), ("deep", True)):
        outcome, seconds, counts = run(label, lambda: analyze(deep))
        assert outcome.identical_count == len(scopes) and not outcome.pairs and not outcome.issues
        rescans[label] = dict(seconds=seconds, counts=counts["counts"] if counts else None)
    return dict(preview_seconds=preview_seconds, execute_seconds=execute_seconds,
                rescans=rescans, audit=verification["audits"][0], preview=preview_metrics, execution=metrics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=3, choices=range(1, 11))
    parser.add_argument("--baseline-ref", default=BASELINE)
    parser.add_argument("--target-parent", type=Path, help="Existing parent for disposable copy destinations")
    parser.add_argument("--output", type=Path, help="Save the report to a new JSON file")
    args = parser.parse_args()
    if not 4 <= args.files <= 20000:
        parser.error("provide 4–20000 synthetic small files")
    if args.output:
        report_destination(args.output)

    def revision(ref):
        return subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options",
                                        ref + "^{commit}"], cwd=ROOT, text=True).strip()

    baseline, head = revision(args.baseline_ref), revision("HEAD")
    tracked_dirty = bool(subprocess.check_output(["git", "status", "--porcelain", "-uno"], cwd=ROOT).strip())
    temp = Directory.bind(system_temp())
    reference_label = "2.8.3" if baseline == BASELINE else "reference"
    results = {key: [] for key in (reference_label, "current", "current_counted", "create_only_counted")}
    with ExitStack() as stack:
        stack.enter_context(temp.hold())
        root = stack.enter_context(sandbox(temp.physical))
        destination = stack.enter_context(sandbox(args.target_parent)) if args.target_parent else root
        reference = stack.enter_context(reference_package(baseline, work_dir=root))
        source_device = benchmark_device(root)
        target_device = source_device if destination == root else benchmark_device(destination)
        for round_index in range(args.rounds):
            directory = root / str(round_index)
            source = directory / "source"
            scopes = fixture(source, args.files)
            target_round = destination / str(round_index)
            target_round.mkdir(exist_ok=True)
            expected = projection(inventory(source, Event(), status="fixture"), scopes)
            current = api()
            variants = ((reference_label, reference), ("current", current))
            for label, modules in variants if round_index % 2 == 0 else variants[::-1]:
                results[label].append(sample(modules, source, target_round / label, directory / (label + "-state"),
                                             expected, scopes))
        # Count in independent executions, after the last uninstrumented sample.
        for label, create_only in (("current_counted", False), ("create_only_counted", True)):
            results[label].append(sample(current, source, destination / label, root / (label + "-state"),
                                         expected, scopes, diagnostics=True, create_only=create_only))
    summary = {}
    for label, _ in variants:
        rows = results[label]
        summary[label] = {key: latency_summary(row[key] for row in rows)
                          for key in ("preview_seconds", "execute_seconds")}
        summary[label].update({key: latency_summary(row["rescans"][key]["seconds"] for row in rows)
                               for key in ("warm", "deep")})
    median = {label: {key: value["p50"] for key, value in phases.items()} for label, phases in summary.items()}
    report = dict(baseline=baseline, candidate_head=head, candidate_tracked_dirty=tracked_dirty,
                  work=totals(expected), rounds=args.rounds,
                  environment=dict(platform=platform.platform(), python=platform.python_version(),
                                   source=source_device, target=target_device,
                                   os_cache="uncontrolled"), timing_seconds=summary, median=median, samples=results)
    if args.output:
        write_report(args.output, report)
        print(json.dumps(summary, indent=2))
    else:
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
