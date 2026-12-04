from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from .vault_scope import VaultLayout, VaultScope


def format_bytes(value: int | float) -> str:
    amount = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if amount < 1024 or unit == "PB":
            return f"{int(amount)} B" if unit == "B" else f"{amount:,.1f} {unit}"
        amount /= 1024
    return "0 B"


class SyncError(Exception):
    """A synchronization operation could not safely continue."""


class SyncCancelled(Exception):
    """The user requested cancellation."""


class EvidenceKind(StrEnum):
    HASHED = "content_hashed"
    DEEP = "full_content_read"
    MISSING = "read_missing_evidence"
    CHANGED = "read_changed_snapshot"
    INVALID = "read_unusable_evidence"
    VERSION = "file_version_valid"
    WATCH = "session_watch_valid"
    HINT = "history_pending"
    RETAINED = "retained_attachment"
    MISMATCH = "content_mismatch"
    READ_ERROR = "read_error"


EVIDENCE_LABELS = {
    EvidenceKind.HASHED: "本轮已读取 SHA-256", EvidenceKind.DEEP: "完整校验，已重算 SHA-256",
    EvidenceKind.MISSING: "缺少记录，已读取正文", EvidenceKind.CHANGED: "快照已变化，已读取正文",
    EvidenceKind.INVALID: "缺少有效版本或连续跟踪，已读取正文",
    EvidenceKind.VERSION: "文件版本匹配已核实摘要", EvidenceKind.WATCH: "连续跟踪的摘要有效",
    EvidenceKind.HINT: "历史记录匹配，待写前核实", EvidenceKind.RETAINED: "从预览起持续跟踪，沿用附件记录",
    EvidenceKind.MISMATCH: "正文与预览摘要不符", EvidenceKind.READ_ERROR: "未能稳定读取正文",
}


@dataclass
class PlanItem:
    action: str
    relative_path: str
    size: int = 0
    reason: str = ""
    source_check: EvidenceKind | None = None
    target_check: EvidenceKind | None = None

    def evidence_text(self):
        return " · ".join(f"{label} {EVIDENCE_LABELS[check]}" for label, check in (
            ("来源", self.source_check), ("目标", self.target_check)) if check is not None)


@dataclass
class SyncPlan:
    source: str
    target: str
    items: list[PlanItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    source_empty: bool = False
    pair_id: str = ""
    created_at: float = field(default_factory=time.time)
    context: dict[str, Any] = field(default_factory=dict, repr=False)
    mode: str = "mirror"
    excluded_source_files: int = 0
    excluded_source_bytes: int = 0
    excluded_target_files: int = 0
    excluded_target_bytes: int = 0
    vaults: VaultLayout = field(default_factory=VaultLayout)
    selected_vaults: frozenset[str] | None = None
    source_groups: frozenset[str] = field(default_factory=frozenset, repr=False)
    analysis_summary: str = field(default="", repr=False, compare=False)
    sync_counts: SyncCounts | None = field(default=None, repr=False, compare=False)

    def group_keys(self):
        if self.selected_vaults is not None:
            return self.selected_vaults
        return self.vaults.groups(item.relative_path for item in self.items)

    def selection_view(self, selected):
        scope = VaultScope(self.vaults, selected)
        items = [item for item in self.items if scope.includes(item.relative_path, item.action)]
        omitted_errors = {f"{i.relative_path}：{i.reason}" for i in self.items
                          if i.action == "error" and i.relative_path and not scope.owns(i.relative_path)}
        return replace(self, items=items, selected_vaults=selected, context={},
                       errors=[e for e in self.errors if e not in omitted_errors],
                       source_empty=self.source_groups.isdisjoint(selected))

    def scoped_plan(self, selected, *, available=None):
        if not selected or not selected <= (self.group_keys() if available is None else available):
            raise SyncError("请选择本次预览中的仓库。")
        narrowed = self.selection_view(selected)
        narrowed.context = dict(self.context, vault_scope=VaultScope(self.vaults, selected))
        return narrowed

    @property
    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("add", "update", "rename", "delete", "skip", "exclude", "mkdir", "rmdir",
                                "error", "defer", "verify", "baseline"), 0)
        counts.update(Counter(item.action for item in self.items))
        return counts

    @property
    def bytes_to_copy(self) -> int:
        return sum(item.size for item in self.items if item.action in ("add", "update"))

    @property
    def pending_settings(self) -> list[str]:
        return [item.relative_path for item in self.items if item.action == "defer"]

    @property
    def has_changes(self) -> bool:
        return any(item.action not in ("skip", "exclude", "error", "defer", "verify", "baseline") for item in self.items)

    @property
    def can_execute(self) -> bool:
        return not self.errors and not any(item.action == "error" for item in self.items)

    @property
    def can_select_vaults(self) -> bool:
        if self.can_execute:
            return True
        issues = [i for i in self.items if i.action == "error"]
        return (bool(issues) and all(i.relative_path for i in issues)
                and set(self.errors) == {f"{i.relative_path}：{i.reason}" for i in issues})


class SyncStage(StrEnum):
    SCAN_SOURCE = "scan_source"
    SCAN_TARGET = "scan_target"
    COMPARE = "compare"
    ROOTS = "preflight_roots"
    INVENTORY = "preflight_inventory"
    CONTENT = "preflight_content"
    COPY = "stage_copy"
    VERIFY = "verify_staged"
    PUBLISH = "publish"
    BARRIER = "pre_delete_barrier"
    DELETE = "delete"
    FINALIZE = "finalize"
    REFRESH = "refresh_remaining"
    DEEP = "deep_audit"


@dataclass(frozen=True, slots=True)
class SyncCounts:
    source_bytes: int = 0
    target_bytes: int = 0
    staged_bytes: int = 0
    readback_bytes: int = 0
    published_bytes: int = 0
    hashes: int = 0
    verified: int = 0
    version_hits: int = 0
    watch_hits: int = 0
    retained: int = 0
    version_queries: int = 0

    def summary(self):
        return (f"正文读取来源 {format_bytes(self.source_bytes)}、目标 {format_bytes(self.target_bytes)}，"
                f"暂存写入 {format_bytes(self.staged_bytes)}、回读 {format_bytes(self.readback_bytes)}、"
                f"已发布 {format_bytes(self.published_bytes)}。SHA-256 重算 {self.hashes:,} 次，"
                f"新摘要比对通过 {self.verified:,} 次，版本复用 {self.version_hits:,} 次、"
                f"跟踪复用 {self.watch_hits:,} 次，沿用附件记录 {self.retained:,} 次。")


@dataclass
class Progress:
    phase: str
    message: str = ""
    relative_path: str = ""
    completed_bytes: int = 0
    total_bytes: int = 0
    completed_files: int = 0
    total_files: int = 0
    # Mirror workflows also expose the real operation inside the legacy event.
    stage: SyncStage | None = None
    side: str = ""
    activity: SyncCounts | None = None
    last_activity: float = 0.0
    work_bytes: int = 0
    work_total: int | None = None
    byte_scope: str = ""
    evidence: EvidenceKind | None = None


@dataclass
class SyncResult:
    status: str
    copied_files: int = 0
    copied_bytes: int = 0
    deleted_files: int = 0
    deleted_dirs: int = 0
    skipped_files: int = 0
    errors: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    renamed_items: int = 0
    preflight_failed: bool = False
    target_root: dict | None = field(default=None, repr=False)
    pending_reasons: dict[str, str] = field(default_factory=dict)
    pending_deletions: int = 0
    remaining_plan: SyncPlan | None = field(default=None, repr=False)
    preview_error: str = ""
    selected_vaults: frozenset[str] | None = None
    deleted_paths: list[str] = field(default_factory=list, repr=False)
    timing_summary: str = ""
    baseline_files: int = 0
    sync_counts: SyncCounts | None = field(default=None, repr=False, compare=False)
    failure_check: EvidenceKind | None = None

    def deletion_log(self, target):
        for index in range(0, len(self.deleted_paths), 24):
            names = self.deleted_paths[index:index + 24]
            yield f"已从目标 {target} 删除 " + "、".join(json.dumps(n, ensure_ascii=False) for n in names)

    @property
    def pending_settings(self) -> list[str]:
        return sorted(self.pending_reasons)

    def pending_details(self) -> list[str]:
        return [f"{name}（{self.pending_reasons[name]}）" for name in self.pending_settings]

    def pending_summary(self) -> str:
        message = f"{len(self.pending_reasons):,} 个 Obsidian 配置已变化或被占用，留待下次同步。"
        if self.pending_deletions:
            message += f"本轮保留 {self.pending_deletions:,} 个待删除项目。"
        return message
