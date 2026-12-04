"""Shared preparation and execution for mirrored backups and full mirrors."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from threading import Event

from .engine import SYNC_MODE_NO_VIDEO, SyncEngine
from .management.recovery import require_recovery_clear
from .models import Progress, SyncCancelled, SyncError, SyncPlan, SyncResult, SyncStage
from . import sync_progress
from .scanning.metrics import task_counters
from .paths import identity, revalidate_roots, validate_root_pair, validate_roots
from .vault_scope import VaultScope


class SyncIntent(Enum):
    PREVIEW = auto()
    MANUAL = auto()
    SCHEDULED = auto()


@dataclass(frozen=True)
class SyncRequest:
    source: str
    target: str
    source_name: str
    target_name: str
    mode: str
    intent: SyncIntent
    deep: bool = False
    reviewed_plan: SyncPlan | None = field(default=None, repr=False, compare=False)
    selected_vaults: frozenset[str] | None = None
    scheduled_scope: VaultScope | None = None
    display_selection: frozenset[str] | None = None
    reuse_attachments: bool = False


def sync_input_error(source: str, target: str) -> str:
    try:
        validate_root_pair(source, target)
    except (OSError, ValueError, SyncError) as exc:
        return str(exc)
    return ""


def would_empty_target(plan: SyncPlan, *, counts=None, selected=None) -> bool:
    source_empty = plan.source_empty if selected is None else plan.source_groups.isdisjoint(selected)
    if not source_empty:
        return False
    if counts is not None:
        return bool(counts["delete"] or counts["rmdir"])
    return any(item.action in {"delete", "rmdir"} for item in plan.items)


def preview_copy(plan: SyncPlan) -> SyncPlan:
    """Give the table a separate view while the worker owns the executable plan."""
    return replace(plan, items=[replace(item) for item in plan.items],
                   errors=list(plan.errors), context={})


def _check_no_changes(engine, plan, cancel, progress):
    try:
        pending = engine.validate_plan(plan, cancel=cancel, progress=progress, report_pending=True)
    except (SyncError, OSError) as exc:
        if not plan.context.get("preview_history"):
            raise
        result = SyncResult("failed", preflight_failed=True, errors=[str(exc)], failure_check=getattr(exc, "evidence_kind", None),
                            selected_vaults=plan.selected_vaults)
        return _refresh_remaining(engine, plan, result, cancel, progress)
    if pending:
        skipped = sum(i.action == "skip" and i.relative_path not in pending for i in plan.items)
        result = SyncResult("pending", skipped_files=skipped, baseline_files=plan.counts["baseline"], pending_reasons=pending,
                            selected_vaults=plan.selected_vaults)
        return _refresh_remaining(engine, plan, result, cancel, progress)
    return plan


def _refresh_remaining(engine, plan, result, cancel, progress):
    if result.remaining_plan is not None or result.status == "cancelled" or cancel.is_set():
        return result
    # A partial selection, deferred settings or a failed write has no verified
    # whole-tree receipt. Observe what is actually left, in the same worker.
    try:
        revalidate_roots(plan.context, target_root=result.target_root)
        sync_progress.begin(SyncStage.REFRESH)
        if progress:
            progress(Progress("refresh", "正在核对同步后的剩余差异"))
        daily = bool(plan.context.get("reuse_attachments")) and result.status in ("success", "pending")
        current = engine.analyze(plan.source, plan.target, mode=plan.mode, for_review=True,
                                 allow_history=daily, reuse_attachments=daily,
                                 cancel=cancel, progress=progress)
        revalidate_roots(plan.context, target_root=result.target_root)
        if current.can_select_vaults and (
                current.pair_id != plan.pair_id
                or identity(current.context["source_root"]) != identity(plan.context["source_root"])
                or identity(current.context["target_root"]) != identity(result.target_root or plan.context["target_root"])):
            raise SyncError("同步后仓库身份发生变化，请重新预览。")
        if current.can_select_vaults:
            result.remaining_plan = preview_copy(current)
        else:
            result.preview_error = "；".join(current.errors)
    except (OSError, SyncError, SyncCancelled) as exc:
        result.preview_error = str(exc) or "已取消剩余差异复核。"
    return result


def run_sync(
    engine: SyncEngine,
    request: SyncRequest,
    cancel: Event,
    progress: Callable[[Progress], None],
    *,
    confirm: Callable[[SyncPlan], bool | frozenset[str]] | None = None,
    executing: Callable[[SyncPlan], None] | None = None,
) -> SyncPlan | SyncResult:
    with task_counters() as metrics:
        activity = sync_progress.SyncActivity(progress, metrics, deep=request.deep)
        with sync_progress.ACTIVE.set(activity):
            try:
                result = _run_sync(engine, request, cancel, activity.report if progress else None,
                                   confirm=confirm, executing=executing)
            except SyncCancelled:
                engine.content_cache.close()
                activity.report(Progress("cancelled", "已取消"))
                raise
            except Exception:
                activity.report(Progress("error", "本轮未完成"))
                raise
            state = getattr(result, "status", "failed" if result.errors else "success")
            terminal = "done"
            if state == "cancelled" or cancel.is_set():
                engine.content_cache.close()
                terminal = "cancelled"
            elif state == "failed" or getattr(result, "preview_error", ""):
                terminal = "error"
            activity.report(Progress(terminal, stage=SyncStage.FINALIZE, evidence=getattr(result, "failure_check", None)))
            result.sync_counts = activity.counts()
            summary = result.sync_counts.summary()
            if isinstance(result, SyncPlan):
                result.analysis_summary = (result.analysis_summary + " " + summary).strip()
            else:
                result.timing_summary = (result.timing_summary + " " + summary).strip()
            return result


def _run_sync(engine, request, cancel, progress, *, confirm, executing):
    if request.display_selection is not None and request.intent is not SyncIntent.PREVIEW:
        raise SyncError("同步后的显示刷新只允许读取仓库。")
    if request.deep and request.intent is not SyncIntent.PREVIEW:
        raise SyncError("完整内容校验只用于只读预览。")
    plan = request.reviewed_plan
    if request.scheduled_scope is not None and request.intent is not SyncIntent.SCHEDULED:
        raise SyncError("定时仓库绑定只适用于定时镜像。")
    if request.selected_vaults is not None:
        if plan is None or request.intent is not SyncIntent.MANUAL or not engine.prepared(plan):
            raise SyncError("仓库选择需要本轮有效预览。")
        plan = engine.select_vaults(plan, request.selected_vaults)
    if request.intent is not SyncIntent.PREVIEW and (
            plan is None or not plan.has_changes or would_empty_target(plan)):
        # Long analysis and a possible dialog each precede a second recovery check.
        # An already reviewed write goes directly to the gate just before execution.
        require_recovery_clear(engine.state_dir)
    if plan is None:
        daily = (request.reuse_attachments and not request.deep and request.display_selection is None
                 and request.intent in (SyncIntent.PREVIEW, SyncIntent.MANUAL))
        review = request.intent is SyncIntent.PREVIEW or daily
        plan = engine.analyze(request.source, request.target, deep=request.deep, mode=request.mode,
                              for_execution=not review, for_review=review,
                              allow_history=review and request.display_selection is None, reuse_attachments=daily,
                              cancel=cancel, progress=progress)
        if request.intent is SyncIntent.PREVIEW:
            plan.context["review_daily_choice"] = request.reuse_attachments
        if daily and request.intent is SyncIntent.MANUAL and plan.can_execute and not plan.has_changes:
            return _check_no_changes(engine, plan, cancel, progress)
        if request.scheduled_scope is not None and plan.can_select_vaults:
            scope = request.scheduled_scope
            plan = engine.select_vaults(plan, scope.selected, bound_layout=scope.layout)
            if not plan.has_changes and not plan.context.get("validated"):
                return _check_no_changes(engine, plan, cancel, progress)
    else:
        if (request.intent is not SyncIntent.MANUAL or request.deep or plan.mode != request.mode
                or not engine.prepared(plan) or not plan.can_execute
                or request.reuse_attachments != plan.context.get(
                    "review_daily_choice", bool(plan.context.get("reuse_attachments")))):
            raise SyncError("预览与本轮同步不匹配，请重新预览变更。")
        # For the same two paths, preflight already checks live volumes, roots and link
        # boundaries. Aliases need resolution, and an empty-source prompt needs its own binding.
        if would_empty_target(plan) or (request.source, request.target) != (plan.source, plan.target):
            roots = validate_roots(request.source, request.target)
            if roots["pair_id"] != plan.context.get("base_pair_id"):
                raise SyncError("预览后路径、方向或磁盘已改变，请重新预览变更。")
        if not plan.has_changes:
            return _check_no_changes(engine, plan, cancel, progress)
    if cancel.is_set():
        raise SyncCancelled()
    can_choose = (request.intent is SyncIntent.MANUAL and request.reviewed_plan is None and plan.can_select_vaults)
    if request.intent is SyncIntent.PREVIEW or not (plan.can_execute or can_choose) or not plan.has_changes:
        return preview_copy(plan) if request.display_selection is not None else plan
    allow_empty = would_empty_target(plan)
    if request.intent is SyncIntent.SCHEDULED and allow_empty:
        return plan
    if request.intent is SyncIntent.MANUAL and (request.reviewed_plan is None or allow_empty):
        approved = confirm(plan) if confirm is not None else False
        if not approved:
            raise SyncCancelled()
        if isinstance(approved, frozenset):
            plan = engine.select_vaults(plan, approved)
            allow_empty = would_empty_target(plan)
            if not plan.can_execute:
                return plan
            if not plan.has_changes:
                return _check_no_changes(engine, plan, cancel, progress)
    if cancel.is_set():
        raise SyncCancelled()
    require_recovery_clear(engine.state_dir)
    if executing is not None:
        executing(plan)
    result = engine.execute(plan, allow_empty=allow_empty, cancel=cancel, progress=progress)
    return _refresh_remaining(engine, plan, result, cancel, progress)


def confirmation_text(request: SyncRequest, plan: SyncPlan, *, counts=None,
                      selected=None) -> tuple[str, str, str, str]:
    """Format the exact direction, paths and effects of the prepared plan."""
    backup = request.mode == SYNC_MODE_NO_VIDEO
    counts = plan.counts if counts is None else counts
    if would_empty_target(plan, counts=counts, selected=selected):
        title = "排除视频后来源为空" if backup else "来源仓库为空"
        approve = "确认清空非视频内容" if backup else "确认清空目标"
        warning = (
            "来源没有可管理的非视频内容。继续将清空目标中本次可管理的非视频内容。"
            if backup else "来源为空。继续将清空目标仓库的内容。"
        )
    else:
        title = "确认本轮仓库备份" if backup else "确认本轮仓库镜像"
        approve = "确认备份" if backup else "确认同步"
        warning = ""
    scope = "视频保持原样。" if backup else ""
    summary = (
        f"{request.source_name} → {request.target_name}\n"
        f"新增 {counts['add'] + counts['mkdir']:,} 项 · "
        f"更新 {counts['update'] + counts['rename']:,} 项 · "
        f"删除 {counts['delete'] + counts['rmdir']:,} 项\n"
        f"来源只读取。{scope}本轮保持 Obsidian 窗口原状。"
    )
    if warning:
        if plan.selected_vaults is not None or selected is not None:
            warning = "所选范围的有效来源为空，继续会清除这些目标中的预览内容。"
        summary = f"{warning}\n\n{summary}"
    if counts.get("defer"):
        summary += f"\n{counts['defer']:,} 个活动配置及本轮删除留待下次同步。"
    if counts.get("baseline"):
        summary += f"\n{counts['baseline']:,} 个文件沿用上次记录。完整内容校验可检查这些文件的正文。"
    details = f"来源 · {request.source_name}\n{plan.source}\n\n目标 · {request.target_name}\n{plan.target}"
    return title, summary, details, approve
