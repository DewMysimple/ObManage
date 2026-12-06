"""Prepare one disposable drive-disconnect trial, stop at an I/O boundary, verify after reconnection."""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from obmanage.paths import identity, snapshot, validate_roots, volume_identity
from tools.benchmark_sandbox import test_parent
from tools.mirror_interruption_worker import simulate


POINTS = ("source_read", "stage_write", "stage_readback", "before_publish", "after_publish",
          "delete_barrier", "before_delete", "during_deletes")


def manifest(root):
    files = {}
    for path in root.iterdir():
        if path.resolve(strict=True) != path or snapshot(path)["kind"] != "file":
            raise ValueError("测试目录内出现无法识别的项目，请人工检查。")
        with path.open("rb") as stream:
            files[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return files


def prepare(local_parent, portable_parent, *, reverse=False):
    local_parent, _ = test_parent(local_parent)
    portable_parent, _ = test_parent(portable_parent)
    if os.name != "nt" or not volume_identity(portable_parent).lower().endswith(":exfat"):
        raise ValueError("请在 Windows 上选择专用 exFAT 测试盘。")
    if volume_identity(local_parent) == volume_identity(portable_parent):
        raise ValueError("本机和移动盘应为不同卷。")
    work = Path(tempfile.mkdtemp(dir=local_parent, prefix="ObManage-qa-disconnect-"))
    usb = Path(tempfile.mkdtemp(dir=portable_parent, prefix="ObManage-qa-disconnect-"))
    src, dst = (usb / "source", work / "target") if reverse else (work / "source", usb / "target")
    src.mkdir()
    dst.mkdir()
    context = validate_roots(str(src), str(dst))
    (work / ".interruption-fixture").write_bytes(b"ObManage QA")
    (src / "copy.md").write_bytes(b"N" * (6 * 1024**2 + 7))
    (dst / "copy.md").write_bytes(b"old")
    for i in (1, 2):
        (dst / f"obsolete-{i}.md").write_bytes(b"old extra")
    portable = src if reverse else dst
    binding = dict(portable=str(portable), portable_source=reverse,
                   volumes=[context[k + "_volume"] for k in ("source", "target")],
                   roots=[identity(context[k + "_root"]) for k in ("source", "target")],
                   source_files=manifest(src), target_files=manifest(dst), pair_id=context["pair_id"])
    (work / "trial.json").write_text(json.dumps(binding, indent=2), encoding="utf-8")
    print("本机试验目录", work)
    print("移动盘试验目录", portable)
    return work, portable


def validate(work, binding, portable):
    if not work.name.startswith("ObManage-qa-disconnect-") or not portable.parent.name.startswith("ObManage-qa-disconnect-"):
        raise ValueError("未找到专用测试目录")
    src, dst = (portable, work / "target") if binding.get("portable_source") else (work / "source", portable)
    context = validate_roots(str(src), str(dst))
    for i, side in enumerate(("source", "target")):
        if (context[side + "_volume"] != binding["volumes"][i]
                or list(identity(context[side + "_root"]) or ()) != binding["roots"][i]):
            raise ValueError("卷或目录身份已改变；保留现场。")
    if manifest(src) != binding["source_files"]:
        raise ValueError("来源与独立基线不同；保留现场。")
    return src, dst


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("prepare")
    create.add_argument("local_parent", type=Path)
    create.add_argument("portable_parent", type=Path)
    create.add_argument("--portable-source", action="store_true", help="从移动盘读取，正式目标在本机")
    run = actions.add_parser("run")
    run.add_argument("work", type=Path)
    run.add_argument("point", choices=POINTS)
    inspect = actions.add_parser("inspect")
    inspect.add_argument("work", type=Path)
    inspect.add_argument("--portable", type=Path, help="重连后的同一移动盘测试端点")
    args = parser.parse_args()
    if args.action == "prepare":
        return prepare(args.local_parent, args.portable_parent, reverse=args.portable_source)
    work = args.work.resolve(strict=True)
    binding = json.loads((work / "trial.json").read_text(encoding="utf-8"))
    portable = (getattr(args, "portable", None) or Path(binding["portable"])).resolve(strict=True)
    src, dst = validate(work, binding, portable)
    observation = work / "observation.json"
    if args.action == "run":
        if observation.exists() or (work / "state").exists() or manifest(dst) != binding["target_files"]:
            raise ValueError("每个故障点需要从新生成且与基线一致的目录开始。")
        observation.write_text(json.dumps(dict(point=args.point)), encoding="utf-8")
        result = simulate(work, args.point, "physical", "mirror", portable=dst, source=src)
        observation.write_text(json.dumps(dict(point=args.point, status=result.status,
                                               copied=result.copied_files, deleted=result.deleted_files)), encoding="utf-8")
        return
    trial = json.loads(observation.read_text(encoding="utf-8"))
    actual = manifest(dst)
    before = binding["target_files"]
    point = trial["point"]
    after_publish = point in ("after_publish", "delete_barrier", "before_delete", "during_deletes")
    expected_copy = binding["source_files"]["copy.md"] if after_publish else before["copy.md"]
    extras_ok = actual.get("obsolete-2.md") == before["obsolete-2.md"] and (
        actual.get("obsolete-1.md") == before["obsolete-1.md"]
        or point == "during_deletes" and "obsolete-1.md" not in actual)
    unknown = set(actual) - before.keys()
    expected = (actual.get("copy.md") == expected_copy and extras_ok
                and all(n.startswith(".obmanage-") and n.endswith(".tmp") for n in unknown))
    with closing(sqlite3.connect((work / "state" / "baselines.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        owned = db.execute("SELECT COUNT(*) FROM owned_temps WHERE pair_id=?", (binding["pair_id"],)).fetchone()[0]
        claims = [row[0] for row in db.execute(
            "SELECT digest FROM baselines WHERE relative_path='copy.md' AND pair_id=?", (binding["pair_id"],))]
    claims_ok = all(digest == actual.get("copy.md") == binding["source_files"]["copy.md"] for digest in claims)
    print(json.dumps(dict(point=point, task=trial.get("status", "interrupted"), matches_baseline=expected,
                          sqlite=integrity, valid_claims=claims_ok, registered=owned,
                          temporary_files_to_inspect=len(unknown))))
    if not expected or not claims_ok or integrity != "ok" or trial.get("status") == "success":
        raise SystemExit("核对未通过，请保留现场。")


if __name__ == "__main__":
    main()
