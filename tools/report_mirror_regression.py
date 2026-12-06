"""Publish anonymous raw samples and comparable latency distributions from isolated mirror trials."""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.benchmark_mirror_regression import DIRECTORIES, FILES, NOTES, SMALL_ATTACHMENTS


def cohort(sample, kind, full_size):
    if full_size:
        return "full_size"
    if kind != "samples":
        return kind
    n = sample["round"]
    for first, last, label in ((11, 20, "baseline_production"), (31, 34, "reporting_controls"),
                               (41, 48, "isolated_changes"), (51, 60, "candidate_production"),
                               (61, 70, "baseline_diagnostics"), (71, 80, "candidate_diagnostics"),
                               (201, 210, "same_device_2.11.7_vs_candidate"),
                               (401, 410, "cold_three_contiguous")):
        if first <= n <= last:
            return label
    return "probe" if sample["diagnostics"] == "probe" else "initial"


def distribution(values):
    values = sorted(values)
    if not values or not all(math.isfinite(v) and v >= 0 for v in values):
        raise ValueError("Invalid latency sample")
    n = len(values)
    return dict(n=n, min_s=min(values), p50_s=statistics.median(values), p95_s=values[math.ceil(n * .95)-1],
                max_s=max(values), mean_s=statistics.mean(values), population_sd_s=statistics.pstdev(values))


def stage_distributions(rows):
    stages = defaultdict(list)
    for row in rows:
        if "preview_s" in row:
            stages["preview"].append(row["preview_s"])
            if "execution_summary" in row:
                stages["following_execution"].append(row["total_s"] - row["preview_s"])
        measured = row.get("metrics", {}).get("seconds", {})
        for name in ("source_scan", "target_scan", "planning", "execute_preflight", "copy_pipeline",
                     "final_barrier", "delete_stage", "post_delete_revalidation", "postwrite_recheck"):
            if name in measured:
                stages[name].append(measured[name])
    return {key: distribution(values) for key, values in stages.items()}


def performance_comparisons(groups):
    """Compare like-for-like ten-round series. Preserve separate median and tail outcomes."""
    pairs = defaultdict(list)
    for group in groups:
        numeric_release = all(part.isdecimal() for part in group["version"].split("."))
        if numeric_release and group["cohort"] in {
                "baseline_production", "baseline_diagnostics", "candidate_production",
                "candidate_diagnostics", "same_device_2.11.7_vs_candidate", "cold_three_contiguous"}:
            key = tuple((k, group[k]) for k in ("cohort", "scenario", "diagnostics", "control", "variant"))
            pairs[key].append(group)
    comparisons = []
    for key, choices in pairs.items():
        # These named series use dotted numeric release labels.
        versions = sorted(choices, key=lambda g: tuple(int(n) for n in g["version"].split(".")))
        for old, new in combinations(versions, 2):
            comparison = dict(key, baseline=old["version"], candidate=new["version"])
            comparison["paired_rounds"] = len(set(old["rounds"]) & set(new["rounds"]))
            comparison["complete"] = old["rounds"] == new["rounds"] and comparison["paired_rounds"] >= 10
            if comparison["complete"]:
                for metric in ("p50_s", "p95_s"):
                    comparison[metric] = dict(baseline=old[metric], candidate=new[metric],
                                              difference=new[metric] - old[metric],
                                              at_or_below_baseline=new[metric] <= old[metric])
            comparisons.append(comparison)
    return comparisons


def export(work, output, full_work=()):
    samples = []
    groups = defaultdict(list)
    directories = (work, *full_work)
    streams = ("samples", "functional", "progress")
    raw = output.with_suffix(".jsonl")
    input_names = ("fixtures.json", *(kind + ".jsonl" for kind in streams))
    inputs = {(directory / name).resolve() for directory in directories for name in input_names}
    if {raw.resolve(), output.resolve()} & inputs:
        raise ValueError("Choose an export name separate from the original trial files")
    for index, directory in enumerate(directories):
        for kind in streams:
            path = directory / (kind + ".jsonl")
            if not path.is_file():
                continue
            for ordinal, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                row = json.loads(line)
                if not row["verified"]:
                    raise ValueError("Unverified trial in sample file")
                # The first no-op runner inspected the plan after execution, which can
                # return and update that same plan. Keep its execution measurement only.
                if row["scenario"] in ("restart0", "warm0") and not row.get("preview_frozen"):
                    row.pop("preview_counts", None)
                    row.pop("preview_summary", None)
                    row["preview_metrics_unavailable"] = True
                row["cohort"] = cohort(row, kind, bool(index))
                stream = "matrix" if index == 0 else f"full_size_{index}"
                row["input_stream"] = stream + "/" + kind
                row["collection_order"] = ordinal
                row.setdefault("control", "normal")
                row.setdefault("variant", "")
                # Reports contain aggregate measurements, never the private fixture bindings,
                # example file digests, exception text, usernames, or absolute paths.
                public = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                if re.search(r"[A-Za-z]:[\\/]|\\\\|ObManage-qa-|AppData|/Users/|/home/", public, flags=re.I):
                    raise ValueError("Private path in a trial: inspect it locally before publishing")
                samples.append((row, public))
                group = tuple((k, row[k]) for k in ("cohort", "version", "scenario", "diagnostics", "control",
                                                     "variant", "mode", "reverse") if k in row)
                groups[group].append(row)

    summary = []
    for key, rows in sorted(groups.items()):
        data = dict(key)
        data.update(distribution([r["total_s"] for r in rows]))
        identifiers = sorted({r["engine_id"] for r in rows if r.get("engine_id")})
        if identifiers:
            data["engine_ids"] = identifiers
        if data["cohort"] in {"baseline_production", "candidate_production", "baseline_diagnostics",
                              "candidate_diagnostics", "same_device_2.11.7_vs_candidate",
                              "cold_three_contiguous", "full_size"}:
            data["stages"] = stage_distributions(rows)
        data["rounds"] = sorted(r["round"] for r in rows)
        if len(data["rounds"]) != len(set(data["rounds"])):
            raise ValueError(f"Duplicated round in cohort {key}")
        summary.append(data)
    samples.sort(key=lambda p: (p[0]["cohort"], p[0]["round"], p[0]["scenario"], p[0]["version"],
                                p[0]["diagnostics"], p[0]["variant"], p[0]["control"],
                                p[0].get("mode", ""), p[0].get("reverse", False)))
    raw.write_text("".join(line + "\n" for _, line in samples), encoding="utf-8", newline="\n")
    sizes = sorted({row["preview_counts"]["source_bytes"] for row, _ in samples
                    if row["scenario"] == "deep" and row.get("preview_counts")})
    metadata = dict(raw=raw.name, sample_count=len(samples), units="seconds",
                    p95="nearest rank", dispersion="population standard deviation",
                    dataset=dict(files_per_endpoint=FILES, directories_per_endpoint=DIRECTORIES,
                                 notes_8192_bytes=NOTES, attachments_4096_bytes=SMALL_ATTACHMENTS,
                                 large_attachments=FILES-NOTES-SMALL_ATTACHMENTS,
                                 deep_verified_bytes_per_endpoint=sizes),
                    warnings=["logical application bytes; physical device traffic not measured",
                              "system cache, antivirus and background load uncontrolled",
                              "nested and concurrent suboperation times are not additive"],
                    groups=summary, comparisons=performance_comparisons(summary))
    output.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(samples)} verified trials, {len(groups)} distributions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("output", type=Path, help="Summary .json path; the adjacent .jsonl contains all raw samples")
    parser.add_argument("--full-work", type=Path, action="append", default=[],
                        help="Additional full-size dataset directory (repeatable)")
    args = parser.parse_args()
    if args.output.suffix != ".json":
        parser.error("output must have a .json suffix")
    export(args.work, args.output, args.full_work)
