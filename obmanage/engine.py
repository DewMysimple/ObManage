"""Incremental, one-way mirror engine; deliberately independent of Qt.

The preview carries a snapshot that is revalidated before execution. Only fully
verified copies establish baselines. Deletion starts only after all copies have
succeeded and the complete source inventory has been revalidated.
"""
from __future__ import annotations

from .scanning.io import scandir
from . import sync_progress
from .scanning.metrics import count, measured, phase, scan_task

import hashlib
import heapq
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
import weakref
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, TimeoutError, wait
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import batched, chain, islice
from pathlib import Path
from typing import Callable, Mapping

from .copying import copy_stream_and_hash
from .content_evidence import FileEvidence, file_version, open_reviewed_file, preview_version_hint
from .reading import ReadScope, hash_stream
from .file_types import is_video_filename
from .models import EvidenceKind, PlanItem, Progress, SyncCancelled, SyncError, SyncPlan, SyncResult, SyncStage, format_bytes
from .paths import (assert_plain_chain, canonical, checked_child, checked_child_snapshot,
                    discard_stage_handle, discard_windows_stage, hold_windows_directory, identity, native, open_windows_stage,
                    publish_windows_stage, revalidate_roots, set_windows_stage_times, snapshot,
                    validate_roots, validate_state_separation)
from .store import BaselineStore
from .source_recheck import SourceRecheck, FileContentLeases, MirrorContentCache
from .settings_recheck import (FileChanged, SettingsRecheck, is_live_setting, replaced_setting,
                               same_object, sharing_violation)
from .vault_scope import VaultLayout, path_key

HASH_PROGRESS_INTERVAL = 0.08
# Bound the extra work spent checking already-matching history in an interactive
# preview. New paths, changed snapshots and broken leases always get a full read.
_HISTORY_READ_FILES = 512
_HISTORY_READ_BYTES = 8 * 1024 * 1024
_SMALL_ATTACHMENT = 64 * 1024
_NOTE_SUFFIXES = (".md", ".markdown", ".txt", ".canvas", ".base", ".json")
_BASELINE_REASON = ("两端快照匹配上次校验记录，本轮保留原文件。关闭程序期间若改写后还原了大小和修改时间，"
                    "可用完整内容校验检查正文。")
ProgressCallback = Callable[[Progress], None] | None
_WINDOWS_ACCESS_DENIED = 5
_WINDOWS_ALREADY_EXISTS = 183
_WINDOWS_READONLY = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
_WINDOWS_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_WINDOWS_DELETE_READONLY_ERRORS = frozenset((_WINDOWS_ACCESS_DENIED,))
_WINDOWS_REPLACE_READONLY_ERRORS = frozenset(
    (_WINDOWS_ACCESS_DENIED, _WINDOWS_ALREADY_EXISTS)
)
_RESERVED_DIRECTORY_PREFIXES = (".obmanage-deploy-",)
_ENGINE_TASK_LOCK = threading.Lock()
_COMPARISON_BYTES = ContextVar("mirror_comparison_bytes", default=None)
SYNC_MODE_MIRROR = "mirror"
SYNC_MODE_NO_VIDEO = "no_video"
_SYNC_MODES = frozenset((SYNC_MODE_MIRROR, SYNC_MODE_NO_VIDEO))


@dataclass
class _MirrorAgreement:
    """Evidence for a new realtime binding, held only for its initial mirror."""

    digests: dict[str, str] = field(default_factory=dict)
    inventories: tuple[dict[str, dict], dict[str, dict]] | None = None


@dataclass
class _PendingCopy:
    """One registered target temp whose source write may run in the pipeline."""

    item: PlanItem
    expected: dict
    target_expected: dict | None
    plan: SyncPlan
    cleanup_root: dict
    cleanup_parent: tuple
    source_path: str
    target_path: str
    temp_path: str
    temp_identity: tuple | None
    temp_fd: int | None
    future: Future | None = None
    written_bytes: int = 0
    copied: int = 0
    digest: str = ""
    source_atime_ns: int = 0
    temp_state: dict | None = None
    create_only: bool = False


def _cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise SyncCancelled("已取消。已经完成的文件和校验记录会保留。")


def _emit(callback: ProgressCallback, phase: str, **kwargs) -> None:
    if callback is not None:
        callback(Progress(phase, **kwargs))


def _key(relative: str) -> str:
    return os.path.normcase(relative)


def _stage_name(path):
    name = os.path.basename(path).casefold()
    return name.startswith(".obmanage-") and name.endswith(".tmp")


def _unverified_stage(plan, relative, size):
    reason = "暂存文件的登记、身份或正文无法核实，请移出仓库并人工检查"
    plan.errors.append(f"{relative}：{reason}")
    return PlanItem("error", relative, size, reason)


def _stage_location(plan, path, *, root=None, parent=None):
    context = plan.context
    if root is None:
        root = identity(snapshot(plan.target))
        parent = identity(snapshot(os.path.dirname(canonical(path))))
    roots = (identity(context["source_root"]), root, parent)
    if any(not obj or obj[0] != "dir" or not obj[2] for obj in roots):
        return None
    return [context["source_volume"], context["target_volume"], *(list(obj) for obj in roots)]


def _stage_expectation(plan, path, size, digest, **bound):
    location = _stage_location(plan, path, **bound)
    if location and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
        return dict(location=location, size=size, digest=digest)
    return None


def _stage_bound(plan, path, state, record):
    if record is None or state is None or state["kind"] != "file" or not state["inode"]:
        return False
    ident, check = record
    return (identity(state) == ident and isinstance(check, dict) and isinstance(check.get("digest"), str)
            and check.get("size") == state["size"]
            and check.get("location") is not None and check["location"] == _stage_location(plan, path))


def _stage_matches(plan, path, state, digest, record):
    return _stage_bound(plan, path, state, record) and digest == record[1]["digest"]


@contextmanager
def _hold_copy_location(plan, root, parent_path, parent):
    """Authorize this write against the reviewed directory objects, including on a remount."""
    directories = [(plan.target, identity(root))]
    if os.path.normcase(canonical(parent_path)) != os.path.normcase(canonical(plan.target)):
        directories.append((parent_path, parent))
    with ExitStack() as pins:
        for path, expected in directories:
            if not expected or expected[0] != "dir" or not expected[2]:
                raise SyncError(f"目标目录身份无法核实，请重新分析差异：{path}")
            if os.name == "nt":
                pins.enter_context(hold_windows_directory(path, expected))
            elif identity(snapshot(path)) != expected:
                raise SyncError(f"目标目录已被替换，请重新分析差异：{path}")
        assert_plain_chain(parent_path)
        yield


def _preview_stages(plan, store):
    """Retire only an absent, location-bound temp claim. Never infer whether its copy succeeded."""
    records = {}
    for raw, ident, check in store.stage_records(plan.pair_id):
        path = canonical(raw)
        if not _stage_name(path):
            continue
        try:
            relative = os.path.relpath(path, plan.target).replace("\\", "/")
        except ValueError:
            continue
        if relative.startswith("../") or relative == "..":
            continue
        records[_key(path)] = (ident, check)
        if (_key(relative) not in plan.context["target_names"] and isinstance(check, dict)
                and check.get("location") is not None and check["location"] == _stage_location(plan, path)):
            revalidate_roots(plan.context)
            if checked_child_snapshot(plan.target, relative)[1] is None:
                store.forget_absent_temp(plan.pair_id, raw, ident)
    return records


def _matching_baselines(records, source_by_key, target_by_key, source_digests, target_digests):
    matched, stale_paths = {}, []
    for path, (source, target, digest) in records.items():
        key = _key(path)
        source_matches = source == source_by_key.get(key)
        target_matches = target == target_by_key.get(key)
        for matches, state, digests in ((source_matches, source, source_digests),
                                      (target_matches, target, target_digests)):
            if matches and state.get("content_version") is not None:
                if digests.setdefault(key, digest) != digest:
                    digests[key] = None  # Conflicting records require a byte read.
        if source_matches and target_matches:
            matched[key] = digest
        else:
            stale_paths.append(path)
    # Retiring one spelling also retires all case-only aliases in the store.
    for path in stale_paths:
        matched.pop(_key(path), None)
    return matched, stale_paths


@dataclass
class _PreviewHistory:
    portable: str
    ntfs: str
    # Stored NTFS version and last common hash. Neither endpoint is certified by this table.
    files: dict[str, FileEvidence]
    # These exact handles protect the interval starting at this preview. They
    # cannot prove what happened on exFAT while the application was closed.
    guards: dict = field(default_factory=dict)

    def observe_attachments(self, plan, cancel):
        """Protect untouched files through the manual plan without claiming their bytes."""
        observer = plan.context.get("content_observers", {}).get(self.portable)
        if observer is None or observer.issuer is None:
            return
        names = (name for name in self.files if not name.lower().endswith(_NOTE_SUFFIXES))
        watched = 0
        for batch in batched(names, 64):
            _cancelled(cancel)
            observer.watch_files(getattr(plan, self.portable), (n for n in batch if n not in observer.leases),
                                 metadata_guard=True)
            for name in batch:
                if observer.intact(name):
                    self.guards[name] = observer.leases[name]
            watched += len(batch)
            sync_progress.checkpoint(batch[-1], watched, 0, "建立附件跟踪")

    def retained(self, name):
        lease = self.guards.get(name)
        return lease is not None and lease.intact

    def expected(self, side, name):
        proof = self.files.get(name)
        return FileEvidence(None, proof.digest) if proof is not None and side == self.portable else proof

    def uses_baseline(self, plan, name):
        key = _key(name)
        expected = self.files[name].digest
        strong = plan.context[self.ntfs + "_proofs"].get(key)
        weak = plan.context[self.portable + "_proofs"].get(key)
        if strong is not None and strong.digest == expected:
            if weak is not None and weak.digest == expected:
                return False
            if weak is None and self.retained(name):
                return True
        raise SyncError(f"文件仍待复核，请重新预览：{name}")

    def mark_checked(self, plan):
        rows = []
        for item in plan.items:
            if item.action in ("verify", "baseline"):
                if not self.uses_baseline(plan, item.relative_path):
                    item = replace(item, action="skip", reason="本轮已核实两端内容一致")
                _describe_evidence(item, plan)
            rows.append(item)
        plan.items = rows


def _preview_history(plan, forward, reverse, cancel):
    """Last verified equality is a read-only hint until the exFAT bytes are checked."""
    context = plan.context
    for weak, strong in (("source", "target"), ("target", "source")):
        if (context[weak + "_volume"].lower().endswith(":exfat")
                and context[strong + "_volume"].lower().endswith(":ntfs")):
            break
    else:
        return None
    from_portable, from_ntfs = (forward, reverse) if weak == "source" else (reverse, forward)
    observer = context.get("content_observers", {}).get(weak)
    entries = context[weak + "_entries"]
    strong_entries = context[strong + "_entries"]
    other_spellings = {_key(n) for rows in (forward, reverse) for n in rows if n not in entries or n not in strong_entries}
    history = {}
    inexpensive = []
    for name, state in entries.items():
        _cancelled(cancel)
        if state["kind"] != "file" or not state["inode"] or is_live_setting(name, plan.vaults):
            continue
        # Read a known break normally. An intact guard with no byte evidence
        # may still protect the next manual preview's unchanged attachment.
        if observer is not None and name in observer.leases and (not observer.intact(name) or name in observer.digests):
            continue
        strong_state = strong_entries.get(name)
        if strong_state is None or strong_state["kind"] != "file" or _key(name) in other_spellings:
            continue
        # A conflicting or older same-spelling record goes through normal comparison.
        direct, back = from_portable.get(name), from_ntfs.get(name)
        if back is not None:
            oriented = back[1], back[0], back[2]
            if direct is not None and direct != oriented:
                continue
            direct = oriented
        if direct is None:
            continue
        stored_portable, stored_ntfs, digest = direct
        version = stored_ntfs.get("content_version")
        if (version is None or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or stored_ntfs != dict(strong_state, content_version=version)
                or stored_portable != dict(state, content_version=None)):
            continue
        history[name] = FileEvidence(version, digest)
        note = name.lower().endswith(_NOTE_SUFFIXES)
        if state["size"] < _SMALL_ATTACHMENT or note and state["size"] <= _HISTORY_READ_BYTES:
            inexpensive.append((not note, -state["mtime_ns"], name))
    # Prefer recent notes within this budget. Timestamps only order optional
    # reads; they never establish equality or choose a synchronization direction.
    remaining = _HISTORY_READ_BYTES
    for _, _, name in heapq.nsmallest(_HISTORY_READ_FILES, inexpensive):
        size = entries[name]["size"]
        if size <= remaining:
            del history[name]
            remaining -= size
    return _PreviewHistory(weak, strong, history) if history else None


def _require_manifest(expected: Mapping[str, Mapping], current: Mapping[str, Mapping], *,
                      root: str, side: str, message: str) -> None:
    """Explain the exact failed snapshot comparison without rereading or relaxing it."""
    if current == expected:
        return
    changed = sorted(path for path in expected.keys() | current.keys()
                     if expected.get(path) != current.get(path))
    labels = {"kind": "类型", "size": "大小（字节）", "mtime_ns": "修改时间（纳秒）",
              "ctime_ns": "ctime（纳秒）", "inode": "文件标识", "device": "设备标识"}
    details = []
    for path in changed[:8]:
        old, new = expected.get(path), current.get(path)
        if old is None:
            reason = "新增"
        elif new is None:
            reason = "消失或改名"
        else:
            reason = "；".join(
                f"{labels.get(field, field)} {old.get(field)} → {new.get(field)}"
                for field in sorted(old.keys() | new.keys()) if old.get(field) != new.get(field))
        # Quote control characters so filenames cannot forge extra log records.
        details.append(f"{json.dumps(path, ensure_ascii=False)}：{reason}")
    omitted = f"；另有 {len(changed) - 8} 项未列出" if len(changed) > 8 else ""
    raise SyncError(
        f"{message} {side}根目录 {json.dumps(root, ensure_ascii=False)}；"
        f"检测到 {len(changed)} 项快照变化：" + " | ".join(details) + omitted
        + "。这是路径或元数据变化，不代表已确认正文变化。请重新预览列出的项目。")


def _parallel_versions(plan, side, entries, cancel, *, reviewed=False, query=None):
    """Overlap independent NTFS metadata opens on large trees with bounded outstanding work."""
    volume = plan.context[side + "_volume"]
    if os.name != "nt" or len(entries) < 256 or not volume.lower().endswith(":ntfs"):
        return {}
    if query is None:
        query = file_version
    scope = plan.context.get("vault_scope")
    proofs = plan.context.get(side + "_proofs", {})
    observer = plan.context.get("content_observers", {}).get(side)
    history = plan.context.get("preview_history")
    root = getattr(plan, side)

    def eligible(name, state):
        if state["kind"] != "file":
            return False
        if not reviewed:
            return True
        proof = proofs.get(_key(name))
        if proof is None and history is not None:
            proof = history.expected(side, name)
        return (proof is not None and proof.version is not None and (scope is None or scope.owns(name))
                and (observer is None or observer.digest(name, state) != proof.digest))

    def observe(batch):
        seen = []
        for name, state in batch:
            _cancelled(cancel)
            seen.append((name, query(os.path.join(root, name), state, volume)))
        return seen

    files = ((name, state) for name, state in entries.items() if eligible(name, state))
    def submit_batches():
        for batch in batched(files, 32):
            yield copy_context(), batch

    versions = {}
    with ThreadPoolExecutor(8, thread_name_prefix="obmanage-versions") as pool:
        for rows in pool.map(lambda job: job[0].run(observe, job[1]), submit_batches(), buffersize=8):
            versions.update(rows)
            sync_progress.checkpoint(rows[-1][0], len(versions), 0, "查询文件版本")
    return versions


def _check_file_content(plan, side, name, state, cancel, *, force=False, inventory_only=False,
                        observed_versions=None, freshly_read=False):
    proofs = plan.context.get(side + "_proofs")
    if proofs is None or state["kind"] != "file":
        return
    scope = plan.context.get("vault_scope")
    if scope is not None and not scope.owns(name):
        return
    settings = plan.context.get("settings_recheck")
    if settings and name in settings.pending:
        return
    key = _key(name)
    proof = proofs.get(key)
    if proof is None:
        history = plan.context.get("preview_history")
        expected = history.expected(side, name) if history is not None else None
        if expected is not None:
            if not force and side == history.portable and history.retained(name):
                count("retained_checks")
                return EvidenceKind.RETAINED  # Outside the writes. Never promote this historical digest.
            # Only a live lease, strict NTFS version or fresh hash can promote history.
            proof = expected
        elif inventory_only and plan.errors:
            return  # A localized type conflict is already present in the read-only preview.
        else:
            raise SyncError(f"缺少文件内容校验记录，请重新预览：{name}")
    path = os.path.join(getattr(plan, side), name)
    observer = plan.context.get("content_observers", {}).get(side)
    if not force:
        watched = observer.evidence(name, state) if observer is not None else None
        if watched is not None and watched.digest == proof.digest:
            count("live_content_hits")
            count("digest_matches" if freshly_read else "watch_hits")
            proofs[key] = watched.observed(EvidenceKind.HASHED if freshly_read else EvidenceKind.WATCH)
            return proofs[key].kind
        if proof.version is not None:
            grant = None
            if observed_versions is not None and name in observed_versions:
                version = observed_versions[name]
            else:
                grant = observer.leases.get(name) if observer is not None else None
                version = file_version(path, state, plan.context[side + "_volume"])
            if version == proof.version:
                count("version_hits")
                proofs[key] = proof.observed(EvidenceKind.VERSION)
                if grant is not None:
                    observer.remember(name, state, proof.digest, grant, version)
                return EvidenceKind.VERSION
    path = checked_child(getattr(plan, side), name)
    endpoint = "来源" if side == "source" else "目标"
    callback = plan.context.get("verification_progress")
    def report(event):
        _emit(callback, "recheck", message=f"正在复核{endpoint}文件内容", relative_path=name,
              completed_bytes=event.completed_bytes, total_bytes=event.total_bytes)
    try:
        grant = observer.watch_file(name, path) if observer is not None else None
        digest = _hash_side(side, path, state, cancel, report if callback else None, name)
        if observer is not None:
            observer.remember(name, state, digest, grant)
        if digest == proof.digest:
            count("digest_matches")
            proofs[key] = FileEvidence(None, digest, EvidenceKind.HASHED)
            return EvidenceKind.HASHED
    except (FileChanged, OSError) as exc:
        if (not settings or not settings.allow_pending or name not in settings.digests
                or isinstance(exc, OSError) and not sharing_violation(exc, [path])):
            raise
        settings.pending[name] = "配置在复核期间被占用或改变"
        return EvidenceKind.READ_ERROR
    if settings and settings.allow_pending and name in settings.digests:
        settings.pending[name] = f"{endpoint}内容与预览不同"
        return EvidenceKind.MISMATCH
    error = FileChanged(path, f"{endpoint}文件内容与预览不同，请重新分析差异：{name}")
    error.evidence_kind, error.side = EvidenceKind.MISMATCH, side
    count("digest_mismatches")
    raise error


def _history_stamps(plan, side, entries, history, observer, cancel):
    """One strict observation can serve both phases only under its original live grant."""
    root, volume = getattr(plan, side), plan.context[side + "_volume"]
    grants = {}
    if observer is not None and observer.issuer is not None and observer.journal is not None:
        for batch in batched(entries, 64):
            _cancelled(cancel)
            observer.watch_files(root, batch, metadata_guard=True)
            for name in batch:
                grant = observer.leases.get(name)
                if grant is not None:
                    grants[name] = grant
            sync_progress.checkpoint(batch[-1], len(grants), len(entries), "建立版本跟踪")
    guarded = {n: entries[n] for n in grants}
    pending = {n: s for n, s in entries.items() if n not in grants}
    versions = {}
    for group, query, strict in ((guarded, file_version, True), (pending, preview_version_hint, False)):
        batch_versions = _parallel_versions(plan, side, group, cancel, query=query) if group else {}
        for name, state in group.items():
            _cancelled(cancel)
            version = (batch_versions[name] if name in batch_versions else
                       query(os.path.join(root, name), state, volume))
            if strict:
                if version is None:
                    pending[name] = state  # Only a provisional hint can remain in this preview.
                    continue
                proof = history.files[name]
                if version == proof.version and observer.remember(name, state, proof.digest, grants[name], version):
                    plan.context[side + "_proofs"][_key(name)] = proof.observed(EvidenceKind.VERSION)
                    count("version_hits")
            versions[name] = version
    return versions


def _check_inventory(plan, side, expected, observed, cancel, message, *, inventory_only=False):
    sync_progress.begin(sync_progress.section(SyncStage.CONTENT), side, "核对文件证据")
    settings = plan.context.get("settings_recheck")
    checked_settings = set()
    if observed != expected and settings is not None:
        for name, current in observed.items():
            before = expected.get(name)
            if before != current and settings.accepts(side, name, before, current, cancel, partial(_hash_side, side)):
                expected[name] = current
                # The exFAT observer may have supplied just the dirty part of the source.
                plan.context[side + "_entries"][name] = current
                checked_settings.add(name)
    _require_manifest(expected, observed, root=getattr(plan, side),
                      side="源端" if side == "source" else "目标端", message=message)
    history = plan.context.get("preview_history")
    observer = plan.context.get("content_observers", {}).get(side)
    if observer is not None:
        observer.refresh_generation(getattr(plan, side), plan.context[side + "_volume"])
    scope = plan.context.get("vault_scope")
    if history is not None and side == history.ntfs and observer is not None and not observer.cache.disabled:
        # Paths that had only a metadata hint still require a strict observation.
        proofs = plan.context[side + "_proofs"]
        names = (name for name in observed if name in history.files and _key(name) not in proofs
                 and (scope is None or scope.owns(name)))
        for batch in batched(names, 64):
            _cancelled(cancel)
            observer.watch_files(getattr(plan, side), batch, metadata_guard=bool(history.guards))
            sync_progress.checkpoint(batch[-1], 0, 0, "建立文件跟踪")
    versions = _parallel_versions(plan, side, observed, cancel, reviewed=True)
    with ExitStack() as resources:
        read_ahead = None
        if history is not None and side == history.portable and observer is not None and not observer.cache.disabled:
            proofs = plan.context[side + "_proofs"]
            candidates = [(name, state) for name, state in observed.items()
                          if name in history.files and _key(name) not in proofs and not history.retained(name)
                          and (scope is None or scope.owns(name))]
            if len(candidates) >= 64:
                read_ahead = _ContentReadAhead(plan, side, candidates, observer, cancel)
                resources.callback(read_ahead.close)
                read_ahead.fill()
        for index, (name, state) in enumerate(observed.items(), 1):
            _cancelled(cancel)
            fresh = (read_ahead.take(name, state, plan.context.get("verification_progress"))
                     if read_ahead is not None else None)
            kind = None
            if name not in checked_settings:
                kind = _check_file_content(plan, side, name, state, cancel, inventory_only=inventory_only,
                                           observed_versions=versions, freshly_read=fresh is not None)
            sync_progress.checkpoint(name, index, len(observed), "核对文件证据", kind)


def _verify_reviewed_target(plan, name, path, state, cancel):
    if state is None or "target_proofs" not in plan.context:
        return
    settings = plan.context.get("settings_recheck")
    if settings and name in settings.digests:
        settings.verify_target_content(name, path, state, cancel, _hash_file)
    else:
        _check_file_content(plan, "target", name, state, cancel, force=True)
    _require_state(path, state, "操作前目标文件已改变")
    _cancelled(cancel)


def _settings_execution_plan(plan, *, allow_pending, check_settings=True):
    context = dict(plan.context)
    if "target_proofs" in context:
        context["target_proofs"] = context["target_proofs"].copy()
    working = replace(plan, context=context)
    if check_settings and "settings_digests" in context and plan.vaults.roots:
        for key in ("source_entries", "target_entries"):
            context[key] = context[key].copy()
        context["settings_recheck"] = SettingsRecheck(working, allow_pending=allow_pending)
    return working


def _forget_pending(store, plan, names):
    if names:
        store.invalidate([(pid, name) for pid in (plan.pair_id, plan.context["reverse_pair_id"])
                          for name in names])


@measured("inventory")
def _scan(root: str, cancel: threading.Event | None, progress: ProgressCallback, *,
          mode: str = SYNC_MODE_MIRROR, capture=None) -> tuple[dict[str, dict], dict[str, dict]]:
    if mode not in _SYNC_MODES:
        raise SyncError("同步模式无效。")
    _cancelled(cancel)
    entries: dict[str, dict] = {}
    excluded: dict[str, dict] = {}
    seen: set[str] = set()
    audit = sync_progress.ACTIVE.get()
    count_audit_bytes = audit and audit.deep and audit.stage in (SyncStage.SCAN_SOURCE, SyncStage.SCAN_TARGET)
    audit_bytes = 0
    audit_files = 0
    next_update = time.monotonic() + HASH_PROGRESS_INTERVAL
    stack = [(root, "")]
    while stack:
        _cancelled(cancel)
        folder, prefix = stack.pop()
        folder_state = assert_plain_chain(folder, attributes_only_ancestors=True)
        if folder_state is None and not prefix:
            return {}, {}
        watch_files = capture is not None and capture.watch_directory(prefix.rstrip("/"), folder)
        try:
            with scandir(native(folder)) as iterator:
                for entry in iterator:
                    _cancelled(cancel)
                    relative = prefix + entry.name
                    if watch_files:
                        capture.watch_file(relative, entry.path)
                    state = snapshot(entry.path)
                    if state is None:
                        raise SyncError(f"扫描时文件消失，请重新分析：{relative}")
                    if state["kind"] not in ("file", "dir"):
                        raise SyncError(f"不支持链接、重解析点或特殊文件：{relative}")
                    if state["kind"] == "dir" and any(
                        entry.name.casefold().startswith(prefix.casefold())
                        for prefix in _RESERVED_DIRECTORY_PREFIXES
                    ):
                        # Deployment staging/backup/rollback trees are recovery
                        # data owned by ObManage.  They are deliberately outside
                        # the mirror namespace so a later mirror cannot copy or
                        # delete the only recoverable original.
                        continue
                    key = _key(relative)
                    if key in seen:
                        raise SyncError(f"存在 Windows 无法区分的大小写重名路径：{relative}")
                    seen.add(key)
                    if (mode == SYNC_MODE_NO_VIDEO and state["kind"] == "file"
                            and is_video_filename(entry.name)):
                        excluded[relative] = state
                    else:
                        entries[relative] = state
                        if state["kind"] == "dir":
                            stack.append((canonical(entry.path), relative + "/"))
                        elif count_audit_bytes:
                            audit_bytes += state["size"]
                            audit_files += 1
                    if progress and time.monotonic() >= next_update:
                        next_update = time.monotonic() + HASH_PROGRESS_INTERVAL
                        _emit(progress, "scan", relative_path=relative,
                              message="读取目录清单", completed_files=len(seen))
        except OSError as exc:
            raise SyncError(f"无法完整扫描目录 {folder}：{exc}") from exc
    if count_audit_bytes:
        audit.audit_bytes += audit_bytes
        audit.audit_files += audit_files
    _emit(progress, "scan", message="本端清单已读取", completed_files=len(seen))
    return entries, excluded


def _profile_pair_id(pair_id: str, mode: str) -> str:
    """Keep filtered and complete mirror equality claims in separate namespaces."""
    if mode == SYNC_MODE_MIRROR:
        return pair_id
    return hashlib.sha256(json.dumps(
        ["obmanage-sync-profile-v1", mode, pair_id],
        ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def _scan_side(name, root, cancel, progress, *, mode, capture=None):
    """Attribute a real directory walk to its endpoint and phase."""
    with phase(name):
        if capture is not None:
            return _scan(root, cancel, progress, mode=mode, capture=capture)
        return _scan(root, cancel, progress, mode=mode)


def _require_current_source(plan, cancel, progress, phase_name, message, source_cache):
    expected = plan.context["source_entries"]
    with phase(phase_name):
        dirty = source_cache.dirty_directories() if source_cache is not None else {""}
        if "" in dirty:
            count("source_full_rechecks")
            actual, excluded = _scan(plan.source, cancel, progress, mode=plan.mode)
            _check_inventory(plan, "source", expected, actual, cancel, message)
            plan.context["source_excluded"] = excluded
            return

        # A broken directory lease may mean a replaced subtree. Re-read it
        # including unknown children. Nested dirty roots need just one walk.
        def dirty_ancestor(name):
            while name:
                if name in dirty:
                    return name
                name = name.rpartition("/")[0]
            return None

        partial_expected = {}
        observed = {}
        if dirty:
            excluded = {n: s for n, s in plan.context.get("source_excluded", {}).items()
                        if dirty_ancestor(n) is None}
            for name, state in expected.items():
                if dirty_ancestor(name) is not None:
                    partial_expected[name] = state
            for name in dirty:
                if dirty_ancestor(name.rpartition("/")[0]) is not None:
                    continue
                _cancelled(cancel)
                path, state = checked_child_snapshot(plan.source, name)
                if state is not None:
                    observed[name] = state
                if state is not None and state["kind"] == "dir":
                    subtree, ignored = _scan(path, cancel, progress, mode=plan.mode)
                    observed.update((name + "/" + child, value) for child, value in subtree.items())
                    excluded.update((name + "/" + child, value) for child, value in ignored.items())
                count("source_rechecked_subtrees")
            plan.context["source_excluded"] = excluded

        # Directory leases protect their immediate listings. File leases also
        # detect buffered data writes while the writer's handle is still open.
        # Each clean directory's own entry belongs to its parent's protected
        # listing. Root/volume checks and the live chains of accessed paths remain.
        for name in source_cache.files_to_check(expected):
            if dirty and dirty_ancestor(name) is not None:
                continue
            _cancelled(cancel)
            partial_expected[name] = expected[name]
            _, state = checked_child_snapshot(plan.source, name)
            if state is not None:
                observed[name] = state
            count("source_rechecked_paths")
        _check_inventory(plan, "source", partial_expected, observed, cancel, message)
        count("source_reused_skipped_files", len(source_cache.skipped)
              - sum(name in source_cache.skipped for name in partial_expected))
        count("source_selective_checks")


def _hash_side(side, path, state, *args, **kwargs):
    with phase(side + "_sha256"), sync_progress.HASH_CHANNEL.set(side):
        try:
            digest = _hash_file(path, state, *args, **kwargs)
        except (OSError, FileChanged) as exc:
            exc.evidence_kind, exc.side = EvidenceKind.READ_ERROR, side
            count("unstable_content_reads")
            raise
    return digest


def _observe_setting(plan, relative, cancel, progress, pool):
    """Read the preview versions. A writer may save between enumeration and this read."""
    source = plan.context["source_entries"]
    target = plan.context["target_entries"]
    for attempt in range(2):
        _cancelled(cancel)
        paths = []
        for root, entries in ((plan.source, source), (plan.target, target)):
            path, current = checked_child_snapshot(root, relative)
            expected = entries.get(relative)
            if current != expected:
                if not same_object(expected, current):
                    if replaced_setting(expected, current):
                        return None, None
                    raise SyncError(f"预览期间配置的路径或身份发生变化：{relative}")
                entries[relative] = current
            paths.append(path)
        try:
            if relative not in target:
                return _hash_side("source", paths[0], source[relative], cancel, progress, relative), None
            if relative not in source:
                return None, _hash_side("target", paths[1], target[relative], cancel, progress, relative)
            return _hash_pair(paths[0], source[relative], paths[1], target[relative],
                              cancel, progress, relative, pool)
        except (FileChanged, OSError) as exc:
            if isinstance(exc, OSError) and not sharing_violation(exc, paths):
                raise
            if attempt:
                # No proof for this version. The file stays out of the write plan.
                return None, None


class _ContentReadAhead:
    """Keep a bounded queue on the portable disk while the planner consumes rows in display order."""

    def __init__(self, plan, side, candidates, observer, cancel):
        self.side, self.root = side, getattr(plan, side)
        self.candidates = iter(candidates)
        self.armed = iter(())
        self.observer = observer
        self.stop = threading.Event()
        self.cancel = _CombinedCancel(cancel, self.stop)
        self.local = threading.local()
        self.pending = {}
        self.window = 2 * observer.read_workers
        self.pool = ThreadPoolExecutor(observer.read_workers, thread_name_prefix="obmanage-preview-read")

    @classmethod
    def for_plan(cls, plan, source_rows, target_rows, source_names, cancel, deep):
        context = plan.context
        if context["source_volume"] == context["target_volume"]:
            return None
        for side, observer in context.get("content_observers", {}).items():
            if not context[side + "_volume"].lower().endswith(":exfat") or observer.cache.disabled:
                continue
            names = context["target_names"]
            if side == "source":
                rows = ((n, s) for n, s in source_rows
                        if context["target_entries"].get(names.get(_key(n)), {}).get("kind", "file") == "file")
            else:
                shared = (names[_key(n)] for n, s in source_rows if s["kind"] == "file" and _key(n) in names)
                rows = chain(((n, context["target_entries"][n]) for n in shared),
                             ((n, s) for n, s in target_rows if _key(n) not in source_names))
            candidates = []
            history = context.get("preview_history")
            for name, state in rows:
                _cancelled(cancel)
                if (state["kind"] == "file" and (history is None or name not in history.files)
                        and not _stage_name(name)
                        and (observer.names is None or name in observer.names)
                        and (deep or observer.digest(name, state) is None)
                        and not is_live_setting(name, plan.vaults)):
                    candidates.append((name, state))
            if len(candidates) >= 64:
                return cls(plan, side, candidates, observer, cancel)
        return None

    def _read(self, name, state, progress_bytes):
        reads = getattr(self.local, "reads", None)
        if reads is None:
            self.local.reads = reads = ReadScope(self.root)
        def report(event):
            progress_bytes[0] = event.completed_bytes
        return _hash_side(self.side, os.path.join(self.root, name), state, self.cancel, report, name,
                          read_scope=reads)

    def fill(self):
        while len(self.pending) < self.window and not self.observer.cache.disabled:
            _cancelled(self.cancel)
            row = next(self.armed, None)
            if row is None:
                batch = list(islice(self.candidates, 64))
                if not batch:
                    break
                self.observer.watch_files(self.root, (name for name, _ in batch), metadata_guard=True)
                self.armed = iter(batch)
                row = next(self.armed)
            name, state = row
            grant = self.observer.leases.get(name)
            if grant is None:
                continue
            progress_bytes = [0]
            future = self.pool.submit(copy_context().run, self._read, name, state, progress_bytes)
            self.pending[name] = future, grant, progress_bytes

    def take(self, name, state, progress):
        job = self.pending.pop(name, None)
        if job is None:
            return None
        future, grant, progress_bytes = job
        while True:
            _cancelled(self.cancel)
            try:
                digest = future.result(timeout=HASH_PROGRESS_INTERVAL)
                break
            except TimeoutError:
                if future.done():
                    digest = future.result()  # Propagate a read error that is itself a TimeoutError.
                    break
                _emit(progress, "hash", relative_path=name, message="正在校验文件内容",
                      completed_bytes=progress_bytes[0], total_bytes=state["size"])
        self.fill()
        self.observer.remember(name, state, digest, grant)
        return self.observer.digest(name, state)

    def close(self):
        self.stop.set()
        self.pool.shutdown(wait=True, cancel_futures=True)


def _read_reason(state, previous, deep):
    if deep:
        return EvidenceKind.DEEP
    if previous is None:
        return EvidenceKind.MISSING
    if any(previous.get(field) != value for field, value in state.items()):
        return EvidenceKind.CHANGED
    return EvidenceKind.INVALID


def _describe_evidence(item, plan):
    key = _key(item.relative_path)
    history = plan.context.get("preview_history")
    for side in ("source", "target"):
        proof = plan.context[side + "_proofs"].get(key)
        if proof is not None:
            kind = proof.kind
        elif item.action in ("verify", "baseline"):
            kind = (EvidenceKind.RETAINED if item.action == "baseline" and side == history.portable
                    else EvidenceKind.HINT)
        elif item.action == "defer" and item.relative_path in plan.context[side + "_entries"]:
            kind = EvidenceKind.READ_ERROR
        else:
            continue
        setattr(item, side + "_check", kind)
    return item


def _compare_file(plan, relative, target_name, src, dst, versions, endpoint_digests, live,
                  reads, cancel, progress, pool, *, deep=False, read_ahead=None, previous=None):
    """Use an equal digest only on an endpoint whose file version still matches."""
    context = plan.context
    sides = (("source", relative, src), ("target", target_name, dst))
    known, grants = [], {}
    basis = {}
    prefetched = False
    for side, name, state in sides:
        digest = None
        if state is not None:
            observer = context.get("content_observers", {}).get(side)
            fresh = (read_ahead.take(name, state, progress)
                     if read_ahead is not None and read_ahead.side == side else None)
            prefetched |= fresh is not None
            watched = observer.evidence(name, state) if observer is not None and (not deep or fresh) else None
            if versions[side][name] is not None:
                digest = endpoint_digests[side].get(_key(name))
                if observer is not None:
                    # Armed before the version query. A later grant cannot vouch for an earlier digest.
                    grants[side] = observer.leases.get(name)
            if watched is not None:
                digest = watched.digest
                if fresh is None:
                    basis[side] = EvidenceKind.WATCH
            elif digest is not None:
                basis[side] = EvidenceKind.VERSION
            elif observer is not None and versions[side][name] is None:
                grants[side] = observer.watch_file(name, os.path.join(getattr(plan, side), name))
        known.append(digest)
    need = [state is not None and digest is None for (_, _, state), digest in zip(sides, known)]
    if live and any(need):
        basis.clear()  # The settings observer rereads both endpoints.
        digests = _observe_setting(plan, relative, cancel, progress, pool)
    elif all(need):
        digests = _hash_pair(reads[0].child(relative), src, reads[1].child(target_name),
                             dst, cancel, progress, relative, pool)
    else:
        observed = []
        for (side, name, state), read, needed, digest in zip(sides, reads, need, known):
            if needed:
                digest = _hash_side(side, read.child(name), state, cancel, progress, relative)
            observed.append(digest)
        digests = tuple(observed)
    for index, ((side, name, state), digest) in enumerate(zip(sides, digests)):
        if digest is None:
            continue
        version = versions[side][name]
        grant = grants.get(side)
        if version is not None and (prefetched or any(need)) and not (grant is not None and grant.intact):
            current = file_version(os.path.join(getattr(plan, side), name),
                                   context[side + "_entries"][name], context[side + "_volume"])
            if current != version:
                if live:
                    # A repeated save may have preserved the bytes. Without a
                    # stable version this particular preview is content-bound.
                    version = None
                else:
                    raise SyncError(f"比较期间文件发生变化，请重新预览：{name}")
        if grant is not None:
            context["content_observers"][side].remember(
                name, context[side + "_entries"][name], digest, grant, version)
        kind = basis.get(side)
        if kind is None:
            kind = _read_reason(state, previous[index] if previous else None, deep)
        else:
            count("watch_hits" if kind == EvidenceKind.WATCH else "version_hits")
        context[side + "_proofs"][_key(name)] = FileEvidence(version, digest, kind)
    if (prefetched or any(need)) and digests[0] is not None and digests[0] == digests[1]:
        count("digest_matches")
    return digests, prefetched or any(need)


def _protected_directory_keys(excluded: dict[str, dict]) -> set[str]:
    """Return every directory that must remain because it contains ignored files."""
    protected: set[str] = set()
    for relative in excluded:
        parts = relative.replace("\\", "/").split("/")[:-1]
        for index in range(1, len(parts) + 1):
            protected.add(_key("/".join(parts[:index])))
    return protected


def _inside_protected_directory(relative_key: str, protected: set[str]) -> bool:
    """Check protected ancestry in path depth rather than scanning every video folder."""
    current = relative_key
    while current:
        if current in protected:
            return True
        parent = os.path.dirname(current)
        if not parent or parent == current:
            return False
        current = parent
    return False


def _excluded_plan_items(source: dict[str, dict], target: dict[str, dict]) -> list[PlanItem]:
    source_names = {_key(path): path for path in source}
    target_names = {_key(path): path for path in target}
    items: list[PlanItem] = []
    for key in sorted(source_names.keys() | target_names.keys()):
        source_name = source_names.get(key)
        target_name = target_names.get(key)
        relative = source_name or target_name
        assert relative is not None
        if source_name is not None and target_name is not None:
            reason = "视频已排除；两端现有文件均保持原样，不比较内容"
            size = source[source_name]["size"]
        elif source_name is not None:
            reason = "来源视频已排除，不会复制到目标"
            size = source[source_name]["size"]
        else:
            assert target_name is not None
            reason = "目标视频已排除，将原样保留，不会删除"
            size = target[target_name]["size"]
        items.append(PlanItem("exclude", relative, size, reason))
    return items


def _verified_mirror_view(plan, cancel):
    """Compare the final observed namespace and file proofs before declaring success."""
    context = plan.context
    source = context["source_entries"]
    target, excluded = context["final_target_inventory"]
    protected = _protected_directory_keys(excluded)
    scope = context.get("vault_scope")
    source_keys = {_key(n) for n in source}
    targets = {_key(n): s for n, s in target.items()}
    history = context.get("preview_history")
    rows = []
    retained = 0
    for name, state in source.items():
        _cancelled(cancel)
        if scope and not scope.includes(name, "mkdir" if state["kind"] == "dir" else "add"):
            continue
        key = _key(name)
        if targets.get(key, {}).get("kind") != state["kind"]:
            raise SyncError(f"同步后目标缺少匹配项目：{name}")
        if state["kind"] == "file":
            if history and name in history.guards and history.uses_baseline(plan, name):
                retained += 1
                if plan.selected_vaults is None:
                    rows.append(_describe_evidence(PlanItem("baseline", name, state["size"], _BASELINE_REASON), plan))
                continue
            if context["source_proofs"][key].digest != context["target_proofs"][key].digest:
                raise SyncError(f"同步后两端文件内容仍有差异：{name}")
            if plan.selected_vaults is None:
                rows.append(_describe_evidence(PlanItem("skip", name, state["size"], "同步结束时已核对两端内容"), plan))
    for name, state in target.items():
        key = _key(name)
        if (key not in source_keys and (state["kind"] != "dir" or key not in protected)
                and (scope is None or scope.includes(name, "rmdir" if state["kind"] == "dir" else "delete"))):
            raise SyncError(f"同步后目标仍有待删除项目：{name}")
    if plan.selected_vaults is not None:
        return None, retained
    source_excluded = context.get("source_excluded", {})
    rows.extend(_excluded_plan_items(source_excluded, excluded))
    return SyncPlan(plan.source, plan.target, items=rows, mode=plan.mode,
                    source_empty=plan.source_empty, source_groups=plan.source_groups,
                    vaults=VaultLayout.from_entries(chain(source.items(), target.items())),
                    excluded_source_files=len(source_excluded), excluded_target_files=len(excluded),
                    excluded_source_bytes=sum(s["size"] for s in source_excluded.values()),
                    excluded_target_bytes=sum(s["size"] for s in excluded.values())), retained


def _require_state(path: str, expected: dict | None, message: str) -> None:
    actual = snapshot(path)
    if actual != expected:
        raise FileChanged(path, f"{message}，请重新分析差异：{path}")


def _hash_file(path: str, expected: dict, cancel: threading.Event | None,
               progress: ProgressCallback, relative_path: str, *, stage=None, read_scope=None) -> str:
    """Hash only a stable version of the file, never silently adopt a new version."""
    if progress is None:
        progress = sync_progress.callback()
    _emit(progress, "hash", relative_path=relative_path, message="打开文件核实正文",
          total_bytes=expected["size"])
    _cancelled(cancel)
    if read_scope is None:
        _require_state(path, expected, "校验前文件已改变")
    else:
        # The scoped path walk already samples the live leaf immediately before open.
        path, observed = read_scope.observe(relative_path)
        if observed != expected or observed["kind"] != "file":
            raise FileChanged(path, f"校验前文件已改变，请重新分析差异：{relative_path}")
    with (open_reviewed_file(path, sequential=expected["size"] >= 1024 * 1024)
          if stage is None else nullcontext(stage)) as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_ino, opened.st_dev, opened.st_size, opened.st_mtime_ns) != (
                expected["inode"], expected["device"], expected["size"], expected["mtime_ns"]):
            raise FileChanged(path, f"打开文件时内容已改变：{relative_path}")
        def report(read_bytes):
            nonlocal reported
            delta = read_bytes - reported
            count(channel, delta)
            if comparison is not None:
                volume, lock = comparison
                with lock:
                    volume[side] += delta
            reported = read_bytes
            _emit(progress, "hash", relative_path=relative_path,
                  message="正在校验内容", completed_bytes=read_bytes, total_bytes=expected["size"])
        side = sync_progress.HASH_CHANNEL.get()
        channel = side + "_hash_bytes"
        comparison = _COMPARISON_BYTES.get() if side in ("source", "target") else None
        reported = 0
        read_bytes, digest = hash_stream(stream, expected["size"],
                                        check_cancel=lambda: _cancelled(cancel), progress=report)
        closed = os.fstat(stream.fileno())
        if (closed.st_size, closed.st_mtime_ns, closed.st_ctime_ns) != (
                opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
            raise FileChanged(path, f"校验期间文件发生变化：{relative_path}")
    _cancelled(cancel)
    _require_state(path, expected, "校验期间文件已改变")
    if read_bytes != expected["size"]:
        raise SyncError(f"校验时读取的大小不符：{relative_path}")
    count("stable_hashes")
    return digest


class _CombinedCancel:
    """Expose one cancellation flag to hash workers without mutating the caller's event."""

    def __init__(self, external: threading.Event | None, internal: threading.Event):
        self.external = external
        self.internal = internal

    def is_set(self) -> bool:
        return self.internal.is_set() or (self.external is not None and self.external.is_set())


def _hash_pair(source_path: str, source_expected: dict,
               target_path: str, target_expected: dict,
               cancel: threading.Event | None, progress: ProgressCallback,
               relative_path: str, executor: ThreadPoolExecutor | None) -> tuple[str, str]:
    """Hash both stable versions, overlapping reads only when their volumes differ."""
    completed = [0, 0]
    total_bytes = source_expected["size"] + target_expected["size"]

    def emit_progress() -> None:
        if total_bytes:
            _emit(progress, "hash", relative_path=relative_path,
                  message="正在校验两端内容", completed_bytes=sum(completed),
                  total_bytes=total_bytes)

    if executor is None:
        def sequential_progress(index: int) -> Callable[[Progress], None]:
            def update(event: Progress) -> None:
                completed[index] = event.completed_bytes
                emit_progress()
            return update

        source_digest = _hash_side(
            "source", source_path, source_expected, cancel, sequential_progress(0), relative_path
        )
        target_digest = _hash_side(
            "target", target_path, target_expected, cancel, sequential_progress(1), relative_path
        )
    else:
        progress_lock = threading.Lock()
        abort = threading.Event()
        worker_cancel = _CombinedCancel(cancel, abort)

        def remember_progress(index: int) -> Callable[[Progress], None]:
            def update(event: Progress) -> None:
                with progress_lock:
                    completed[index] = event.completed_bytes
            return update

        futures: list[Future[str]] = []
        try:
            futures.append(executor.submit(
                copy_context().run, _hash_side, "source", source_path, source_expected, worker_cancel,
                remember_progress(0), relative_path
            ))
            futures.append(executor.submit(
                copy_context().run, _hash_side, "target", target_path, target_expected, worker_cancel,
                remember_progress(1), relative_path
            ))
        except BaseException:
            abort.set()
            wait(futures)
            raise

        reported = -1
        try:
            while True:
                done, _ = wait(futures, timeout=HASH_PROGRESS_INTERVAL,
                               return_when=FIRST_EXCEPTION)
                with progress_lock:
                    checked = sum(completed)
                if checked != reported:
                    reported = checked
                    if total_bytes:
                        _emit(progress, "hash", relative_path=relative_path,
                              message="正在并行校验两端内容", completed_bytes=checked,
                              total_bytes=total_bytes)
                errors = [future.exception() for future in done if future.exception() is not None]
                if errors:
                    abort.set()
                    wait(futures)
                    errors = [future.exception() for future in futures
                              if future.exception() is not None]
                    # Preserve the real read/state error when the peer stopped
                    # only because the pair was aborted.
                    error = next((value for value in errors
                                  if not isinstance(value, SyncCancelled)), errors[0])
                    raise error
                if len(done) == len(futures):
                    break
                if cancel is not None and cancel.is_set():
                    abort.set()
                    wait(futures)
                    raise SyncCancelled("已取消。已经完成的文件和校验记录会保留。")
            source_digest, target_digest = (future.result() for future in futures)
        except BaseException:
            abort.set()
            wait(futures)
            raise

    # One side can finish before the other. Recheck both paths only after the
    # pair has joined so a later change to the early side cannot be accepted.
    _cancelled(cancel)
    _require_state(source_path, source_expected, "比较期间源文件已改变")
    _require_state(target_path, target_expected, "比较期间目标文件已改变")
    return source_digest, target_digest


def _stat_matches_file_snapshot(value: os.stat_result, expected: dict) -> bool:
    return (stat.S_ISREG(value.st_mode)
            and not getattr(value, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
            and value.st_nlink == 1
            and (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns) == (
                expected["device"], expected["inode"], expected["size"],
                expected["mtime_ns"], expected["ctime_ns"]
            ))


def _restore_windows_readonly(path: str, writable: dict | None) -> None:
    """Best-effort rollback only while the path still has the cleared snapshot."""
    if writable is None:
        return
    try:
        if _stat_matches_file_snapshot(os.lstat(native(path)), writable):
            os.chmod(native(path), stat.S_IREAD)
    except OSError:
        pass


def _clear_windows_readonly(path: str, expected: dict | None, message: str) -> dict | None:
    """Clear only a verified target file's DOS read-only bit for one retry."""
    if os.name != "nt" or expected is None or expected.get("kind") != "file":
        return None
    current_stat = os.lstat(native(path))
    if not getattr(current_stat, "st_file_attributes", 0) & _WINDOWS_READONLY:
        return None
    _require_state(path, expected, message)
    verified_stat = os.lstat(native(path))
    if (not _stat_matches_file_snapshot(verified_stat, expected)
            or not getattr(verified_stat, "st_file_attributes", 0) & _WINDOWS_READONLY):
        raise SyncError(f"{message}，已停止处理：{path}")
    os.chmod(native(path), stat.S_IWRITE)
    try:
        writable = snapshot(path)
    except OSError:
        _restore_windows_readonly(path, expected)
        raise
    if (writable is None
            or identity(writable) != identity(expected)
            or writable["kind"] != "file"
            or (writable["size"], writable["mtime_ns"]) != (expected["size"], expected["mtime_ns"])):
        if writable is not None and identity(writable) == identity(expected):
            _restore_windows_readonly(path, writable)
        raise SyncError(f"{message}，已停止处理：{path}")
    try:
        writable_stat = os.lstat(native(path))
    except OSError:
        _restore_windows_readonly(path, writable)
        raise
    if not _stat_matches_file_snapshot(writable_stat, writable):
        current = snapshot(path)
        if current is not None and identity(current) == identity(expected):
            _restore_windows_readonly(path, current)
        raise SyncError(f"{message}，已停止处理：{path}")
    if getattr(writable_stat, "st_file_attributes", 0) & _WINDOWS_READONLY:
        _restore_windows_readonly(path, writable)
        raise SyncError(f"无法解除目标文件的只读属性：{path}")
    return writable


def _publish_new_file(staged: str, target: str) -> None:
    """A file created by another program since the preview owns its name."""
    if os.name == "nt":
        os.rename(staged, target)  # Windows rename fails if the destination exists.
    else:
        os.link(staged, target)
        os.unlink(staged)


def _mutate_target_file(path: str, expected: dict | None, message: str,
                        operation: Callable[[], None], retry_winerrors: frozenset[int]) -> None:
    """Retry a Windows target mutation only when a verified file is read-only."""
    try:
        operation()
        return
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) not in retry_winerrors:
            raise
        writable = _clear_windows_readonly(path, expected, message)
        if writable is None:
            raise
    try:
        operation()
    except BaseException:
        _restore_windows_readonly(path, writable)
        raise


class SyncEngine:
    def __init__(self, state_dir: Path | str, *, content_cache: MirrorContentCache | None = None):
        self.state_dir = Path(canonical(state_dir))
        # The desktop product promises one active analysis/sync task. Keep that
        # invariant even when callers accidentally construct multiple engines.
        self._lock = _ENGINE_TASK_LOCK
        # The page owns a reviewed plan. Discarding it must also release its inventories.
        self._execution_candidate: weakref.ReferenceType[SyncPlan] | None = None
        self.content_cache = content_cache if content_cache is not None else MirrorContentCache()

    def prepared(self, plan: SyncPlan) -> bool:
        """Recognize a checked plan or the exact observation awaiting this engine's preflight."""
        return (bool(plan.context.get("validated"))
                or (self._execution_candidate is not None and self._execution_candidate() is plan))

    def select_vaults(self, plan: SyncPlan, selected: frozenset[str], *, bound_layout=None) -> SyncPlan:
        """Narrow only the writes. Preflight and phase barriers keep the original inventories."""
        observed = plan
        if bound_layout is not None:
            # Retain omitted subtrees even if their markers disappear. A newly discovered
            # vault is its own group and has never been selected by this partial binding.
            merged = VaultLayout(tuple((dict(bound_layout.names) | dict(plan.vaults.names)).values()))
            observed = replace(plan, vaults=merged,
                               source_groups=frozenset(merged.owner(n) for n in plan.context["source_entries"]))
        keys = observed.group_keys()
        if bound_layout is not None:
            keys.add("")
        if not self.prepared(plan) or not selected or not selected <= keys:
            raise SyncError("请选择本次预览中的仓库。")
        if selected == keys and bound_layout is None:
            return plan
        narrowed = observed.scoped_plan(selected, available=keys)
        if self._execution_candidate is not None and self._execution_candidate() is plan:
            self._execution_candidate = weakref.ref(narrowed)
        return narrowed

    def _check_state_location(self, source: str, target: str) -> None:
        self.state_dir = Path(
            validate_state_separation(self.state_dir, (source, target))
        )

    @scan_task("mirror")
    def analyze(self, source: str, target: str, *, deep: bool = False,
                mode: str = SYNC_MODE_MIRROR, for_execution: bool = False, for_review: bool = False,
                collect_agreement: bool = False, allow_history: bool = False, reuse_attachments: bool = False,
                cancel: threading.Event | None = None,
                progress: ProgressCallback = None) -> SyncPlan:
        """Default and deep previews verify the end inventories. An interactive quick
        preview can bind the observed inventories for full verification when clicked.
        Realtime setup can also retain the verified digests through that verification.
        """
        return self._analyze(source, target, deep=deep, mode=mode, cancel=cancel, progress=progress,
                             for_execution=for_execution, for_review=for_review, collect_agreement=collect_agreement,
                             allow_history=allow_history and for_review and not (deep or for_execution or collect_agreement),
                             reuse_attachments=reuse_attachments)

    def _analyze(self, source, target, *, deep=False, mode=SYNC_MODE_MIRROR,
                 cancel=None, progress=None, views=None, shared_store=None,
                 defer_final=False, for_execution=False, for_review=False, collect_agreement=False, allow_history=False,
                 reuse_attachments=False):
        if not self._lock.acquire(blocking=False):
            raise SyncError("已有同步任务运行中。")
        plan = SyncPlan(source=str(source), target=str(target), mode=mode)
        self._execution_candidate = None
        store = shared_store
        owns_store = shared_store is None
        observers = ExitStack()
        try:
            _cancelled(cancel)
            context = validate_roots(str(source), str(target))
            if mode not in _SYNC_MODES:
                raise SyncError("同步模式无效。")
            context["base_pair_id"] = context["pair_id"]
            context["base_reverse_pair_id"] = context["reverse_pair_id"]
            context["pair_id"] = _profile_pair_id(context["pair_id"], mode)
            context["reverse_pair_id"] = _profile_pair_id(
                context["reverse_pair_id"], mode
            )
            context["mode"] = mode
            if for_review or for_execution:
                context["settings_digests"] = {}
            if collect_agreement:
                context["agreement"] = _MirrorAgreement()
            self._check_state_location(context["source"], context["target"])
            plan.source, plan.target = context["source"], context["target"]
            plan.pair_id = context["pair_id"]
            plan.context = context
            scan_start = time.perf_counter()
            if views is None:
                sync_progress.begin(sync_progress.section(SyncStage.SCAN_SOURCE), "source")
                source_entries, source_excluded = _scan_side("source_scan", plan.source, cancel, progress, mode=mode)
                sync_progress.begin(sync_progress.section(SyncStage.SCAN_TARGET), "target")
                target_entries, target_excluded = _scan_side("target_scan", plan.target, cancel, progress, mode=mode)
            else:
                source_view, target_view = views
                if source_view.epoch != target_view.epoch:
                    raise SyncError("清单来自不同扫描会话。")
                for side, view in (("source", source_view), ("target", target_view)):
                    view.require_complete()
                    if (view.root != context[side] or view.policy != mode
                            or identity(view.root_state) != identity(context[side + "_root"])):
                        raise SyncError("扫描清单范围、模式或根身份不匹配。")
                source_entries, source_excluded = source_view.dictionaries()
                target_entries, target_excluded = target_view.dictionaries()
            compare_start = time.perf_counter()
            sync_progress.begin(sync_progress.section(SyncStage.DEEP if deep else SyncStage.COMPARE))
            if not defer_final:
                self.content_cache.bind(context, observers, (source_entries, target_entries), deep=deep)
            if store is None:
                store = BaselineStore(self.state_dir)
            volume = {"source": 0, "target": 0}
            with _COMPARISON_BYTES.set((volume, threading.Lock())):
                hits, content_paths = self._plan_from_manifests(plan, source_entries, target_entries,
                    source_excluded, target_excluded, store, deep=deep, cancel=cancel, progress=progress,
                    allow_history=allow_history, reuse_attachments=reuse_attachments)
            compare_end = time.perf_counter()
            _cancelled(cancel)
            if views is None:
                plan.analysis_summary = (
                    f"扫描两端清单 {compare_start - scan_start:.1f} 秒，比较差异 {compare_end - compare_start:.1f} 秒"
                    f"（复用校验记录 {hits:,} 个文件，需按内容核对 {content_paths:,} 个路径）"
                )
                plan.analysis_summary += f"，内容比较读取来源 {format_bytes(volume['source'])}、目标 {format_bytes(volume['target'])}"
            if not defer_final:
                review = for_review and not deep
                immediate_write = (for_execution and not deep and not plan.source_empty
                                   and plan.can_execute and plan.has_changes)
                if not immediate_write:
                    revalidate_roots(context)
                if immediate_write or (review and plan.can_execute):
                    self._execution_candidate = weakref.ref(plan)
                else:
                    self._validate_analysis_manifests(plan, cancel)
                    context["validated"] = True
                    if plan.analysis_summary:
                        plan.analysis_summary += f"，结束复核 {time.perf_counter() - compare_end:.1f} 秒"
                if history := context.get("preview_history"):
                    if context.get("validated"):
                        history.mark_checked(plan)
                    else:
                        counts = plan.counts
                        if counts["verify"]:
                            size = sum(i.size for i in plan.items if i.action == "verify")
                            plan.analysis_summary += f"，上次一致、正文待复核 {counts['verify']:,} 个文件（{format_bytes(size)}）"
                        if counts["baseline"]:
                            size = sum(i.size for i in plan.items if i.action == "baseline")
                            plan.analysis_summary += f"，沿用记录 {counts['baseline']:,} 个文件（{format_bytes(size)}）"
            if "settings_digests" in context:
                _forget_pending(store, plan, {n for n, pair in context["settings_digests"].items()
                                              if pair == (None, None)})
            _emit(progress, "done" if not defer_final else "compare",
                  message="差异分析完成" if not defer_final else "内容比较完成，等待集合复核",
                  completed_files=len(plan.items), total_files=len(plan.items))
        except SyncCancelled:
            raise
        except (OSError, SyncError, ValueError, sqlite3.Error) as exc:
            plan.errors.append(str(exc))
            item = PlanItem("error", "", reason=str(exc))
            if hasattr(exc, "evidence_kind"):
                setattr(item, exc.side + "_check", exc.evidence_kind)
            plan.items.append(item)
        finally:
            try:
                observers.close()
                if owns_store and store is not None:
                    store.close()
            finally:
                self._lock.release()
        return plan

    @measured("final_revalidation")
    def _validate_analysis_manifests(self, plan, cancel):
        context = plan.context
        settings = None
        if "settings_digests" in context:
            settings = context["settings_recheck"] = SettingsRecheck(plan, allow_pending=True)
        try:
            for side in ("source", "target"):
                sync_progress.begin(SyncStage.FINALIZE, side, "复核结束清单")
                progress = sync_progress.callback()
                context["verification_progress"] = progress
                entries, _ = _scan_side("analysis_final_" + side, getattr(plan, side), cancel, progress, mode=plan.mode)
                _check_inventory(plan, side, context[side + "_entries"], entries, cancel,
                                 "分析期间目录内容发生变化，请重新分析差异。", inventory_only=True)
            revalidate_roots(context)
            if settings and settings.pending:
                for name in settings.pending:
                    context["settings_digests"][name] = (None, None)
                plan.items = [replace(i, action="defer", reason=settings.pending[i.relative_path])
                              if i.relative_path in settings.pending else i for i in plan.items]
        finally:
            context.pop("settings_recheck", None)
            context.pop("verification_progress", None)

    @measured("planning")
    def _plan_from_manifests(self, plan, source_entries, target_entries,
                             source_excluded, target_excluded, store, *,
                             deep=False, cancel=None, progress=None, allow_history=False, reuse_attachments=False):
        """Compare this epoch's metadata. Never grants final validation itself."""
        context = plan.context
        agreement = context.get("agreement")
        hits = content_paths = 0
        hash_pool = None
        read_ahead = None
        try:
            context["source_entries"] = source_entries
            context["target_entries"] = target_entries
            plan.vaults = VaultLayout.from_entries(chain(source_entries.items(), target_entries.items()))
            plan.source_groups = frozenset(plan.vaults.owner(n) for n in source_entries)
            context["target_names"] = {_key(path): path for path in target_entries}
            stage_records = _preview_stages(plan, store)
            plan.source_empty = not source_entries
            plan.excluded_source_files = len(source_excluded)
            plan.excluded_source_bytes = sum(
                state["size"] for state in source_excluded.values()
            )
            plan.excluded_target_files = len(target_excluded)
            plan.excluded_target_bytes = sum(
                state["size"] for state in target_excluded.values()
            )
            reverse_pair = context["reverse_pair_id"]
            if deep:
                forward, reverse = {}, {}
            else:
                forward, reverse = store.records(plan.pair_id), store.records(reverse_pair)

            def previous_states(name, target_name):
                record = forward.get(name)
                if record:
                    return record[:2]
                record = reverse.get(target_name)
                return (record[1], record[0]) if record else None

            history = _preview_history(plan, forward, reverse, cancel) if allow_history else None
            if history is not None:
                context["preview_history"] = history
                context["reuse_attachments"] = reuse_attachments
            versions = {}
            endpoint_digests = {"source": {}, "target": {}}
            for side, entries in (("source", source_entries), ("target", target_entries)):
                sync_progress.begin(sync_progress.section(SyncStage.DEEP if deep else SyncStage.COMPARE),
                                    side, "核对历史记录与文件版本")
                observer = context.get("content_observers", {}).get(side)
                if observer is not None:
                    observer.prune(entries)
                context[side + "_proofs"] = {}
                root, volume = getattr(plan, side), context[side + "_volume"]
                stamps = versions[side] = {}
                missing = {}
                for name, state in entries.items():
                    _cancelled(cancel)
                    if state["kind"] != "file":
                        continue
                    if observer is not None and volume.lower().endswith(":ntfs"):
                        proof = observer.evidence(name, state)
                        if proof is not None and proof.version is not None and not deep:
                            stamps[name] = proof.version
                            if (history is not None and name in history.files
                                    and history.files[name] != proof):
                                del history.files[name]
                            continue
                    missing[name] = state
                if history is not None and side == history.ntfs:
                    probe = {name: missing[name] for name in history.files if name in missing}
                    observed = _history_stamps(plan, side, probe, history, observer, cancel)
                    for name in list(history.files):
                        _cancelled(cancel)
                        version = stamps[name] if name in stamps else observed[name]
                        if version == history.files[name].version:
                            # A bare hint never enters the content proof map.
                            stamps[name] = version
                            missing.pop(name, None)
                        else:
                            del history.files[name]
                    if not history.files:
                        history = None
                        context.pop("preview_history")
                if observer is not None and volume.lower().endswith(":ntfs"):
                    for names in batched(missing, 64):
                        _cancelled(cancel)
                        observer.watch_files(root, names, metadata_guard=True)
                        sync_progress.checkpoint(names[-1], 0, 0, "建立文件跟踪")
                stamps.update(_parallel_versions(plan, side, missing, cancel))
                for index, (name, state) in enumerate(missing.items(), 1):
                    _cancelled(cancel)
                    if name not in stamps:
                        stamps[name] = file_version(os.path.join(root, name), state, volume)
                        sync_progress.checkpoint(name, index, len(missing), "检查文件版本")
            sync_progress.begin(sync_progress.section(SyncStage.DEEP if deep else SyncStage.COMPARE))
            if history and reuse_attachments:
                history.observe_attachments(plan, cancel)
            if deep:
                store.reset_pair(plan.pair_id, reverse_pair)
                baseline_keys, reverse_keys = {}, {}
            else:
                source_by_key = {_key(n): dict(source_entries[n], content_version=v)
                                 for n, v in versions["source"].items()}
                target_by_key = {_key(n): dict(target_entries[n], content_version=v)
                                 for n, v in versions["target"].items()}
                baseline_keys, stale = _matching_baselines(
                    forward, source_by_key, target_by_key,
                    endpoint_digests["source"], endpoint_digests["target"])
                reverse_keys, reverse_stale = _matching_baselines(
                    reverse, target_by_key, source_by_key,
                    endpoint_digests["target"], endpoint_digests["source"])
                count("baseline_stale_records", len(stale) + len(reverse_stale))
                if stale or reverse_stale:
                    store.invalidate([(plan.pair_id, path) for path in stale]
                                     + [(reverse_pair, path) for path in reverse_stale])
            if context["source_volume"] != context["target_volume"]:
                # When both sides need this file, their two hashes can overlap.
                hash_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="obmanage-hash")
            source_names = {_key(path) for path in source_entries}
            excluded_items = _excluded_plan_items(source_excluded, target_excluded)
            protected_target_directories = _protected_directory_keys(target_excluded)
            context["protected_target_directories"] = protected_target_directories
            total = (
                len(source_entries)
                + sum(_key(path) not in source_names for path in target_entries)
            )
            reads = ReadScope(plan.source), ReadScope(plan.target)
            settings_digests = context.get("settings_digests")
            source_rows, target_rows = sorted(source_entries.items()), sorted(target_entries.items())
            read_ahead = _ContentReadAhead.for_plan(plan, source_rows, target_rows, source_names, cancel, deep)
            if read_ahead is not None:
                read_ahead.fill()
            for index, (relative, src) in enumerate(source_rows, 1):
                _cancelled(cancel)
                key = _key(relative)
                target_name = context["target_names"].get(key, relative)
                dst = target_entries.get(target_name)
                if history is not None and relative in history.files:
                    if relative in history.guards:
                        item = PlanItem("baseline", relative, src["size"], _BASELINE_REASON)
                    else:
                        item = PlanItem("verify", relative, src["size"], "上次两端内容一致，本次快照匹配。同步前核实两端内容。")
                    plan.items.append(_describe_evidence(item, plan))
                    _emit(progress, "compare", relative_path=relative, message=item.reason,
                          completed_files=index, total_files=total)
                    continue
                # Bind exact spellings and a shared parent. A directory being renamed
                # or removed cannot carry a deferred setting along with it.
                watch_setting = (settings_digests is not None and src["kind"] == "file"
                                 and (dst is None or dst["kind"] == "file") and relative == target_name
                                 and is_live_setting(relative, plan.vaults)
                                 and target_entries.get(relative.rpartition("/")[0], {}).get("kind") == "dir")
                digests = None
                cached = baseline_keys.get(key) or reverse_keys.get(key)
                if src["kind"] == "file" and (dst is None or dst["kind"] == "file"):
                    digests, did_read = _compare_file(plan, relative, target_name, src, dst, versions,
                                                      endpoint_digests, watch_setting, reads, cancel, progress, hash_pool,
                                                      deep=deep, read_ahead=read_ahead,
                                                      previous=previous_states(relative, target_name))
                    content_paths += did_read
                    if watch_setting:
                        settings_digests[relative] = digests
                        src, dst = source_entries[relative], target_entries.get(target_name)
                if (dst is not None and src["kind"] == dst["kind"] and os.name == "nt"
                        and relative.rsplit("/", 1)[-1] != target_name.rsplit("/", 1)[-1]
                        and not (src["kind"] == "dir"
                                 and key in protected_target_directories)):
                    if src["kind"] == "file" and _stage_name(relative):
                        plan.items.append(_unverified_stage(plan, relative, src["size"]))
                        continue
                    plan.items.append(PlanItem("rename", relative, reason="统一文件名大小写，无需复制内容"))
                if dst is not None and src["kind"] != dst["kind"]:
                    item = PlanItem("error", relative, reason="源与目标存在文件/文件夹同名冲突")
                    plan.errors.append(f"{relative}：{item.reason}")
                elif src["kind"] == "dir":
                    # Existing directories require no action and are not counted
                    # among skipped files.
                    if dst is not None:
                        continue
                    item = PlanItem("mkdir", relative, reason="创建空目录或父目录")
                elif digests == (None, None):
                    item = PlanItem("defer", relative, src["size"], "配置正在写入或被占用，留待下次同步")
                elif dst is None:
                    item = PlanItem("add", relative, src["size"], "目标中不存在")
                elif cached and not did_read and digests == (cached, cached):
                    hits += 1
                    count("baseline_hits")
                    reason = "两端与上次校验记录一致" if key in baseline_keys else "两端与反向同步的已校验记录一致"
                    item = PlanItem("skip", relative, src["size"], reason)
                    if agreement is not None:
                        agreement.digests[relative] = baseline_keys[key] if key in baseline_keys else reverse_keys[key]
                elif src["size"] != dst["size"]:
                    item = PlanItem("update", relative, src["size"], "文件大小不同，以源端为准")
                else:
                    src_digest, dst_digest = digests
                    if src_digest == dst_digest:
                        if cached != src_digest:
                            store.save(plan.pair_id, relative, context["source_proofs"][key].baseline(src),
                                       context["target_proofs"][key].baseline(dst), src_digest)
                        if agreement is not None:
                            agreement.digests[relative] = src_digest
                        item = PlanItem("skip", relative, src["size"], "SHA-256 内容相同")
                    else:
                        # A confirmed mismatch supersedes every prior equality
                        # claim in both directions. Invalidate atomically so a
                        # later quick scan cannot resurrect a known bad copy.
                        store.invalidate([
                            (plan.pair_id, relative),
                            (context["reverse_pair_id"], target_name),
                        ])
                        item = PlanItem("update", relative, src["size"], "内容不同，以源端为准")
                if src["kind"] == "file" and item.action in ("add", "update") and _stage_name(relative):
                    item = _unverified_stage(plan, relative, src["size"])
                plan.items.append(_describe_evidence(item, plan) if digests is not None else item)
                _emit(progress, "compare", relative_path=relative,
                      message=item.reason, completed_files=index, total_files=total)
            index = len(source_rows)
            for relative, dst in target_rows:
                _cancelled(cancel)
                if _key(relative) not in source_names:
                    index += 1
                    if (dst["kind"] == "dir"
                            and _key(relative) in protected_target_directories):
                        continue
                    action = "rmdir" if dst["kind"] == "dir" else "delete"
                    reason = "仅在目标中发现，按本轮方向删除" if settings_digests is not None else "源端已不存在"
                    if dst["kind"] == "file":
                        path = canonical(os.path.join(plan.target, relative)) if _stage_name(relative) else None
                        record = stage_records.get(_key(path)) if path else None
                        if path and not deep and not _stage_bound(plan, path, dst, record):
                            plan.items.append(_unverified_stage(plan, relative, dst["size"]))
                            continue
                        live = (settings_digests is not None and is_live_setting(relative, plan.vaults)
                                and source_entries.get(relative.rpartition("/")[0], {}).get("kind") == "dir")
                        try:
                            digests, did_read = _compare_file(plan, relative, relative, None, dst, versions,
                                                              endpoint_digests, live, reads, cancel, progress, hash_pool,
                                                              deep=deep, read_ahead=read_ahead,
                                                              previous=previous_states(relative, relative))
                        except (OSError, FileChanged):
                            if path is None:
                                raise
                            plan.items.append(_unverified_stage(plan, relative, dst["size"]))
                            continue
                        content_paths += did_read
                        if live:
                            settings_digests[relative] = digests
                            dst = target_entries[relative]
                            if digests == (None, None):
                                action, reason = "defer", "配置正在写入或被占用，留待下次同步"
                        if path:
                            if _stage_matches(plan, path, dst, digests[1], record):
                                reason = "已登记的中断暂存文件，确认后核实并清理"
                            else:
                                plan.items.append(_unverified_stage(plan, relative, dst["size"]))
                                continue
                    item = PlanItem(action, relative, dst["size"], reason)
                    plan.items.append(_describe_evidence(item, plan) if dst["kind"] == "file" else item)
                    _emit(progress, "compare", relative_path=relative,
                          message="目标多余项目", completed_files=index, total_files=total)
            plan.items.extend(excluded_items)
            return hits, content_paths
        finally:
            if read_ahead is not None:
                read_ahead.close()
            if hash_pool is not None:
                hash_pool.shutdown(wait=True, cancel_futures=True)

    def analyze_pair(self, source: str, target: str, *, deep: bool = False,
                     cancel: threading.Event | None = None,
                     progress: ProgressCallback = None) -> tuple[SyncPlan, SyncPlan]:
        """Build both mirror directions from one verified comparison epoch.

        Equality and inequality are symmetric. Reversing the manifests and
        operations needs neither a second tree walk nor a second content read.
        Both plans retain independent root bindings and execution preflights.
        """
        forward = self.analyze(source, target, deep=deep, cancel=cancel, progress=progress)
        return self._reverse_plan(forward, cancel=cancel)

    def _reverse_plan(self, forward, *, cancel=None, defer_final=False):
        backward = SyncPlan(forward.target, forward.source, vaults=forward.vaults)
        if forward.errors:
            backward.errors = list(forward.errors)
            return forward, backward
        _cancelled(cancel)
        context = validate_roots(backward.source, backward.target)
        if not defer_final:
            revalidate_roots(forward.context)
        # analyze_pair is for two existing vaults, never a missing source.
        if (identity(context["source_root"]) != identity(forward.context["target_root"])
                or identity(context["target_root"]) != identity(forward.context["source_root"])):
            raise SyncError("仓库在生成反向预览时改变，请重新扫描。")
        context.update(base_pair_id=context["pair_id"],
                       base_reverse_pair_id=context["reverse_pair_id"], mode=SYNC_MODE_MIRROR)
        source_entries = forward.context["target_entries"]
        target_entries = forward.context["source_entries"]
        target_names = {_key(path): path for path in target_entries}
        context.update(source_entries=source_entries, target_entries=target_entries,
                       target_names=target_names, protected_target_directories=set(),
                       source_proofs=forward.context["target_proofs"],
                       target_proofs=forward.context["source_proofs"])
        if not defer_final:
            context["validated"] = True
        backward.context = context
        backward.source_groups = frozenset(backward.vaults.owner(n) for n in source_entries)
        backward.pair_id = context["pair_id"]
        backward.source_empty = not source_entries
        comparison = {_key(item.relative_path): item for item in forward.items
                      if item.action in ("skip", "update")}
        source_keys = {_key(path) for path in source_entries}
        for relative, src in sorted(source_entries.items()):
            _cancelled(cancel)
            target_name = target_names.get(_key(relative))
            dst = target_entries.get(target_name)
            if dst is None:
                if src["kind"] == "file" and _stage_name(relative):
                    backward.items.append(_unverified_stage(backward, relative, src["size"]))
                    continue
                backward.items.append(PlanItem("mkdir" if src["kind"] == "dir" else "add",
                                               relative, src["size"], "目标中不存在"))
                continue
            if os.name == "nt" and relative.rsplit("/", 1)[-1] != target_name.rsplit("/", 1)[-1]:
                backward.items.append(PlanItem("rename", relative, reason="统一文件名大小写，无需复制内容"))
            if src["kind"] == "file":
                item = comparison[_key(relative)]
                backward.items.append(PlanItem(item.action, relative, src["size"], item.reason))
        for relative, dst in sorted(target_entries.items()):
            if _key(relative) not in source_keys:
                backward.items.append(PlanItem("rmdir" if dst["kind"] == "dir" else "delete",
                                               relative, dst["size"], "源端已不存在"))
        return forward, backward

    def _target_expected(self, plan: SyncPlan, relative: str) -> dict | None:
        if hasattr(self, "_execution_target_states"):
            return self._execution_target_states.get(_key(relative))
        actual_name = plan.context["target_names"].get(_key(relative), relative)
        return plan.context["target_entries"].get(actual_name)

    def _start_copy(self, plan: SyncPlan, item: PlanItem, store: BaselineStore,
                    cancel: threading.Event | _CombinedCancel | None,
                    root_checkpoint: Callable[[bool], None],
                    executor: ThreadPoolExecutor | None, *, create_only: bool = False,
                    source_digest=None, parent_state=None) -> _PendingCopy:
        """Validate and register one temp before its inline or dispatched write."""
        relative = item.relative_path
        if _stage_name(relative):
            raise SyncError(f"来源中的中断暂存文件需要人工检查：{relative}")
        expected = plan.context["source_entries"][relative]
        dst_path, target_state = checked_child_snapshot(plan.target, relative)
        target_expected = self._target_expected(plan, relative)
        if target_state != target_expected:
            raise FileChanged(dst_path, f"复制前目标文件已改变，请重新分析差异：{dst_path}")
        root_checkpoint(False)
        cleanup_root = plan.context.get("write_target_root", plan.context["target_root"])
        parent_name = relative.rpartition("/")[0]
        if parent_state is None:
            parent_state = self._target_expected(plan, parent_name) if parent_name else cleanup_root
        cleanup_parent = identity(parent_state)
        parent_path = os.path.dirname(dst_path)
        with _hold_copy_location(plan, cleanup_root, parent_path, cleanup_parent):
            temp_fd, temp_path = tempfile.mkstemp(prefix=".obmanage-", suffix=".tmp", dir=native(parent_path))
        pending: _PendingCopy | None = None
        try:
            descriptor_state = os.fstat(temp_fd)
            temp_identity = ("file", descriptor_state.st_dev, descriptor_state.st_ino)
            # Bind ownership to the object returned by mkstemp, not merely to
            # whatever may occupy its pathname a moment later.
            if identity(snapshot(temp_path)) != temp_identity:
                raise SyncError(f"复制暂存文件在登记前已被替换：{relative}")
            pending = _PendingCopy(
                item=item,
                expected=expected,
                target_expected=target_expected,
                plan=plan,
                cleanup_root=cleanup_root,
                cleanup_parent=cleanup_parent,
                source_path="",
                target_path=dst_path,
                temp_path=temp_path,
                temp_identity=temp_identity,
                temp_fd=temp_fd,
                create_only=create_only,
            )
            proof = plan.context.get("source_proofs", {}).get(_key(relative))
            expectation = _stage_expectation(plan, temp_path, expected["size"], source_digest or (proof and proof.digest),
                                             root=identity(cleanup_root), parent=cleanup_parent)
            store.register_temp(plan.pair_id, temp_path, temp_identity, expectation=expectation)
            if executor is None:
                # A small same-volume copy has no I/O to overlap. Keep identical
                # ownership and verification paths, without a thread round trip.
                written = self._write_copy_temp(pending, cancel)
                pending.future = Future()
                pending.future.set_result(written)
            else:
                pending.future = executor.submit(copy_context().run, self._write_copy_temp, pending, cancel)
            return pending
        except BaseException:
            if pending is not None:
                self._cleanup_pending_copy(pending, store)
            else:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
                # Ownership was never established. Leave an identifiable residue for review.
            raise

    @staticmethod
    @measured("source_to_stage")
    def _write_copy_temp(pending: _PendingCopy,
                         cancel: threading.Event | _CombinedCancel | None) -> tuple[int, str, int]:
        """Write and hash a source; small same-volume files may run inline."""
        relative = pending.item.relative_path
        descriptor = pending.temp_fd
        if descriptor is None:
            raise SyncError(f"复制暂存文件未正确打开：{relative}")
        pending.temp_fd = None
        try:
            output_stream = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)
            raise
        with output_stream as output:
            source_path, source_state = checked_child_snapshot(
                pending.plan.source, relative
            )
            pending.source_path = source_path
            if source_state != pending.expected:
                raise FileChanged(source_path,
                    f"复制前源文件已改变，请重新分析差异：{source_path}"
                )
            with open(native(source_path), "rb") as source:
                count("copy_started_files")
                opened = os.fstat(source.fileno())
                expected = pending.expected
                if (opened.st_ino, opened.st_dev, opened.st_size, opened.st_mtime_ns) != (
                        expected["inode"], expected["device"], expected["size"], expected["mtime_ns"]):
                    raise FileChanged(source_path, f"打开源文件时文件已改变：{relative}")

                def remember_progress(copied_bytes: int) -> None:
                    pending.written_bytes = copied_bytes

                copied, digest = copy_stream_and_hash(
                    source,
                    output,
                    expected["size"],
                    check_cancel=lambda: _cancelled(cancel),
                    progress=remember_progress,
                )
                count("copy_hashes")
                finished = os.fstat(source.fileno())
                if (finished.st_size, finished.st_mtime_ns, finished.st_ctime_ns) != (
                        opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
                    raise FileChanged(source_path, f"复制期间源文件发生变化：{relative}")
                source_atime_ns = finished.st_atime_ns
            # Closing flushes Python's buffer before the write-back hash. The
            # registered temp remains the only target-side object touched.
        return copied, digest, source_atime_ns

    @staticmethod
    def _emit_copy_write_progress(pending: _PendingCopy, progress: ProgressCallback,
                                  result: SyncResult, total_copy_bytes: int,
                                  total_copy_files: int) -> None:
        expected_size = pending.expected["size"]
        copy_budget = expected_size // 2
        logical = (pending.written_bytes * copy_budget // expected_size
                   if expected_size else 0)
        _emit(
            progress,
            "copy",
            relative_path=pending.item.relative_path,
            message="正在复制并校验",
            completed_bytes=result.copied_bytes + logical,
            total_bytes=total_copy_bytes,
            completed_files=result.copied_files,
            total_files=total_copy_files,
            stage=SyncStage.COPY, work_bytes=pending.written_bytes, work_total=expected_size,
            byte_scope="本文件",
        )

    def _await_copy_temp(self, pending: _PendingCopy,
                         cancel: threading.Event | None, progress: ProgressCallback,
                         result: SyncResult, *, total_copy_bytes: int,
                         total_copy_files: int) -> None:
        """Join a source write while keeping progress and cancellation responsive."""
        assert pending.future is not None
        while True:
            try:
                copied, digest, source_atime_ns = pending.future.result(
                    timeout=HASH_PROGRESS_INTERVAL
                )
                break
            except TimeoutError:
                _cancelled(cancel)
                self._emit_copy_write_progress(
                    pending, progress, result, total_copy_bytes, total_copy_files
                )
        pending.copied = copied
        pending.digest = digest
        pending.source_atime_ns = source_atime_ns
        pending.written_bytes = copied
        # Emit before the stable-path check so a callback-triggered source
        # mutation or cancellation is observed just as it was in serial copy.
        self._emit_copy_write_progress(
            pending, progress, result, total_copy_bytes, total_copy_files
        )
        _cancelled(cancel)
        _require_state(pending.source_path, pending.expected, "复制期间源文件已改变")
        if copied != pending.expected["size"]:
            raise SyncError(f"复制的文件大小不符：{pending.item.relative_path}")
        pending.temp_state = snapshot(pending.temp_path)

    def _verify_commit_copy(self, plan: SyncPlan, pending: _PendingCopy,
                            store: BaselineStore, cancel: threading.Event | None,
                            progress: ProgressCallback, result: SyncResult,
                            root_checkpoint: Callable[[bool], None], *,
                            total_copy_bytes: int, total_copy_files: int) -> dict:
        """Read back, atomically replace, and publish one staged file."""
        relative = pending.item.relative_path
        expected = pending.expected
        settings = plan.context.get("settings_recheck")
        temp_path = pending.temp_path
        temp_state = pending.temp_state
        if temp_state is None:
            raise SyncError(f"写入后的暂存文件已消失：{relative}")
        source_proof = plan.context.get("source_proofs", {}).get(_key(relative))
        if source_proof is not None:
            if pending.digest != source_proof.digest:
                raise FileChanged(pending.source_path, f"待复制的来源内容与预览不同：{relative}")
            count("digest_matches")
        copy_budget = expected["size"] // 2
        verify_budget = expected["size"] - copy_budget

        def verify_progress(event: Progress) -> None:
            logical = copy_budget
            if expected["size"]:
                logical += event.completed_bytes * verify_budget // expected["size"]
            _emit(
                progress,
                "copy",
                relative_path=relative,
                message="正在复制并校验",
                completed_bytes=result.copied_bytes + logical,
                total_bytes=total_copy_bytes,
                completed_files=result.copied_files,
                total_files=total_copy_files,
                stage=SyncStage.VERIFY, work_bytes=event.completed_bytes, work_total=expected["size"],
                byte_scope="本文件",
            )

        owner = (open_windows_stage(temp_path, pending.temp_identity) if pending.create_only
                 else nullcontext((None, None)))
        with _hold_copy_location(plan, pending.cleanup_root, os.path.dirname(pending.target_path),
                                 pending.cleanup_parent), owner as (stage, handle):
            if identity(temp_state) != pending.temp_identity:
                raise SyncError(f"写入后的暂存文件已被替换：{relative}")
            with phase("staged_sha256", tallies=("hash_bytes",)), sync_progress.HASH_CHANNEL.set("staged"):
                if _hash_file(temp_path, temp_state, cancel, verify_progress, relative,
                              **({"stage": stage} if pending.create_only else {})) != pending.digest:
                    raise SyncError(f"写入后内容校验失败：{relative}")
                count("digest_matches")
            # Copy only timestamps; carrying a read-only mode onto a staging
            # file would complicate cancellation cleanup and future overwrites.
            with phase("set_timestamps"):
                if pending.create_only:
                    set_windows_stage_times(handle, pending.source_atime_ns, expected["mtime_ns"])
                else:
                    _require_state(temp_path, temp_state, "回读后的暂存文件已改变")
                    os.utime(temp_path, ns=(pending.source_atime_ns, expected["mtime_ns"]))
            staged_state = snapshot(temp_path)
            sync_progress.begin(SyncStage.PUBLISH, "target", "复核并发布目标文件")
            _cancelled(cancel)
            root_checkpoint(False)
            checked_target, target_state = checked_child_snapshot(plan.target, relative)
            if checked_target != pending.target_path or target_state != pending.target_expected:
                raise FileChanged(pending.target_path, f"提交前目标文件已改变，请重新分析差异：{pending.target_path}")
            _verify_reviewed_target(plan, relative, checked_target, target_state, cancel)
            root_checkpoint(False)
            _require_state(pending.source_path, expected, "提交前源文件已改变")
            with phase("atomic_publish"):
                _require_state(temp_path, staged_state, "提交前暂存文件已改变")
                if pending.create_only:
                    publish_windows_stage(handle, pending.target_path)
                elif pending.target_expected is None:
                    _publish_new_file(temp_path, native(pending.target_path))
                else:
                    _mutate_target_file(
                        pending.target_path,
                        pending.target_expected,
                        "提交前目标文件已改变",
                        lambda: os.replace(temp_path, native(pending.target_path)),
                        _WINDOWS_REPLACE_READONLY_ERRORS,
                    )
        count("published_files")
        count("published_bytes", pending.copied)
        result.copied_files += 1
        result.copied_bytes += pending.copied
        dst_state = snapshot(pending.target_path)
        if (dst_state is None or dst_state["kind"] != "file"
                or dst_state["size"] != pending.copied):
            raise SyncError(f"提交后目标文件发生变化：{relative}")
        # FAT-family filesystems can issue a new file ID when a directory
        # entry is renamed. Verify the stable final path by content before
        # accepting any identity or timestamp change.
        observer = plan.context.get("content_observers", {}).get("target")
        grant = observer.watch_file(relative, pending.target_path) if observer is not None else None
        dst_version = (file_version(pending.target_path, dst_state, plan.context["target_volume"])
                       if source_proof is not None else None)
        with phase("postwrite_recheck", tallies=("hash_bytes",)):
            if (source_proof is not None or identity(dst_state) != identity(staged_state)
                    or dst_state["mtime_ns"] != staged_state["mtime_ns"]):
                if _hash_file(pending.target_path, dst_state, cancel, progress, relative) != pending.digest:
                    raise SyncError(f"提交后目标文件发生变化：{relative}")
                count("digest_matches")
                if observer is not None:
                    observer.remember(relative, dst_state, pending.digest, grant, dst_version)
        if settings is not None and relative in settings.digests:
            _, current = checked_child_snapshot(plan.source, relative)
            if current != expected:
                if not settings.accepts("source", relative, expected, current, cancel, partial(_hash_side, "source")):
                    raise SyncError(f"提交后源文件已改变：{relative}")
                plan.context["source_entries"][relative] = expected = current
        else:
            _require_state(pending.source_path, expected, "提交后源文件已改变")
        baseline_source, baseline_target = expected, dst_state
        if source_proof is not None:
            target_proof = FileEvidence(dst_version, pending.digest)
            plan.context["target_proofs"][_key(relative)] = target_proof
            baseline_source, baseline_target = source_proof.baseline(expected), target_proof.baseline(dst_state)
        with phase("copy_baseline"):
            if settings is not None and relative in settings.pending:
                store.unregister_temp(temp_path)
            else:
                store.finalize_copy(
                    plan.pair_id, relative, baseline_source, baseline_target, pending.digest, temp_path,
                )
                if (agreement := plan.context.get("agreement")) is not None:
                    agreement.digests[relative] = pending.digest
        pending.temp_path = ""
        _emit(
            progress,
            "copied",
            relative_path=relative,
            message="正在复制并校验",
            completed_bytes=result.copied_bytes,
            total_bytes=total_copy_bytes,
            completed_files=result.copied_files,
            total_files=total_copy_files,
            stage=SyncStage.PUBLISH,
        )
        return dst_state

    @staticmethod
    def _cleanup_pending_copy(pending: _PendingCopy, store: BaselineStore) -> None:
        """Remove only the exact registered temp after its writer has stopped."""
        if pending.future is not None and not pending.future.done():
            try:
                pending.future.result()
            except BaseException:
                pass
        if pending.temp_fd is not None:
            try:
                os.close(pending.temp_fd)
            except OSError:
                pass
            pending.temp_fd = None
        temp_path = pending.temp_path
        if not temp_path:
            return
        try:
            revalidate_roots(pending.plan.context, target_root=pending.cleanup_root)
            assert_plain_chain(os.path.dirname(canonical(temp_path)))
            if not pending.cleanup_parent or identity(snapshot(os.path.dirname(temp_path))) != pending.cleanup_parent:
                return
            if identity(snapshot(temp_path)) == pending.temp_identity:
                if os.name == "nt":
                    discard_windows_stage(temp_path, pending.temp_identity)
                else:
                    os.unlink(temp_path)
            if snapshot(temp_path) is None:
                store.unregister_temp(temp_path)
        except (OSError, SyncError, sqlite3.Error):
            pass

    def copy_observed_file(self, plan, item, store, cancel, progress, result,
                           check_target, source_digest, *, parent_state):
        """Commit one live change with the same registered staging and readback as mirror."""
        pending = self._start_copy(plan, item, store, cancel, lambda _: revalidate_roots(plan.context), None,
                                   source_digest=source_digest, parent_state=parent_state)
        try:
            totals = dict(total_copy_bytes=result.copied_bytes + item.size,
                          total_copy_files=result.copied_files + 1)
            self._await_copy_temp(pending, cancel, progress, result, **totals)
            if pending.digest != source_digest:
                raise SyncError(f"暂存期间来源内容已改变：{item.relative_path}")
            return self._verify_commit_copy(plan, pending, store, cancel, progress, result,
                                            lambda _: check_target(), **totals)
        finally:
            self._cleanup_pending_copy(pending, store)

    def _copy_reviewed_setting(self, plan, item, store, cancel, progress, result, root_checkpoint,
                               expected_targets, total_bytes, total_files):
        """Retry just this staged file once if a save races with the copy."""
        settings = plan.context["settings_recheck"]
        name = item.relative_path
        totals = dict(total_copy_bytes=total_bytes, total_copy_files=total_files)
        for attempt in range(2):
            pending = None
            copied_before = result.copied_files
            try:
                pending = self._start_copy(plan, item, store, cancel, root_checkpoint, None)
                self._await_copy_temp(pending, cancel, progress, result, **totals)
                if pending.digest != settings.digests[name][0]:
                    settings.pending[name] = "来源内容与预览不同"
                    return
                state = self._verify_commit_copy(plan, pending, store, cancel, progress, result,
                                                 root_checkpoint, **totals)
                expected_targets[_key(name)] = state
                settings.published(name, pending.digest)
                return
            except (FileChanged, OSError) as exc:
                if result.copied_files != copied_before:
                    raise
                root_checkpoint(True)
                rebound = False
                endpoints = []
                for side, entries, key in (("source", plan.context["source_entries"], name),
                                           ("target", expected_targets, _key(name))):
                    path, observed = checked_child_snapshot(getattr(plan, side), name)
                    endpoints.append(path)
                    before = entries.get(key)
                    if before != observed:
                        if not settings.accepts(side, name, before, observed, cancel, partial(_hash_side, side)):
                            raise
                        entries[key] = observed
                        rebound |= isinstance(exc, FileChanged) and path == exc.path
                if isinstance(exc, OSError) and sharing_violation(exc, endpoints, delete_target=endpoints[1]):
                    settings.pending[name] = "文件被占用"
                    return
                if isinstance(exc, FileChanged) and exc.path in endpoints and name in settings.pending:
                    return
                if not rebound:
                    raise
                if attempt:
                    settings.pending[name] = "复制期间连续保存"
                    return
            finally:
                if pending is not None:
                    self._cleanup_pending_copy(pending, store)

    def _verify_target(self, plan: SyncPlan, expected: dict[str, dict],
                       cancel: threading.Event | None) -> None:
        scanned, _excluded = _scan(
            plan.target, cancel, sync_progress.callback(), mode=plan.context["mode"]
        )
        if len(scanned) != len(expected):
            raise SyncError("目标目录在同步期间出现或丢失了项目，请重新分析差异。")
        settings = plan.context.get("settings_recheck")
        # The scanner rejects colliding names. Equal counts and a match for every
        # observed key establish the full set without duplicating either inventory.
        observer = plan.context.get("content_observers", {}).get("target")
        if observer is not None:
            observer.refresh_generation(plan.target, plan.context["target_volume"])
        versions = _parallel_versions(plan, "target", scanned, cancel, reviewed=True)
        for index, (relative, current) in enumerate(scanned.items()):
            sync_progress.checkpoint(relative, index, len(scanned), "核对目标最终清单")
            state = expected.get(_key(relative))
            if state is None:
                raise SyncError("目标目录在同步期间出现或丢失了项目，请重新分析差异。")
            matches = identity(current) == identity(state) if state["kind"] == "dir" else current == state
            if not matches:
                if settings is not None and settings.accepts("target", relative, state, current, cancel, _hash_file):
                    expected[_key(relative)] = current
                else:
                    raise SyncError(f"目标项目在同步期间发生变化，请重新分析差异：{relative}")
            _cancelled(cancel)
            leases = plan.context.get("verified_target_leases")
            if leases is None or not leases.intact(relative):
                _check_file_content(plan, "target", relative, current, cancel, observed_versions=versions)
        self._require_target_names(plan, scanned)
        plan.context["final_target_inventory"] = scanned, _excluded
        if (agreement := plan.context.get("agreement")) is not None:
            agreement.inventories = plan.context["source_entries"], scanned

    @staticmethod
    def _require_target_names(plan: SyncPlan, entries: dict[str, dict]) -> None:
        protected = plan.context.get("protected_target_directories", set())
        settings = plan.context.get("settings_recheck")
        missing_pending = set()
        if settings and settings.pending:
            missing_pending = {n for n in settings.pending if _key(n) not in plan.context["target_names"]}
        scope = plan.context.get("vault_scope")
        if scope is not None:
            # A shared ancestor can retain its target spelling to protect a deselected subtree.
            names = {path_key(n): n.rpartition("/")[2] for n in entries}
            for name in plan.context["source_entries"]:
                if (name not in missing_pending and scope.includes(name, "rename")
                        and not _inside_protected_directory(_key(name), protected)
                        and names.get(path_key(name)) != name.rpartition("/")[2]):
                    raise SyncError(f"目标文件名与所选预览不同，请重新分析差异：{name}")
            return
        for source_name in plan.context["source_entries"]:
            if (source_name not in entries and source_name not in missing_pending
                    and not _inside_protected_directory(_key(source_name), protected)):
                raise SyncError(f"目标文件名的大小写与源端不同，请重新分析差异：{source_name}")

    def _rename(self, plan: SyncPlan, item: PlanItem, expected: dict[str, dict],
                target_root: dict, cancel: threading.Event | None,
                progress: ProgressCallback, result: SyncResult) -> None:
        _cancelled(cancel)
        relative = item.relative_path
        revalidate_roots(plan.context, target_root=target_root)
        source_path = checked_child(plan.source, relative)
        _require_state(source_path, plan.context["source_entries"][relative], "重命名前源项目已改变")
        old_name = plan.context["target_names"][_key(relative)]
        old_path = checked_child(plan.target, old_name)
        new_path = checked_child(plan.target, relative)
        state = expected[_key(relative)]
        # Parent renames may have changed a directory's mtime. Its identity is
        # the invariant; files must still match the full snapshot.
        if state["kind"] == "dir":
            if identity(snapshot(old_path)) != identity(state) or identity(snapshot(new_path)) != identity(state):
                raise SyncError(f"重命名前目标文件夹已改变：{relative}")
        else:
            _require_state(old_path, state, "重命名前目标文件已改变")
            _require_state(new_path, state, "重命名前目标文件已改变")
            _check_file_content(plan, "target", old_name, state, cancel, force=True)
        os.rename(native(old_path), native(new_path))
        # exFAT can report success for a case-only rename while preserving the
        # old spelling. Use a unique sibling only when enumeration proves that
        # happened; never delete/replace the original to achieve a name change.
        parent = os.path.dirname(new_path)
        desired = os.path.basename(new_path)
        with scandir(native(parent)) as entries:
            exact = any(entry.name == desired for entry in entries)
        if not exact:
            _require_state(old_path, state, "大小写改名前目标项目已改变")
            # exFAT derives IDs from directory-entry positions. A longer name
            # may relocate that entry, so keep the hop no longer than the old
            # leaf (also no longer in UTF-16 units) and require stable identity.
            temporary = ""
            for _ in range(64):
                candidate = os.path.join(parent, uuid.uuid4().hex[:min(12, len(os.path.basename(old_path)))])
                if snapshot(candidate) is None:
                    temporary = candidate
                    break
            if not temporary:
                raise SyncError("大小写改名临时路径已被占用，请重新分析。")
            os.rename(native(old_path), native(temporary))
            try:
                if identity(snapshot(temporary)) != identity(state):
                    raise SyncError("大小写改名期间目标身份已改变")
                revalidate_roots(plan.context, target_root=target_root)
                assert_plain_chain(parent)
                if snapshot(new_path) is not None:
                    raise SyncError("大小写改名期间目标名称被其他程序占用")
                os.rename(native(temporary), native(new_path))
            except (OSError, SyncError) as exc:
                # No cancellation point between the two moves. On failure,
                # restore only our still-identical object into a vacant name.
                try:
                    revalidate_roots(plan.context, target_root=target_root)
                    assert_plain_chain(parent)
                    if (identity(snapshot(temporary)) == identity(state)
                            and snapshot(old_path) is None):
                        os.rename(native(temporary), native(old_path))
                except (OSError, SyncError):
                    pass
                raise SyncError(f"大小写改名未完成：{relative}；请检查原位置及 {temporary}。{exc}") from exc
        after = snapshot(new_path)
        if identity(after) != identity(state) or (state["kind"] == "file" and
                (after["size"], after["mtime_ns"]) != (state["size"], state["mtime_ns"])):
            raise SyncError(f"重命名期间目标项目已改变：{relative}")
        expected[_key(relative)] = after
        result.renamed_items += 1
        _emit(progress, "rename", relative_path=relative, message="已统一文件名大小写，无需复制内容")

    def _recover_temps(self, plan: SyncPlan, store: BaselineStore, deletions: list[PlanItem],
                       expected: dict[str, dict], result: SyncResult,
                       cancel: threading.Event | None, progress: ProgressCallback,
                       registered: list[tuple[str, tuple]]) -> list[PlanItem]:
        """Free crash-left staging space only after the complete preview is checked."""
        planned = {_key(item.relative_path): item for item in deletions if item.action == "delete"}
        recovered: set[str] = set()
        records = {_key(canonical(p)): (ident, check) for p, ident, check in store.stage_records(plan.pair_id)}
        for recorded_path, recorded_identity in registered:
            _cancelled(cancel)
            path = canonical(recorded_path)
            try:
                relative = os.path.relpath(path, plan.target).replace("\\", "/")
                key = _key(relative)
                item = planned.get(key)
                if item is None or not _stage_name(path):
                    continue
                safe_path = checked_child(plan.target, item.relative_path)
                if os.path.normcase(path) != os.path.normcase(safe_path):
                    continue
                revalidate_roots(plan.context)
                if checked_child_snapshot(plan.source, item.relative_path)[1] is not None:
                    raise SyncError(f"源端出现了暂存文件，已停止清理：{item.relative_path}")
                state = snapshot(safe_path)
                if identity(state) != recorded_identity or state != expected[key]:
                    continue
                observer = plan.context.get("content_observers", {}).get("target")
                if observer is not None:
                    observer.release_file(item.relative_path)
                owner = open_windows_stage(safe_path, recorded_identity) if os.name == "nt" else nullcontext((None, None))
                with owner as (stream, handle):
                    digest = _hash_file(safe_path, state, cancel, progress, item.relative_path, stage=stream)
                    proof = plan.context.get("target_proofs", {}).get(key)
                    if ((proof is not None and proof.digest != digest)
                            or not _stage_matches(plan, path, state, digest, records.get(_key(path)))):
                        continue
                    revalidate_roots(plan.context)
                    if checked_child_snapshot(plan.source, item.relative_path)[1] is not None:
                        raise SyncError(f"源端重新出现暂存文件，已停止清理：{item.relative_path}")
                    _require_state(safe_path, state, "中断暂存文件已改变")
                    _cancelled(cancel)
                    if handle is not None:
                        discard_stage_handle(handle)
                    else:
                        os.unlink(native(safe_path))
                result.deleted_files += 1
                result.deleted_paths.append(item.relative_path)
                store.unregister_temp(recorded_path)
                expected.pop(key)
                recovered.add(key)
                _emit(progress, "delete", relative_path=item.relative_path,
                      message="已清理上次中断留下的已登记暂存文件")
            except ValueError:
                continue
        return [item for item in deletions if _key(item.relative_path) not in recovered]

    def _check_plan_scope(self, plan: SyncPlan, cancel: threading.Event | None) -> None:
        _cancelled(cancel)
        if not self.prepared(plan) or not plan.can_execute:
            raise SyncError("当前预览存在错误或不完整，请重新分析差异。")
        if not plan.context.get("validated"):
            self._execution_candidate = None
        context = plan.context
        if ((plan.source, plan.target, plan.pair_id, plan.mode)
                != (context["source"], context["target"], context["pair_id"], context["mode"])):
            raise SyncError("预览路径已改变，请重新分析差异。")
        self._check_state_location(plan.source, plan.target)

    def _validate_plan(self, plan: SyncPlan, cancel: threading.Event | None,
                       progress: ProgressCallback, source_cache=None, target_cache=None) -> dict[str, dict]:
        """Observe both current inventories after checking scope and preparing local state."""
        context = plan.context
        sync_progress.begin(SyncStage.ROOTS)
        revalidate_roots(context)
        for key, label in (("source", "源"), ("target", "目标")):
            root = getattr(plan, key)
            capture = source_cache if key == "source" else target_cache
            sync_progress.begin(SyncStage.INVENTORY, key)
            entries, excluded = _scan_side("preflight_" + key, root, cancel, progress, mode=plan.mode,
                                           capture=capture)
            _check_inventory(plan, key, context[key + "_entries"], entries, cancel,
                             f"{label}目录在预览后发生变化，请重新分析差异。")
            if key == "source":
                context["source_excluded"] = excluded
            if key == "target" and excluded:
                protected = _protected_directory_keys(excluded)
                if any(item.action in ("rename", "rmdir") and _key(item.relative_path) in protected
                       for item in plan.items):
                    raise SyncError("预览中将改名或删除的目标目录现含视频，请重新分析差异。")
        revalidate_roots(context)
        context["validated"] = True
        if history := context.get("preview_history"):
            history.mark_checked(plan)
        if target_cache is not None:
            context["verified_target_leases"] = target_cache
        return entries

    def validate_plan(self, plan: SyncPlan, *, cancel: threading.Event | None = None,
                      progress: ProgressCallback = None, report_pending=False) -> dict[str, str] | None:
        """Validate without writing either endpoint. Report busy settings for desktop no-op checks."""
        if not self._lock.acquire(blocking=False):
            raise SyncError("已有同步任务运行中。")
        try:
            with phase("execute_preflight"):
                self._check_plan_scope(plan, cancel)
                working = _settings_execution_plan(plan, allow_pending=report_pending)
                working.context["verification_progress"] = progress
                history = working.context.get("preview_history")
                read_bytes = {"source": 0, "target": 0}
                started = time.monotonic()
                with _COMPARISON_BYTES.set((read_bytes, threading.Lock())):
                    target_entries = self._validate_plan(working, cancel, progress)
                plan.analysis_summary = (f"写前复核 {time.monotonic() - started:.1f} 秒"
                                         f"（正文读取来源 {format_bytes(read_bytes['source'])}、"
                                         f"目标 {format_bytes(read_bytes['target'])}）")
                if history:
                    plan.items = working.items
                    plan.context["target_proofs"] = working.context["target_proofs"]
                    if retained := working.counts["baseline"]:
                        plan.analysis_summary += f"，沿用记录 {retained:,} 个文件"
                settings = working.context.get("settings_recheck")
                if settings and settings.pending:
                    if not report_pending:
                        raise SyncError(f"配置仍待核对：{min(settings.pending)}")
                    store = BaselineStore(self.state_dir)
                    try:
                        _forget_pending(store, plan, settings.pending)
                    finally:
                        store.close()
                    return settings.pending
                plan.context["validated"] = True
                if (agreement := working.context.get("agreement")) is not None:
                    agreement.inventories = working.context["source_entries"], target_entries
                return {} if report_pending else None
        finally:
            self._lock.release()

    @staticmethod
    def require_new_target(plan: SyncPlan) -> None:
        """A first-copy plan must publish exactly the entire ordinary source tree."""
        context = plan.context
        entries = context["source_entries"]
        actions = {item.relative_path: (item.action, item.size) for item in plan.items}
        if (os.name != "nt" or plan.mode != SYNC_MODE_MIRROR
                or context["target_root"] is not None or context["target_entries"]
                or plan.excluded_source_files or plan.excluded_target_files
                or any(state["kind"] not in ("file", "dir") for state in entries.values())
                or len(actions) != len(plan.items)
                or actions != {name: ("mkdir" if state["kind"] == "dir" else "add", state["size"])
                               for name, state in entries.items()}):
            raise SyncError("首次复制只接受不存在的目标和完整的新增计划。")

    def execute(self, plan: SyncPlan, *, allow_empty: bool = False, create_only: bool = False,
                cancel: threading.Event | None = None, progress: ProgressCallback = None) -> SyncResult:
        started = time.monotonic()
        result = SyncResult(status="failed", selected_vaults=plan.selected_vaults)
        if not self._lock.acquire(blocking=False):
            result.errors.append("已有同步任务运行中。")
            return result
        store: BaselineStore | None = None
        settings = None
        pinned = ExitStack()
        write_started = final_started = None
        preflight_complete = False
        preflight_bytes = {"source": 0, "target": 0}
        try:
            with phase("execute_preflight"):
                self._check_plan_scope(plan, cancel)
                plan = _settings_execution_plan(plan, allow_pending=True, check_settings=not create_only)
                context = plan.context
                context["verification_progress"] = progress
                settings = context.get("settings_recheck")
                if create_only:
                    self.require_new_target(plan)
                    if allow_empty:
                        raise SyncError("首次复制不能授权清空目标。")
                deletions = [item for item in plan.items if item.action in ("delete", "rmdir")]
                if plan.source_empty and deletions and not allow_empty:
                    raise SyncError("源目录为空。清空目标前必须在界面手动确认。")
                # Open/read application state outside both vaults before sampling either endpoint.
                store = BaselineStore(self.state_dir)
                registered = store.temps(plan.pair_id)
                counts = plan.counts
                writes_before_delete = any(counts[action] for action in ("add", "update", "rename", "mkdir"))
                preflight_is_predelete = (bool(deletions) and context["target_root"] is not None
                                          and not registered and not writes_before_delete)
                if preflight_is_predelete:
                    # The next vault operation is deletion. Check the same spelling rule as
                    # the ordinary pre-delete barrier, then verify these exact live manifests.
                    self._require_target_names(plan, context["target_entries"])
                source_cache = SourceRecheck.for_plan(plan)
                if source_cache is not None:
                    source_cache.content_leases = context.get("content_observers", {}).get("source")
                    pinned.callback(source_cache.close)
                target_observer = context.get("content_observers", {}).get("target")
                target_cache = (None if target_observer is not None and not target_observer.cache.disabled
                                else FileContentLeases.for_target(plan))
                if target_cache is not None:
                    pinned.callback(target_cache.close)
                with _COMPARISON_BYTES.set((preflight_bytes, threading.Lock())):
                    self._validate_plan(plan, cancel, progress, source_cache, target_cache)
            preflight_complete = True
            write_started = time.monotonic()
            checked_counts = plan.counts
            result.skipped_files = checked_counts["skip"]
            result.baseline_files = checked_counts["baseline"]
            expected_targets = {_key(path): state for path, state in context["target_entries"].items()}
            self._execution_target_states = expected_targets
            if registered and not (settings and settings.pending):
                deletions = self._recover_temps(plan, store, deletions, expected_targets, result,
                                                cancel, progress, registered)
            if any(i.action == "delete" and _stage_name(i.relative_path) for i in deletions):
                raise SyncError("中断暂存文件的登记、身份或正文无法核实。已保留现场，请重新预览。")
            copy_items = [item for item in plan.items if item.action in ("add", "update")
                          and not (settings and item.relative_path in settings.pending)]
            total_copy_bytes = sum(item.size for item in copy_items)
            total_copy_files = len(copy_items)
            settings_items = []
            if settings and settings.digests:
                settings_items = [item for item in copy_items if item.relative_path in settings.digests]
                copy_items = [item for item in copy_items if item.relative_path not in settings.digests]
            if total_copy_bytes:
                free = shutil.disk_usage(native(context["target_anchor"])).free
                if free < total_copy_bytes:
                    raise SyncError(f"目标磁盘空间不足：需要 {total_copy_bytes:,} 字节，可用 {free:,} 字节。")
            _cancelled(cancel)
            if context["target_root"] is None:
                revalidate_roots(context)
                with phase("target_mkdir"):
                    if create_only:
                        parent = os.path.dirname(plan.target)
                        pinned.enter_context(hold_windows_directory(parent, identity(snapshot(parent))))
                        revalidate_roots(context)
                        pinned.enter_context(hold_windows_directory(plan.target, create=True))
                    else:
                        os.makedirs(native(plan.target), exist_ok=False)
                count("created_directories")
            target_root = context["target_root"] or snapshot(plan.target)
            if not target_root or target_root["kind"] != "dir" or not target_root["inode"]:
                raise SyncError("无法核实目标根目录，请重新分析差异。")
            context["write_target_root"] = target_root
            result.target_root = target_root
            for item in sorted((item for item in plan.items if item.action == "rename"),
                               key=lambda item: (context["source_entries"][item.relative_path]["kind"] != "dir",
                                                 item.relative_path.count("/"), item.relative_path)):
                self._rename(plan, item, expected_targets, target_root, cancel, progress, result)
            for item in sorted((item for item in plan.items if item.action == "mkdir"),
                               key=lambda item: (item.relative_path.count("/"), item.relative_path)):
                _cancelled(cancel)
                revalidate_roots(context, target_root=target_root)
                directory = checked_child(plan.target, item.relative_path)
                if snapshot(directory) is not None:
                    raise SyncError(f"目标目录在预览后已出现：{item.relative_path}")
                with phase("target_mkdir"):
                    if create_only:
                        pinned.enter_context(hold_windows_directory(directory, create=True))
                    else:
                        os.mkdir(native(directory))
                count("created_directories")
                expected_targets[_key(item.relative_path)] = snapshot(directory)
            # The scans above can be long. Establish a fresh write-phase volume
            # and root checkpoint before the bounded copy loop starts.
            revalidate_roots(context, target_root=target_root)
            last_root_check = time.monotonic()
            last_root_check_file = 0
            started_copy_files = 0

            def root_checkpoint(force: bool = False) -> None:
                """Recheck stable roots at bounded file/time intervals.

                Individual paths and every ancestor remain checked for every
                file.  The comparatively expensive Windows volume serial call
                is repeated at most every 16 files or 250 ms, and is forced at
                every phase barrier.  A long-running single file therefore
                still gets a volume check immediately before replacement.
                """
                nonlocal last_root_check, last_root_check_file
                now = time.monotonic()
                full = (force or started_copy_files - last_root_check_file >= 16
                        or now - last_root_check >= 0.25)
                if full:
                    revalidate_roots(context, target_root=target_root)
                    last_root_check = now
                    last_root_check_file = started_copy_files

            copy_pool: ThreadPoolExecutor | None = None
            pipeline_abort = threading.Event()
            pending_copies: list[_PendingCopy] = []
            pipeline_cancel = _CombinedCancel(cancel, pipeline_abort)
            overlap_copy_and_verify = (
                context["source_volume"] != context["target_volume"]
            )

            def begin_copy(item: PlanItem) -> _PendingCopy:
                nonlocal started_copy_files, copy_pool
                _cancelled(pipeline_cancel)
                _emit(progress, "activity", relative_path=item.relative_path, stage=SyncStage.COPY, side="target",
                      message="准备暂存文件", work_total=item.size, byte_scope="本文件",
                      completed_files=result.copied_files, total_files=total_copy_files)
                started_copy_files += 1
                dispatch = overlap_copy_and_verify or item.size > 64 * 1024
                if dispatch and copy_pool is None:
                    copy_pool = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="obmanage-copy"
                    )
                pending = self._start_copy(
                    plan, item, store, pipeline_cancel, root_checkpoint,
                    copy_pool if dispatch else None,
                    **({"create_only": True} if create_only else {}),
                )
                pending_copies.append(pending)
                return pending

            with phase("copy_pipeline"):
                try:
                    if copy_items:
                        # Exactly one source writer may run ahead. While the main
                        # thread reads back the current target temp, that writer
                        # stages the next file. This overlaps independent source
                        # and target I/O without parallel commits or unbounded
                        # outstanding target mutations.
                        current = begin_copy(copy_items[0])
                        for index, item in enumerate(copy_items):
                            assert current.item is item
                            self._await_copy_temp(
                                current,
                                cancel,
                                progress,
                                result,
                                total_copy_bytes=total_copy_bytes,
                                total_copy_files=total_copy_files,
                            )
                            following = (
                                begin_copy(copy_items[index + 1])
                                if (overlap_copy_and_verify
                                    and index + 1 < len(copy_items)) else None
                            )
                            copied_state = self._verify_commit_copy(
                                plan,
                                current,
                                store,
                                cancel,
                                progress,
                                result,
                                root_checkpoint,
                                total_copy_bytes=total_copy_bytes,
                                total_copy_files=total_copy_files,
                            )
                            expected_targets[_key(item.relative_path)] = copied_state
                            pending_copies.remove(current)
                            if not overlap_copy_and_verify and index + 1 < len(copy_items):
                                following = begin_copy(copy_items[index + 1])
                            current = following
                finally:
                    pipeline_abort.set()
                    if copy_pool is not None:
                        copy_pool.shutdown(wait=True, cancel_futures=True)
                    for pending in pending_copies:
                        self._cleanup_pending_copy(pending, store)
                for item in settings_items:
                    started_copy_files += 1
                    self._copy_reviewed_setting(plan, item, store, cancel, progress, result, root_checkpoint,
                                                expected_targets, total_copy_bytes, total_copy_files)
            _cancelled(cancel)
            # A case-only rename retains content identity. Update its own and
            # descendant skip baselines before the final filesystem barrier so
            # a no-deletion run is still checked at the last meaningful step.
            if counts["rename"]:
                for item in (item for item in plan.items if item.action == "skip"):
                    if settings is not None and item.relative_path in settings.pending:
                        continue
                    key = _key(item.relative_path)
                    if context["target_names"][key] != item.relative_path:
                        state = expected_targets[key]
                        path = checked_child(plan.target, item.relative_path)
                        version = file_version(path, state, context["target_volume"])
                        _check_file_content(plan, "target", item.relative_path, state, cancel, force=True)
                        source_proof = context["source_proofs"][key]
                        target_proof = FileEvidence(version, source_proof.digest)
                        context["target_proofs"][key] = target_proof
                        store.save(plan.pair_id, item.relative_path,
                                   source_proof.baseline(context["source_entries"][item.relative_path]),
                                   target_proof.baseline(state), source_proof.digest)
            # No deletion at all unless all writes succeeded and the entire
            # source is still exactly the snapshot that was previewed.
            final_started = time.monotonic()
            closing_stage = SyncStage.BARRIER if deletions else SyncStage.FINALIZE
            sync_progress.begin(closing_stage, "source")
            with phase("final_barrier"):
                root_checkpoint(True)
                if preflight_is_predelete:
                    count("predelete_reused_preflight")
                else:
                    _require_current_source(plan, cancel, progress, "barrier_source",
                                            "源目录在同步期间发生变化，已停止删除；请重新分析差异。", source_cache)
                    with phase("barrier_target"):
                        sync_progress.begin(closing_stage, "target")
                        self._verify_target(plan, expected_targets, cancel)
            if settings is not None and settings.pending:
                result.pending_deletions = len(deletions)
                deletions = []
            if deletions:
                sync_progress.begin(SyncStage.DELETE, "target")
                with phase("delete_stage"):
                    ordered = sorted(
                            deletions,
                            key=lambda item: (
                                item.action == "rmdir", -item.relative_path.count("/")
                            ))
                    for index, item in enumerate(ordered):
                        _cancelled(cancel)
                        revalidate_roots(context, target_root=target_root)
                        relative = item.relative_path
                        if checked_child_snapshot(plan.source, relative)[1] is not None:
                            raise SyncError(f"源端重新出现此项目，已停止删除：{relative}")
                        target_path, actual = checked_child_snapshot(plan.target, relative)
                        expected = expected_targets[_key(relative)]
                        if item.action == "delete":
                            if actual != expected:
                                if not settings or not settings.accepts("target", relative, expected, actual,
                                                                        cancel, _hash_file):
                                    raise SyncError(f"待删除文件在预览后发生变化，已停止删除：{relative}")
                                if relative in settings.pending:
                                    result.pending_deletions = len(ordered) - index
                                    break
                                expected = actual
                            try:
                                _verify_reviewed_target(plan, relative, target_path, expected, cancel)
                                revalidate_roots(context, target_root=target_root)
                                if checked_child_snapshot(plan.source, relative)[1] is not None:
                                    raise SyncError(f"源端重新出现此项目，已停止删除：{relative}")
                                _mutate_target_file(
                                    target_path, expected, "待删除文件在预览后发生变化",
                                    lambda: os.unlink(native(target_path)), _WINDOWS_DELETE_READONLY_ERRORS)
                            except (OSError, FileChanged) as exc:
                                if not settings or relative not in settings.digests:
                                    raise
                                if isinstance(exc, OSError):
                                    if not sharing_violation(exc, [target_path], delete_target=target_path):
                                        raise
                                elif exc.path != target_path:
                                    raise
                                reason = "目标文件被占用" if isinstance(exc, OSError) else "删除前配置已变化"
                                settings.pending.setdefault(relative, reason)
                                result.pending_deletions = len(ordered) - index
                                break
                            result.deleted_files += 1
                            result.deleted_paths.append(relative)
                            store.remove(plan.pair_id, relative)
                        else:
                            if identity(actual) != identity(expected):
                                raise SyncError(f"待删除文件夹已被替换，已停止删除：{relative}")
                            # rmdir only removes an empty, individually checked folder.
                            # Unexpected files inserted by another program are retained.
                            os.rmdir(native(target_path))
                            result.deleted_dirs += 1
                            result.deleted_paths.append(relative + "/")
                        expected_targets.pop(_key(relative))
                        _emit(
                            progress,
                            "delete",
                            relative_path=relative,
                            message="已删除目标多余项目",
                            completed_bytes=result.copied_bytes,
                            total_bytes=total_copy_bytes,
                            completed_files=result.deleted_files + result.deleted_dirs,
                            total_files=len(deletions),
                        )
                with phase("post_delete_revalidation"):
                    sync_progress.begin(SyncStage.FINALIZE, "source")
                    _cancelled(cancel)
                    revalidate_roots(context, target_root=target_root)
                    _require_current_source(plan, cancel, progress, "post_delete_source",
                                            "同步结束时源目录发生变化，本次仅部分完成，请重新分析差异。", source_cache)
                    with phase("post_delete_target"):
                        sync_progress.begin(SyncStage.FINALIZE, "target")
                        self._verify_target(plan, expected_targets, cancel)
            sync_progress.begin(SyncStage.FINALIZE)
            revalidate_roots(context, target_root=target_root)
            if settings is not None and settings.pending:
                result.status = "pending"
            else:
                if "source_proofs" in context:
                    result.remaining_plan, retained = _verified_mirror_view(plan, cancel)
                    result.skipped_files += result.baseline_files - retained
                    result.baseline_files = retained
                result.status = "success"
            result.target_root = target_root
            _emit(progress, "done", message="等待下次同步活动配置" if result.status == "pending" else "镜像同步完成",
                  completed_bytes=result.copied_bytes,
                  total_bytes=total_copy_bytes)
        except SyncCancelled as exc:
            result.status = "cancelled"
            result.errors.append(str(exc))
        except (OSError, SyncError, ValueError, sqlite3.Error) as exc:
            result.status = "failed"
            result.failure_check = getattr(exc, "evidence_kind", None)
            result.preflight_failed = not preflight_complete
            result.errors.append(str(exc))
        finally:
            pinned.close()
            if store is not None:
                try:
                    if settings is not None and settings.pending:
                        result.pending_reasons = dict(settings.pending)
                        if result.skipped_files:
                            result.skipped_files -= sum(i.action == "skip" and i.relative_path in settings.pending
                                                        for i in plan.items)
                        _forget_pending(store, plan, settings.pending)
                except sqlite3.Error as exc:
                    result.status = "failed"
                    result.errors.append(str(exc))
                finally:
                    store.close()
            self.__dict__.pop("_execution_target_states", None)
            finished = time.monotonic()
            result.duration_seconds = finished - started
            timings = [f"写前复核 {(write_started or finished) - started:.1f} 秒"
                       f"（正文读取来源 {format_bytes(preflight_bytes['source'])}、目标 {format_bytes(preflight_bytes['target'])}）"]
            if write_started is not None:
                timings.append(f"准备与复制 {(final_started or finished) - write_started:.1f} 秒")
            if final_started is not None:
                timings.append(f"删除与结束复核 {finished - final_started:.1f} 秒")
            result.timing_summary = "，".join(timings) + "。"
            self._lock.release()
        return result


__all__ = ["SYNC_MODE_MIRROR", "SYNC_MODE_NO_VIDEO", "SyncEngine"]
