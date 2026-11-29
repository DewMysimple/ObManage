"""Human-directed, per-vault synchronization between two collections (no Qt)."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Mapping

from ..engine import SyncEngine, _require_manifest
from ..scanning.metrics import count, current as scan_metrics, phase, scan_task
from ..scanning.session import ScanSession
from ..scanning.collection import collect_collection
from ..store import BaselineStore
from contextlib import ExitStack
from ..models import Progress, SyncCancelled, SyncError, SyncPlan, SyncResult
from ..paths import (
    canonical, checked_child, overlapping_roots, revalidate_roots, snapshot,
    validate_roots, validate_state_separation,
)
from .deployment import DeploymentEngine
from .trash import TrashCleanupEngine

_TASK_LOCK = threading.Lock()
ProgressCallback = Callable[[Progress], None] | None


def _cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise SyncCancelled("操作已取消。")


@dataclass(frozen=True)
class VaultPair:
    key: str
    relative_path: str
    local_path: str
    portable_path: str
    local_plan: SyncPlan | None = None
    portable_plan: SyncPlan | None = None
    errors: tuple[str, ...] = ()

    def plan_for(self, source: str) -> SyncPlan | None:
        if source == "local":
            return self.local_plan
        if source == "portable":
            return self.portable_plan
        raise SyncError("必须逐仓库明确选择电脑或移动硬盘作为来源。")


@dataclass(frozen=True)
class IncrementalAnalysis:
    local_root: str
    portable_root: str
    pairs: tuple[VaultPair, ...]
    identical_count: int = 0
    issues: tuple[str, ...] = ()
    context: dict = field(default_factory=dict, repr=False)
    duration_seconds: float = 0.0
    deep: bool = False


@dataclass(frozen=True)
class VaultOutcome:
    key: str
    source: str
    target: str
    result: SyncResult


@dataclass
class IncrementalResult:
    status: str = "failed"
    outcomes: list[VaultOutcome] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def exclude_nested(pair, plan, excluded):
    prefix = "" if pair.key == "." else pair.key + "/"
    children = {name[len(prefix):] for name in excluded if name != pair.key and name.startswith(prefix)}
    if not children:
        return plan
    if not children <= {name.casefold() for name in plan.vaults.names}:
        raise SyncError(f"{pair.relative_path}：嵌套仓库边界与预览不一致，请重新扫描。")
    def included(key):
        name = key.casefold()
        while name:
            if name in children:
                return False
            name = name.rpartition("/")[0]
        return True
    selected = frozenset(key for key in plan.group_keys() if included(key))
    return plan.scoped_plan(selected)


def selected_plans(analysis: IncrementalAnalysis, choices: Mapping[str, str], *,
                   excluded=frozenset()) -> list[tuple[VaultPair, SyncPlan]]:
    """Resolve only explicit choices and reject overlapping write/read scopes."""
    if analysis.issues:
        raise SyncError("扫描不完整，请先处理扫描问题后重新分析。")
    pairs = {pair.key: pair for pair in analysis.pairs}
    if not choices or not set(choices) <= pairs.keys() or not excluded <= pairs.keys() or excluded.intersection(choices):
        raise SyncError("请选择当前预览中的仓库来源。")
    selected: list[tuple[VaultPair, SyncPlan]] = []
    for key, source in choices.items():
        pair = pairs[key]
        plan = pair.plan_for(source)
        if (pair.errors or plan is None or not plan.context.get("validated")
                or not plan.can_execute or not plan.has_changes):
            raise SyncError(f"{pair.relative_path}：该方向没有可执行的完整预览。")
        expected = ((pair.local_path, pair.portable_path) if source == "local"
                    else (pair.portable_path, pair.local_path))
        if (plan.source, plan.target) != expected or plan.mode != "mirror":
            raise SyncError("仓库来源或目标与预览不一致，请重新分析。")
        plan = exclude_nested(pair, plan, excluded)
        if not plan.has_changes:
            raise SyncError(f"{pair.relative_path}：勾选范围内没有需要执行的差异。")
        selected.append((pair, plan))
    scopes = [(os.path.normcase(canonical(path)), pair.relative_path)
              for pair, plan in selected for path in (plan.source, plan.target)]
    overlap = overlapping_roots(key for key, _ in scopes)
    if overlap is not None:
        first, second = overlap
        raise SyncError(f"{scopes[first][1]} 与 {scopes[second][1]} 的仓库范围重叠；"
                        "父仓库已包含子仓库，请分批选择。")
    return selected


class IncrementalEngine:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)

    @scan_task("incremental")
    def analyze(self, local_root: str, portable_root: str, *, deep: bool = False,
                cancel: threading.Event | None = None,
                progress: ProgressCallback = None) -> IncrementalAnalysis:
        if not _TASK_LOCK.acquire(blocking=False):
            raise SyncError("已有仓库增量任务运行中。")
        resources = ExitStack()
        try:
            started = time.monotonic()
            _cancelled(cancel)
            context = validate_roots(local_root, portable_root)
            if context["target_root"] is None:
                raise SyncError("请先选择已存在的移动硬盘仓库集合目录。")
            local_root, portable_root = context["source"], context["target"]
            validate_state_separation(self.state_dir, (local_root, portable_root))
            session = resources.enter_context(ScanSession(cancel, capture=True))
            with phase("initial_inventory"):
                collections = [collect_collection(root, session, progress=progress)
                               for root in (local_root, portable_root)]
            catalogs = [collection.catalog for collection in collections]
            issues = [f"{issue.path or ''}：{issue.message}"
                      for catalog in catalogs for issue in catalog.issues]
            indexed = []
            for root, catalog in zip((local_root, portable_root), catalogs):
                paths: dict[str, tuple[str, str]] = {}
                for vault in catalog.vaults:
                    relative = os.path.relpath(vault.path, root).replace("\\", "/")
                    key = relative.casefold()
                    if key in paths:
                        issues.append(f"对应路径存在歧义：{relative}")
                    paths[key] = (relative, vault.path)
                indexed.append(paths)
            all_pairs = []
            pairs = []
            identical = 0
            keys = sorted(indexed[0].keys() | indexed[1].keys())
            count("vaults", len(keys))
            _cancelled(cancel)
            # Any collection-level issue blocks selected_plans, including
            # warnings about an excluded search root. Retain both catalogs'
            # diagnostics and the content-scope errors already observed.
            if issues:
                # The catalog adds context to a directory read error, while
                # the manifest may report the same underlying error verbatim.
                reported_reads = {(issue.path, issue.message.partition("：")[2])
                    for catalog in catalogs for issue in catalog.issues
                    if issue.code in ("directory_unreadable", "marker_unreadable")}
                issues.extend(f"{issue.path}：{issue.message}" for collection in collections
                              for view in collection.manifests.values() for issue in view.issues
                              if (issue.path, issue.message) not in reported_reads)
                return IncrementalAnalysis(local_root, portable_root, (), 0,
                    tuple(dict.fromkeys(issues)), context, time.monotonic() - started, deep)
            # Discovery may run for minutes. Bind and recheck the physical
            # state location immediately before opening the shared database.
            state_dir = (validate_state_separation(self.state_dir, (local_root, portable_root))
                         if keys else self.state_dir)
            engine = SyncEngine(state_dir)
            store = BaselineStore(state_dir) if keys else None
            if store is not None:
                resources.callback(store.close)
            metrics = scan_metrics()
            for index, key in enumerate(keys):
                _cancelled(cancel)
                if metrics is not None:
                    pair_started = time.perf_counter()
                local, portable = indexed[0].get(key), indexed[1].get(key)
                relative = (local or portable)[0]
                local_path = local[1] if local else (
                    local_root if relative == "." else checked_child(local_root, relative))
                portable_path = portable[1] if portable else (
                    portable_root if relative == "." else checked_child(portable_root, relative))
                errors = []
                # An existing, unrecognized directory is not an authorized vault target.
                for entry, path in ((local, local_path), (portable, portable_path)):
                    if entry is None and snapshot(path) is not None:
                        errors.append(f"对应位置已存在但不是已发现的仓库：{path}")
                plans: dict[str, SyncPlan] = {}
                def report(event: Progress) -> None:
                    if progress:
                        progress(replace(event, phase="incremental_scan",
                                         message=f"{index + 1}/{len(keys)} · {relative} · {event.message}",
                                         completed_files=index, total_files=len(keys)))
                if not errors:
                    local_view = collections[0].view(local_path) if local else session.manifest(local_path)
                    portable_view = collections[1].view(portable_path) if portable else session.manifest(portable_path)
                    if local and portable:
                        forward = engine._analyze(local_path, portable_path, deep=deep, cancel=cancel,
                            progress=report, views=(local_view, portable_view), shared_store=store, defer_final=True)
                        plans["local"], plans["portable"] = engine._reverse_plan(
                            forward, cancel=cancel, defer_final=True)
                    else:
                        side, source, target, views = (("local", local_path, portable_path, (local_view, portable_view))
                            if local else ("portable", portable_path, local_path, (portable_view, local_view)))
                        plans[side] = engine._analyze(source, target, deep=deep, cancel=cancel,
                            progress=report, views=views, shared_store=store, defer_final=True)
                    for plan in plans.values():
                        errors.extend(plan.errors)
                pair = VaultPair(key, relative, local_path, portable_path,
                                 plans.get("local"), plans.get("portable"), tuple(errors))
                all_pairs.append(pair)
                if metrics is not None:
                    elapsed = time.perf_counter() - pair_started
                    files = directories = size = 0
                    if plans:
                        for view in (local_view, portable_view):
                            directories += int(view.root_state is not None)
                            for state in view.entries.values():
                                if state["kind"] == "file":
                                    files += 1
                                    size += state["size"]
                                elif state["kind"] == "dir":
                                    directories += 1
                    metrics.record_vault(index + 1, elapsed, files, directories, size,
                                         not errors, stage="incremental_comparison")
            # Observe the real collection again after ALL comparisons. This also
            # covers new/moved markers and nested boundaries outside vault views.
            verified_plans = []
            if progress:
                progress(Progress("incremental_scan", "正在复核两端集合与完整清单",
                                  completed_files=max(0, len(keys) - 1), total_files=len(keys)))
            with phase("final_revalidation", tallies=("directory_enumerations", "snapshot_calls",
                       "metadata_queries")), ScanSession(cancel, capture=True) as final_session:
                final_collections = [collect_collection(root, final_session)
                                     for root in (local_root, portable_root)]
                for initial, final in zip(collections, final_collections):
                    if initial.catalog_signature() != final.catalog_signature():
                        issues.append("分析期间仓库集合、标记或扫描问题发生变化，请重新扫描。")
                        issues.extend(f"{issue.path or ''}：{issue.message}" for issue in final.catalog.issues)
                for pair in all_pairs:
                    _cancelled(cancel)
                    errors = list(pair.errors)
                    # The reverse plan shares the original entry dictionaries.
                    # Reuse only a successful comparison of the same endpoint
                    # and expectation in this fresh epoch. Root checks are separate.
                    verified_manifests = set()
                    for plan in (pair.local_plan, pair.portable_plan):
                        if plan is None or plan.errors:
                            continue
                        try:
                            for side, path, entries in (("源端", plan.source, plan.context["source_entries"]),
                                                        ("目标端", plan.target, plan.context["target_entries"])):
                                verified_key = (path, id(entries))
                                if verified_key in verified_manifests:
                                    continue
                                collection = final_collections[0] if path == pair.local_path else final_collections[1]
                                # A missing target must remain missing, not become an
                                # unrecognized ordinary directory during comparison.
                                view = collection.manifests.get(os.path.normcase(path))
                                if view is None:
                                    view = final_session.manifest(path)
                                    if view.root_state is not None:
                                        raise SyncError("对应位置已出现非仓库目录，请重新扫描。")
                                _require_manifest(entries, view.require_complete().entries, root=path, side=side,
                                    message="分析期间目录内容发生变化，请重新分析差异。")
                                verified_manifests.add(verified_key)
                            revalidate_roots(plan.context)
                            verified_plans.append(plan)
                        except (OSError, SyncError, ValueError) as exc:
                            plan.errors.append(str(exc))
                            errors.append(str(exc))
                            issues.append("末次复核发现变化或无法完整读取，本批需重新扫描。")
                    pair = replace(pair, errors=tuple(dict.fromkeys(errors)))
                    if errors or any(p.has_changes for p in (pair.local_plan, pair.portable_plan) if p):
                        pairs.append(pair)
                    else:
                        identical += 1
            revalidate_roots(context)
            _cancelled(cancel)
            if not issues:
                for plan in verified_plans:
                    plan.context["validated"] = True
            return IncrementalAnalysis(local_root, portable_root, tuple(pairs), 0 if issues else identical,
                                       tuple(dict.fromkeys(issues)), context, time.monotonic() - started, deep)
        finally:
            try:
                resources.close()
            finally:
                _TASK_LOCK.release()

    def _check_recovery(self) -> None:
        terminal = {"finalized", "rolled_back", "rolled_back_with_residuals",
                    "cancelled", "prepare_failed"}
        if any(batch.status not in terminal
               for batch in DeploymentEngine(self.state_dir).list_batches()):
            raise SyncError("存在待恢复部署事务，已阻止仓库增量写入。")
        if any(record.status != "finalized"
               for operation in TrashCleanupEngine(self.state_dir).list_operations()
               for record in operation.records):
            raise SyncError("存在待处理旧版回收站批次，已阻止仓库增量写入。")

    def execute(self, analysis: IncrementalAnalysis, choices: Mapping[str, str], *,
                excluded=frozenset(),
                allow_empty: bool = False, create_only: bool = False, cancel: threading.Event | None = None,
                progress: ProgressCallback = None) -> IncrementalResult:
        result = IncrementalResult()
        if not _TASK_LOCK.acquire(blocking=False):
            result.errors.append("已有仓库增量任务运行中。")
            return result
        try:
            choices = dict(choices)
            selected = selected_plans(analysis, choices, excluded=excluded)
            if create_only:
                if allow_empty or set(choices.values()) != {"local"}:
                    raise SyncError("首次复制只允许电脑端作为来源。")
                for _, plan in selected:
                    SyncEngine.require_new_target(plan)
            if ((analysis.local_root, analysis.portable_root)
                    != (analysis.context.get("source"), analysis.context.get("target"))):
                raise SyncError("集合路径已改变，请重新分析。")
            validate_state_separation(self.state_dir, (analysis.local_root, analysis.portable_root))
            revalidate_roots(analysis.context)
            self._check_recovery()
            engine = SyncEngine(self.state_dir)
            # A stale later vault must reject the entire batch before the first write.
            for pair, plan in selected:
                _cancelled(cancel)
                if progress:
                    progress(Progress("preflight", f"执行前复核：{pair.relative_path}"))
                try:
                    engine.validate_plan(plan, cancel=cancel)
                except (OSError, SyncError, ValueError) as exc:
                    raise SyncError(f"执行前复核失败，仓库 {pair.relative_path}：{exc}") from exc
                if (plan.source_empty and any(item.action in {"delete", "rmdir"}
                                              for item in plan.items) and not allow_empty):
                    raise SyncError("来源为空，清空目标前需要额外确认。")
            copy_sizes = [plan.bytes_to_copy for _, plan in selected]
            total_bytes = sum(copy_sizes)
            completed_bytes = 0
            reported_bytes = 0
            for index, (pair, plan) in enumerate(selected):
                _cancelled(cancel)
                vault_bytes = copy_sizes[index]
                revalidate_roots(analysis.context)
                self._check_recovery()

                def report(event: Progress) -> None:
                    nonlocal reported_bytes
                    if progress:
                        reported_bytes = max(reported_bytes, completed_bytes + min(
                            event.completed_bytes, vault_bytes))
                        progress(replace(event, phase="incremental_execute",
                                         message=f"{index + 1}/{len(selected)} · {pair.relative_path} · {event.message}",
                                         completed_bytes=reported_bytes, total_bytes=total_bytes,
                                         completed_files=index, total_files=len(selected)))

                outcome = engine.execute(plan, allow_empty=allow_empty, cancel=cancel, progress=report,
                                         **({"create_only": True} if create_only else {}))
                result.outcomes.append(VaultOutcome(pair.key, plan.source, plan.target, outcome))
                if outcome.status != "success":
                    result.status = outcome.status
                    result.errors.extend(f"{pair.relative_path}：{error}" for error in outcome.errors)
                    return result
                completed_bytes += outcome.copied_bytes
            result.status = "success"
            if progress:
                progress(Progress("done", "所选仓库更新完成", completed_bytes=completed_bytes,
                                  total_bytes=total_bytes, completed_files=len(selected),
                                  total_files=len(selected)))
        except SyncCancelled:
            result.status = "cancelled"
        except (OSError, SyncError, ValueError) as exc:
            result.errors.append(str(exc))
        finally:
            _TASK_LOCK.release()
        return result
