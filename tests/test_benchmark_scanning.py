from pathlib import Path
import os
import subprocess
import json
import sys

import pytest

from obmanage.models import SyncError
from obmanage.scanning.metrics import latency_summary
from tools.benchmark_sandbox import MARKER, sandbox, test_parent as validate_parent
from tools.benchmark_scanning import write_report
from tools.benchmark_turbo_scan import BASELINE as TURBO_BASELINE, FILE_BYTES, fixture_shape, make_fixture


def test_benchmark_creates_exclusive_child_without_touching_parent_contents(tmp_path):
    sentinel = tmp_path / "existing.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with sandbox(tmp_path) as outer, sandbox(tmp_path) as inner:
        assert outer != inner and outer.parent == inner.parent == tmp_path.resolve()
        assert (outer / MARKER).read_bytes() != (inner / MARKER).read_bytes()
        (outer / "vault" / ".obsidian").mkdir(parents=True)
        (inner / "file").touch()
    assert list(tmp_path.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("marker", (".obsidian", ".trash", ".obmanage-deploy-fake", MARKER))
def test_benchmark_rejects_vaults_and_dangerous_ancestors(tmp_path, marker):
    blocked = tmp_path / "blocked"
    candidate = blocked / "child"
    candidate.mkdir(parents=True)
    if marker in (".obsidian", MARKER):
        (blocked / marker).touch()
        path = candidate
    else:
        path = candidate / marker / "descendant"
        path.mkdir(parents=True)
    with pytest.raises(ValueError):
        with sandbox(path):
            pytest.fail("unsafe parent accepted")
    with pytest.raises(ValueError):
        validate_parent(Path(tmp_path.anchor))


def link_directory(link, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_benchmark_refuses_junction_parent_and_cleanup_keeps_link_target(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    untouched = target / "keep"
    untouched.write_bytes(b"other data")
    junction = tmp_path / "link"
    link_directory(junction, target)
    with pytest.raises(SyncError):
        validate_parent(junction)
    with sandbox(tmp_path) as child:
        link_directory(child / "inserted", target)
    assert untouched.read_bytes() == b"other data"


@pytest.mark.parametrize("change", ("missing_marker", "wrong_marker", "replacement_marker",
                                    "replace_child", "replace_parent", "junction"))
def test_cleanup_refuses_changed_identity_or_marker(tmp_path, change):
    parent = tmp_path / "parent"
    parent.mkdir()
    moved = tmp_path / "moved"
    outside = tmp_path / "outside"
    outside.mkdir()
    untouched = outside / "keep"
    untouched.touch()
    with pytest.raises(RuntimeError, match="cleanup stopped"):
        with sandbox(parent) as child:
            marker = child / MARKER
            if change == "missing_marker":
                marker.unlink()
            elif change == "wrong_marker":
                marker.write_bytes(b"other run")
            elif change == "replacement_marker":
                content = marker.read_bytes()
                marker.rename(child / "old-marker")
                marker.write_bytes(content)
            elif change == "replace_parent":
                parent.rename(moved)
                parent.mkdir()
                child.mkdir()
            else:
                child.rename(moved)
                if change == "junction":
                    link_directory(child, outside)
                else:
                    child.mkdir()
                    (child / MARKER).write_bytes((moved / MARKER).read_bytes())
    assert child.exists() and untouched.exists()


def test_report_writes_only_new_files_outside_vaults(tmp_path):
    path = tmp_path / "reports" / "new.json"
    write_report(path, {"rows": 1})
    expected = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_report(path, {"rows": 2})
    assert path.read_bytes() == expected
    (tmp_path / "vault" / ".obsidian").mkdir(parents=True)
    with pytest.raises(ValueError):
        write_report(tmp_path / "vault" / "new.json", {})


def test_explicit_test_parent_runs_real_fixture_and_keeps_existing_files(tmp_path):
    test_volume = tmp_path / "dedicated"
    test_volume.mkdir()
    sentinel = test_volume / "existing"
    sentinel.write_bytes(b"preserve")
    output = tmp_path / "results.json"
    command = [sys.executable, "tools/benchmark_scanning.py", "--test-parent", str(test_volume),
               "--vaults", "2", "--files", "3", "--repeats", "1", "--scenarios",
               "first", "statistics_utf8", "cancel", "--output", str(output)]
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["environment"]["statistics_side"] == "portable"
    assert report["environment"]["portable_location"] == "explicit_test_parent"
    assert len(report["samples"]) == 6
    for sample in report["samples"]:
        if sample["scenario"] == "statistics_utf8":
            data = report["dataset"]
            assert sample["counts"]["observed_markdown_bytes"] == (
                data["active_markdown_files"] * data["active_markdown_bytes_per_file"])
    assert str(tmp_path) not in output.read_text(encoding="utf-8")
    assert list(test_volume.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"preserve"


def test_latency_summary_uses_median_and_observed_nearest_rank():
    assert latency_summary(reversed(range(1, 11))) == {"n": 10, "p50": 5.5, "p95": 10}
    assert latency_summary(range(1, 21)) == {"n": 20, "p50": 10.5, "p95": 19}
    assert latency_summary([0]) == {"n": 1, "p50": 0, "p95": 0}
    for invalid in ([], [-1], [float("nan")], [float("inf")]):
        with pytest.raises(ValueError):
            latency_summary(invalid)


@pytest.mark.parametrize("count", [4, 201, 400])
def test_matrix_fixture_has_exact_shape_on_each_endpoint(tmp_path, count):
    source, target = tmp_path / "a", tmp_path / "b"
    dataset = fixture_shape(count)
    make_fixture(source, target, count)
    for root in (source, target):
        entries = list(root.rglob("*"))
        files = [path for path in entries if path.is_file()]
        assert dataset == {"files": len(files), "directories": len(entries) - len(files),
                           "bytes": sum(path.stat().st_size for path in files)}
        assert len(files) == count and dataset["bytes"] == count * FILE_BYTES
    assert all(path.read_bytes() == (target / path.relative_to(source)).read_bytes()
               for path in source.rglob("*.md"))


def test_mirror_matrix_separates_processes_counts_and_timings(tmp_path):
    output = tmp_path / "mirror.json"
    target_parent = tmp_path / "private-parent"
    target_parent.mkdir()
    sentinel = target_parent / "private-file"
    sentinel.write_bytes(b"keep")
    subprocess.run([sys.executable, "tools/benchmark_turbo_scan.py", "--files", "9", "--repeats", "1",
                    "--output", str(output), "--target-parent", str(target_parent)], check=True, timeout=60)
    raw = output.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert report["engine_commit"] == TURBO_BASELINE
    assert report["dataset_per_endpoint"] == {"files": 9, "directories": 12, "bytes": 9 * FILE_BYTES}
    assert len(report["timing"]) == len(report["diagnostics"]) == 1
    measured, counted = report["timing"][0], report["diagnostics"][0]
    assert measured.keys() == counted.keys() == report["summary_ms"].keys() == {
        "first", "warm", "single_same_mtime", "batch", "rename", "delete", "deep", "cold_start"}
    assert "private-" not in raw and "note-000000" not in raw
    assert list(target_parent.iterdir()) == [sentinel] and sentinel.read_bytes() == b"keep"
    for label, row in measured.items():
        diagnostic = counted[label]
        assert row["actions"] == diagnostic["actions"] and diagnostic["diagnostics"]["status"] == "success"
        assert "diagnostics" not in row and "scan_ms" not in diagnostic
        assert report["summary_ms"][label] == {"n": 1, "p50": row["scan_ms"], "p95": row["scan_ms"]}
    assert measured["single_same_mtime"]["actions"] == {"update": 1, "skip": 8}
    assert measured["batch"]["actions"] == {"update": 9}
    assert measured["rename"]["actions"] == {"add": 1, "delete": 1, "skip": 8}
    assert measured["delete"]["actions"] == {"delete": 1, "skip": 8}
    assert measured["cold_start"]["process_to_preview_ms"] >= measured["cold_start"]["scan_ms"]
    deep = counted["deep"]["diagnostics"]
    for endpoint in ("source", "target"):
        assert deep["scopes"][endpoint + "_sha256"]["hash_bytes"] == 9 * FILE_BYTES
        assert deep["scopes"][endpoint + "_scan"]["directory_enumerations"] == 13


@pytest.mark.skipif(os.name != "nt", reason="initial-copy tool binds the Windows system scratch volume")
def test_initial_copy_timings_and_diagnostics_have_independent_targets(tmp_path):
    output = tmp_path / "copy.json"
    target = tmp_path / "dedicated"
    target.mkdir()
    subprocess.run([sys.executable, "tools/benchmark_initial_sync.py", "--files", "4", "--rounds", "1",
                    "--baseline-ref", TURBO_BASELINE, "--target-parent", str(target), "--output", str(output)],
                   check=True, timeout=60)
    assert list(target.iterdir()) == []
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["baseline"] == TURBO_BASELINE
    for label in ("reference", "current", "current_counted", "create_only_counted"):
        row, = report["samples"][label]
        assert row["audit"]["verified"] and row["audit"]["sha256_files"] == report["work"]["files"]
        if label in report["timing_seconds"]:
            assert row["execution"] is None and row["rescans"]["deep"]["counts"] is None
            assert report["timing_seconds"][label]["execute_seconds"]["p50"] == row["execute_seconds"]
        else:
            assert row["preview"]["counts"]["directory_enumerations"] > 0
            assert row["execution"]["counts"]["sqlite_commits"] > 0
