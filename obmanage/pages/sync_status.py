"""Presentation shared by the two manual mirror workbenches."""
import time
from collections import deque

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QSizePolicy

from ..models import EVIDENCE_LABELS, SyncStage, format_bytes


STAGES = {
    SyncStage.SCAN_SOURCE: "扫描来源目录", SyncStage.SCAN_TARGET: "扫描目标目录",
    SyncStage.COMPARE: "比较清单与证据", SyncStage.ROOTS: "复核磁盘和根目录",
    SyncStage.INVENTORY: "写前清单复核", SyncStage.CONTENT: "写前内容复核",
    SyncStage.COPY: "写入暂存文件", SyncStage.VERIFY: "回读暂存副本",
    SyncStage.PUBLISH: "复核并发布文件", SyncStage.BARRIER: "删除前复核",
    SyncStage.DELETE: "删除目标多余项目", SyncStage.FINALIZE: "结束复核",
    SyncStage.REFRESH: "核对剩余差异", SyncStage.DEEP: "完整内容校验",
}


class ByteRate:
    """Use this task's recent byte samples for one known-size operation."""

    def __init__(self):
        self.key = None
        self.samples = deque(maxlen=64)

    def estimate(self, event):
        key = (event.stage, event.side, event.byte_scope,
               event.relative_path if event.byte_scope == "本文件" else "", event.work_total)
        now, size = event.last_activity, event.work_bytes
        if self.key != key or self.samples and size < self.samples[-1][1]:
            self.samples.clear()
            self.key = key
        if not event.work_total:
            return None
        if not self.samples or now > self.samples[-1][0] and size > self.samples[-1][1]:
            self.samples.append((now, size))
        while self.samples and now - self.samples[0][0] > 5:
            self.samples.popleft()
        if len(self.samples) < 3 or now - self.samples[0][0] < 0.75:
            return None
        speed = (size - self.samples[0][1]) / (now - self.samples[0][0])
        if speed > 0:
            return speed, max(0, event.work_total - size) / speed
        return None


def path_label():
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName("Muted")
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    return label


def show_progress(event, request, task, rate, set_status, speed, detail, bar):
    stage = STAGES.get(event.stage, event.message or "准备中")
    side = {"source": request.source_name, "target": request.target_name}.get(event.side, "")
    heading = f"{task} · {request.source_name} → {request.target_name} · {stage}"
    set_status(f"{heading}（{side}）" if side else heading, "busy")
    counts = event.activity
    files = f"{event.completed_files:,}" + (f" / {event.total_files:,} 项" if event.total_files else " 项")
    caption = [files] if event.completed_files or event.total_files else []
    estimate = rate.estimate(event)
    if event.work_total:
        caption.append(f"{event.byte_scope} {format_bytes(event.work_bytes)} / {format_bytes(event.work_total)}")
        completed, total = event.work_bytes, event.work_total
    else:
        completed, total = event.completed_files, event.total_files
    if total:
        bar.setRange(0, 1000)
        bar.setValue(min(1000, completed * 1000 // total))
    else:
        bar.setRange(0, 0)
    if estimate is None:
        caption.append("暂无法估算")
    else:
        throughput, remaining = estimate
        caption.append(f"{format_bytes(throughput)}/秒 · {event.byte_scope}约 {remaining:.0f} 秒")
    speed.setText(" · ".join(caption))
    stamp = time.strftime("%H:%M:%S", time.localtime(time.time() - max(0, time.monotonic() - event.last_activity)))
    activity = (f"正文 {format_bytes(counts.source_bytes + counts.target_bytes)} · SHA-256 {counts.hashes:,} 次"
                f" · 复用证据 {counts.version_hits + counts.watch_hits:,} 次 · 沿用记录 {counts.retained:,} 次")
    detail.setText(f"{activity}\n{stamp}  {event.relative_path or event.message or stage}")
    detail.setToolTip(f"{counts.summary()}\nNTFS 版本查询 {counts.version_queries:,} 次\n"
                      f"{stamp}  {EVIDENCE_LABELS.get(event.evidence, event.message)}\n{event.relative_path}")
