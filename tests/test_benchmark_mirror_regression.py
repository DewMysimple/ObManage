import json
from types import SimpleNamespace

import pytest

from tools import benchmark_mirror_regression as bench
from tools import check_usb_interruption as usb
from tools import report_mirror_regression as report


def sample(phase, duration):
    return dict(version="2.11.8", scenario=phase, round=51, diagnostics="off", verified=True,
                total_s=duration, preview_s=1.0, execution_summary="verified")


def test_resume_of_partial_warm_group_preserves_existing_verified_trial(tmp_path):
    args = SimpleNamespace(work=tmp_path, resume=True)
    first = sample("restart0", 10.0)
    bench.save_trials(args, "samples", [first])
    group = [sample("restart0", 12.0), sample("warm0", 4.0), sample("warm3", 8.0)]
    bench.save_trials(args, "samples", group)
    bench.save_trials(args, "samples", group)
    stored = [json.loads(s) for s in (tmp_path / "samples.jsonl").read_text().splitlines()]
    assert stored == [first, *group[1:]]


def test_report_preserves_raw_phases_and_distinguishes_legacy_unavailable_counts(tmp_path):
    args = SimpleNamespace(work=tmp_path, resume=False)
    early = dict(sample("restart0", 8.0), preview_counts={"source_bytes": 1234}, execution_counts={"hashes": 4})
    measured = dict(sample("restart0", 14.0), round=52, preview_frozen=True, preview_counts={"source_bytes": 7},
                    metrics={"seconds": {"execute_preflight": 10.0}})
    bench.save_trials(args, "samples", [early, measured])
    output = tmp_path / "report.json"
    report.export(tmp_path, output)
    summary, = json.loads(output.read_text())["groups"]
    assert (summary["n"], summary["p50_s"], summary["p95_s"], summary["population_sd_s"]) == (2, 11.0, 14.0, 3.0)
    assert summary["stages"]["execute_preflight"]["n"] == 1
    old, current = [json.loads(s) for s in output.with_suffix(".jsonl").read_text().splitlines()]
    assert old["preview_metrics_unavailable"] and "preview_counts" not in old
    assert old["execution_counts"] == {"hashes": 4} and current["preview_counts"] == {"source_bytes": 7}
    original = (tmp_path / "samples.jsonl").read_bytes()
    with pytest.raises(ValueError, match="separate"):
        report.export(tmp_path, tmp_path / "samples.json")
    assert (tmp_path / "samples.jsonl").read_bytes() == original
    bindings = tmp_path / "fixtures.json"
    bindings.write_bytes(b"owned fixtures")
    with pytest.raises(ValueError, match="separate"):
        report.export(tmp_path, bindings)
    assert bindings.read_bytes() == b"owned fixtures"
    old = dict(summary, version="2.11.8", rounds=list(range(10)), n=10, p50_s=11.0, p95_s=16.0)
    new = dict(old, version="2.11.10", p50_s=10.0, p95_s=17.0)
    comparison, = report.performance_comparisons([new, old, dict(new, version="trial")])
    assert comparison["complete"] and comparison["paired_rounds"] == 10
    assert comparison["p50_s"]["at_or_below_baseline"] and not comparison["p95_s"]["at_or_below_baseline"]
    incomplete, = report.performance_comparisons([old, dict(new, rounds=list(range(1, 11)))])
    assert not incomplete["complete"] and "p95_s" not in incomplete


def test_performance_and_disconnect_tools_decline_existing_vault_before_setup(tmp_path):
    vault = tmp_path / "existing"
    vault.mkdir()
    (vault / ".obsidian").mkdir()
    args = SimpleNamespace(work=tmp_path / "record", local_parent=tmp_path, portable_parent=vault,
                           labels=["2.11.8"], gib=1)
    with pytest.raises(ValueError, match="vault"):
        bench.prepare(args)
    with pytest.raises(ValueError, match="vault"):
        usb.prepare(tmp_path, vault)
    assert not args.work.exists()
    assert set(vault.iterdir()) == {vault / ".obsidian"}
