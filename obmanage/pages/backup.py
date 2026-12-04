from __future__ import annotations

import ntpath
import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QSignalBlocker,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Slot,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableView,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from ..engine import SYNC_MODE_NO_VIDEO, SyncEngine
from ..file_types import VIDEO_EXTENSIONS
from ..models import PlanItem, Progress, SyncPlan, SyncResult
from ..sync_workflow import (
    SyncIntent, SyncRequest, confirmation_text, preview_copy, run_sync, sync_input_error, would_empty_target,
)
from ..tasking import ConfirmableOperation, TaskConfirmation
from .common import FeaturePage, PathPicker, format_bytes, panel
from .sync_status import ByteRate, path_label, show_progress
from .vault_preview import VaultPreview, daily_sync_option, sync_groups


BACKUP_FILTERS = (
    ("待执行", {"add", "mkdir", "update", "rename", "delete", "rmdir", "error", "defer"}),
    ("全部", None),
    ("新增", {"add", "mkdir"}),
    ("更新", {"update", "rename"}),
    ("删除", {"delete", "rmdir"}),
    ("排除视频", {"exclude"}),
    ("跳过", {"skip"}),
    ("异常", {"error"}),
    ("待复核", {"verify"}),
    ("沿用记录", {"baseline"}),
)

_ACTION_COLORS = {
    "add": "#27735B",
    "mkdir": "#27735B",
    "update": "#326B94",
    "rename": "#326B94",
    "delete": "#AD5748",
    "rmdir": "#AD5748",
    "exclude": "#8A6A3D",
    "skip": "#79848B",
    "error": "#AD5748",
}


def _drive_label(path: str) -> str:
    value = path
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    drive = ntpath.splitdrive(value)[0]
    return drive.upper() if len(drive) == 2 and drive[1] == ":" else drive


def _endpoint_label(name: str, path: str) -> str:
    drive = _drive_label(path)
    return f"{name}（{drive}）" if drive else name


def _absolute_path(root: str, relative: str) -> str:
    if not root:
        return relative
    if ntpath.splitdrive(root)[0]:
        return ntpath.normpath(ntpath.join(root, relative.replace("/", "\\")))
    return os.path.abspath(os.path.join(root, *relative.replace("\\", "/").split("/")))


class BackupPlanTableModel(QAbstractTableModel):
    ACTION_COLUMN, TARGET_COLUMN, SIZE_COLUMN, REASON_COLUMN = range(4)
    HEADERS = ("操作", "目标位置", "大小", "说明")

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.rows: list[PlanItem] = []
        self.source = ""
        self.target = ""
        self.source_name = "来源仓库"
        self.target_name = "目标仓库"

    def set_context(
        self, source: str, target: str, source_name: str, target_name: str
    ) -> None:
        self.beginResetModel()
        self.source = source
        self.target = target
        self.source_name = source_name
        self.target_name = target_name
        self.endResetModel()

    def set_rows(self, rows: list[PlanItem]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section] if 0 <= section < len(self.HEADERS) else None
        return None

    def _action_text(self, item: PlanItem) -> str:
        if item.action == "exclude":
            return "排除视频 · 不修改"
        if item.action in {"delete", "rmdir"}:
            return f"仅从{self.target_name}删除"
        if item.action == "skip":
            return "跳过 · 无需修改"
        if item.action == "verify":
            return "待复核正文"
        if item.action == "baseline":
            return "沿用记录"
        if item.action == "error":
            return "无法处理"
        if item.action == "defer":
            return "待下次同步"
        verb = {
            "add": "新增",
            "mkdir": "新建文件夹",
            "update": "覆盖更新",
            "rename": "重命名",
        }.get(item.action, item.action)
        return f"在{self.target_name}{verb}"

    def data(
        self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        item = self.rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            if index.column() == self.ACTION_COLUMN:
                return self._action_text(item)
            if index.column() == self.TARGET_COLUMN:
                return _absolute_path(self.target, item.relative_path)
            if index.column() == self.SIZE_COLUMN:
                return "—" if item.action in {"mkdir", "rmdir"} else format_bytes(item.size)
            return " · ".join(filter(None, (item.reason, item.evidence_text())))
        if role == Qt.ItemDataRole.UserRole:
            return item.action
        if role == Qt.ItemDataRole.ToolTipRole:
            effect = (
                "此视频不会复制、覆盖或删除。"
                if item.action == "exclude"
                else f"所有实际修改只发生在{self.target_name}。"
            )
            return (
                f"{self._action_text(item)}\n目标位置：{_absolute_path(self.target, item.relative_path)}\n"
                f"对应来源：{_absolute_path(self.source, item.relative_path)}\n"
                f"{item.reason}\n{item.evidence_text()}\n{effect}\n{self.source_name}只读取。"
            )
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 0:
            return QColor(_ACTION_COLORS.get(item.action, "#273A46"))
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() == 2:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        return None


class BackupPlanFilterModel(QSortFilterProxyModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.actions: set[str] | None = None

    def set_actions(self, actions: set[str] | None) -> None:
        self.beginFilterChange()
        self.actions = actions
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:
        if self.actions is None:
            return True
        return self.sourceModel().rows[row].action in self.actions


class BackupPlanTableView(QTableView):
    """Keep all four preview columns visible at laptop and full-screen widths."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.horizontalHeader()
        header.setMinimumSectionSize(40)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)

    def viewportEvent(self, event: Any) -> bool:
        result = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self, self.fit_columns)
        return result

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self.fit_columns()

    @Slot()
    def fit_columns(self) -> None:
        try:
            model = self.model()
        except RuntimeError:
            return
        if model is None or model.columnCount() != 4:
            return
        width = self.viewport().width()
        action_width, size_width = 196, 86
        flexible = max(80, width - action_width - size_width)
        path_width = round(flexible * 0.62)
        for column, column_width in enumerate(
            (action_width, path_width, size_width, flexible - path_width)
        ):
            self.horizontalHeader().resizeSection(column, column_width)


class VaultBackupPage(FeaturePage):
    """Two-way vault mirroring that deliberately leaves video files unmanaged."""

    def __init__(
        self,
        state_dir: Path,
        settings: dict[str, Any],
        default_local: str,
        default_portable: str,
    ) -> None:
        super().__init__(
            "仓库备份",
            "在笔记本与移动硬盘之间同步非视频内容；视频不会复制、覆盖或删除。",
        )
        self.state_dir = Path(state_dir)
        self._engine = SyncEngine(self.state_dir)
        self.plan: SyncPlan | None = None
        self._reviewed_plan: SyncPlan | None = None
        self.last_result: SyncResult | None = None
        self._sync_request: SyncRequest | None = None
        self._byte_rate = ByteRate()
        self.current_file = path_label()
        self.current_file.hide()
        self.task_panel.layout().addWidget(self.current_file)
        direction = settings.get("direction", "to_local")
        self.direction = direction if direction in {"to_local", "to_portable"} else "to_local"
        local_value = settings.get("local_path", default_local)
        portable_value = settings.get("portable_path", default_portable)
        self._initializing = True

        paths_frame, paths_layout = panel(self.body)
        self.paths_panel = paths_frame
        direction_row = QHBoxLayout()
        direction_caption = QLabel("同步方向")
        direction_caption.setFixedWidth(106)
        direction_row.addWidget(direction_caption)
        self.to_local_button = QPushButton("移动硬盘 → 笔记本")
        self.to_portable_button = QPushButton("笔记本 → 移动硬盘")
        self.direction_group = QButtonGroup(self)
        self.direction_group.setExclusive(True)
        for button in (self.to_local_button, self.to_portable_button):
            button.setObjectName("DirectionChoice")
            button.setCheckable(True)
            self.direction_group.addButton(button)
            direction_row.addWidget(button, 1)
        self.to_local_button.setToolTip(
            "以移动硬盘完整仓库为准，把非视频内容备份到笔记本轻量仓库。"
        )
        self.to_portable_button.setToolTip(
            "以笔记本轻量仓库为准，把非视频改动带回移动硬盘；移动硬盘视频保留。"
        )
        paths_layout.addLayout(direction_row)
        self.local_picker = PathPicker(
            "笔记本轻量仓库",
            local_value if isinstance(local_value, str) else default_local,
            dialog_title="选择笔记本上的无视频 Obsidian 仓库",
        )
        self.local_picker.edit.setObjectName("backup_local_path")
        paths_layout.addWidget(self.local_picker)
        self.portable_picker = PathPicker(
            "移动硬盘完整仓库",
            portable_value if isinstance(portable_value, str) else default_portable,
            dialog_title="选择移动硬盘上的完整 Obsidian 仓库",
        )
        self.portable_picker.edit.setObjectName("backup_portable_path")
        paths_layout.addWidget(self.portable_picker)
        direction_detail = QHBoxLayout()
        direction_detail.addSpacing(116)
        self.direction_label = QLabel()
        self.direction_label.setObjectName("Direction")
        direction_detail.addWidget(self.direction_label)
        self.source_safety_label = QLabel("来源只读取")
        self.source_safety_label.setObjectName("SourceSafety")
        direction_detail.addWidget(self.source_safety_label)
        self.target_effect_label = QLabel("目标仅同步非视频内容（含删除）")
        self.target_effect_label.setObjectName("TargetEffect")
        direction_detail.addWidget(self.target_effect_label)
        direction_detail.addStretch()
        paths_layout.addLayout(direction_detail)
        video_hint = QLabel(
            "视频按扩展名识别并完全排除：来源视频不复制，目标视频不覆盖、不删除；"
            "Markdown、图片、音频、PDF、配置及其他普通文件仍按来源镜像。"
        )
        video_hint.setObjectName("Muted")
        video_hint.setWordWrap(True)
        video_hint.setToolTip(
            "当前排除的视频扩展名：" + "、".join(sorted(VIDEO_EXTENSIONS))
        )
        paths_layout.addWidget(video_hint)

        summary_frame, summary_layout = panel(self.body)
        summary_frame.setObjectName("Panel")
        summary_grid = QGridLayout()
        summary_grid.setHorizontalSpacing(20)
        self.summary_values: dict[str, QLabel] = {}
        for index, (key, title) in enumerate((
            ("add", "新增"),
            ("update", "更新"),
            ("delete", "删除"),
            ("exclude", "排除视频"),
            ("bytes", "待复制"),
        )):
            block = QHBoxLayout()
            caption = QLabel(title)
            caption.setObjectName("Muted")
            value = QLabel("—")
            value.setObjectName("StatValue")
            block.addWidget(caption)
            block.addWidget(value)
            summary_grid.addLayout(block, 0, index)
            summary_grid.setColumnStretch(index, 1)
            self.summary_values[key] = value
        summary_layout.addLayout(summary_grid)

        preview_frame, preview_layout = panel(self.body)
        preview_header = QHBoxLayout()
        self.preview_title = QLabel("差异预览")
        self.preview_title.setObjectName("SectionTitle")
        preview_header.addWidget(self.preview_title)
        preview_header.addStretch()
        self.copy_button = QPushButton("复制所选目标位置")
        self.copy_button.setObjectName("TextButton")
        preview_header.addWidget(self.copy_button)
        preview_layout.addLayout(preview_header)
        self.filter_tabs = QTabBar()
        self.filter_tabs.setExpanding(False)
        self.filter_tabs.setDrawBase(False)
        for name, _actions in BACKUP_FILTERS:
            self.filter_tabs.addTab(name)
        preview_layout.addWidget(self.filter_tabs)
        self.preview_stack = QStackedWidget()
        self.preview_stack.setMinimumHeight(235)
        self.preview_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        empty_page = QWidget()
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.addStretch()
        self.empty_title = QLabel("等待分析非视频差异")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title.setStyleSheet("color: #657984; font-size: 16px; font-weight: 500;")
        self.empty_detail = QLabel("点击同步会自动分析非视频内容，并在写入前确认方向与删除范围。")
        self.empty_detail.setObjectName("Muted")
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_detail.setWordWrap(True)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_detail)
        empty_layout.addStretch()
        self.preview_stack.addWidget(empty_page)
        self.table = BackupPlanTableView()
        self.table.setObjectName("backup_preview_table")
        self.model = BackupPlanTableModel(self)
        self.proxy = BackupPlanFilterModel(self)
        self.proxy.setSourceModel(self.model)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(35)
        self.vault_preview = VaultPreview(self.table, self.model.set_rows)
        self.vault_preview.selection_changed.connect(self._selection_changed)
        self.preview_stack.addWidget(self.vault_preview)
        preview_layout.addWidget(self.preview_stack, 1)
        self.body.setStretch(2, 1)

        actions = QHBoxLayout()
        self.daily_sync = daily_sync_option(settings.get("reuse_attachments") is True)
        actions.addWidget(self.daily_sync)
        actions.addStretch()
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("Cancel")
        self.cancel_button.hide()
        actions.addWidget(self.cancel_button)
        self.deep_button = QPushButton("完整校验非视频内容")
        self.deep_button.setToolTip("只读。重新读取两端每个非视频文件并计算 SHA-256。点击同步才会修改目标。")
        actions.addWidget(self.deep_button)
        self.analyze_button = QPushButton("预览变更")
        actions.addWidget(self.analyze_button)
        self.execute_button = QPushButton("开始备份")
        self.execute_button.setObjectName("Primary")
        actions.addWidget(self.execute_button)
        self.root_layout.addLayout(actions)

        self.to_local_button.clicked.connect(lambda: self.set_direction("to_local"))
        self.to_portable_button.clicked.connect(lambda: self.set_direction("to_portable"))
        self.local_picker.changed.connect(self._inputs_changed)
        self.portable_picker.changed.connect(self._inputs_changed)
        self.filter_tabs.currentChanged.connect(self._filter_changed)
        self.copy_button.clicked.connect(self.copy_selected_target_paths)
        self.table.selectionModel().selectionChanged.connect(
            lambda *_: self.refresh_actions()
        )
        self.analyze_button.clicked.connect(lambda: self._start_analyze(False))
        self.daily_sync.toggled.connect(self._daily_sync_changed)
        self.deep_button.clicked.connect(lambda: self._start_analyze(True))
        self.execute_button.clicked.connect(self._start_execute)
        self.cancel_button.clicked.connect(self.cancel_requested)
        self._initializing = False
        self._refresh_direction_text()
        self._filter_changed(0)
        self.refresh_actions()

    def settings_payload(self) -> dict[str, Any]:
        return {
            "local_path": self.local_picker.value,
            "portable_path": self.portable_picker.value,
            "direction": self.direction,
            "reuse_attachments": self.daily_sync.isChecked(),
        }

    def repository_paths(self) -> tuple[str, ...]:
        return tuple(
            value
            for value in (self.local_picker.value, self.portable_picker.value)
            if value
        )

    def _paths(self) -> tuple[str, str]:
        local = self.local_picker.value
        portable = self.portable_picker.value
        return (portable, local) if self.direction == "to_local" else (local, portable)

    def _endpoint_names(self) -> tuple[str, str]:
        local = _endpoint_label("笔记本", self.local_picker.value)
        portable = _endpoint_label("移动硬盘", self.portable_picker.value)
        return (portable, local) if self.direction == "to_local" else (local, portable)

    @staticmethod
    def _normalized_path(path: str) -> str:
        value = path
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return os.path.normcase(os.path.realpath(os.path.expanduser(value)))

    def _plan_matches_paths(self) -> bool:
        if self.plan is None or self.plan.mode != SYNC_MODE_NO_VIDEO:
            return False
        source, target = self._paths()
        return (
            self._normalized_path(source) == self._normalized_path(self.plan.source)
            and self._normalized_path(target) == self._normalized_path(self.plan.target)
        )

    def _refresh_direction_text(self) -> None:
        to_local = self.direction == "to_local"
        source, target = self._paths()
        source_name, target_name = self._endpoint_names()
        for button, checked in (
            (self.to_local_button, to_local),
            (self.to_portable_button, not to_local),
        ):
            blocker = QSignalBlocker(button)
            button.setChecked(checked)
            del blocker
        self.direction_label.setText(f"{source_name}  →  {target_name}")
        self.direction_label.setToolTip(f"本次只读取：{source}\n本次仅修改非视频内容：{target}")
        self.source_safety_label.setToolTip(f"来源仓库不覆盖、不删除：\n{source}")
        self.target_effect_label.setToolTip(
            f"非视频新增、覆盖和删除只发生在：\n{target}\n目标已有视频始终保留。"
        )
        self.preview_title.setText(f"非视频差异预览 · 仅修改{target_name}")
        self.execute_button.setText(f"同步到{target_name}")
        self.model.set_context(source, target, source_name, target_name)

    @Slot()
    def _daily_sync_changed(self) -> None:
        self._invalidate_plan("手动同步方式已更改，下次按当前选择分析。")
        self.settings_changed.emit()

    @Slot()
    def _inputs_changed(self, *_: Any) -> None:
        if self._initializing:
            return
        if not self._global_busy and not self._task_active:
            self._engine.content_cache.close()
        if self._task_active and self._task_kind == "sync":
            self.cancel_requested.emit()
        self._invalidate_plan("仓库位置已改变，旧预览与确认已清除。")
        self._refresh_direction_text()
        self.settings_changed.emit()

    def set_direction(self, direction: str) -> None:
        if direction not in {"to_local", "to_portable"}:
            raise ValueError("同步方向无效")
        if self._task_active or self._global_busy:
            self._refresh_direction_text()
            return
        if self.direction == direction:
            self._refresh_direction_text()
            return
        self.direction = direction
        self._invalidate_plan("同步方向已改变，旧预览与确认已清除。")
        self._refresh_direction_text()
        self.settings_changed.emit()

    def _invalidate_plan(self, message: str) -> None:
        self.plan = None
        self._reviewed_plan = None
        if self._sync_request is not None and self._sync_request.intent is SyncIntent.PREVIEW:
            self._sync_request = None
        self.vault_preview.set_groups({})
        self.preview_stack.setCurrentIndex(0)
        self.empty_title.setText("等待分析非视频差异")
        self.empty_detail.setText("可先预览非视频变更，再点击同步执行。直接同步会先显示本轮差异。")
        for value in self.summary_values.values():
            value.setText("—")
        for index, (name, _actions) in enumerate(BACKUP_FILTERS):
            self.filter_tabs.setTabText(index, name)
        if not self._task_active:
            self.set_status(message)
        self.refresh_actions()

    def invalidate_confirmation(self) -> None:
        if self._reviewed_plan is not None or (
                self._sync_request is not None and self._sync_request.intent is SyncIntent.PREVIEW):
            self._invalidate_plan("可重新预览，或直接同步并确认本轮非视频差异。")

    @Slot(int)
    def _filter_changed(self, index: int) -> None:
        selected = BACKUP_FILTERS[max(0, index)][1]
        self.proxy.set_actions(selected)
        self.vault_preview.set_actions(selected)
        self.preview_stack.setCurrentIndex(1 if self.vault_preview.model.rowCount() else 0)
        if self.plan is not None and not self.vault_preview.model.rowCount():
            self.empty_title.setText("此分类没有项目")
            self.empty_detail.setText("可切换上方分类查看完整预览和已排除的视频。")
        QTimer.singleShot(0, self.table, self.table.fit_columns)

    def _start_analyze(self, deep: bool) -> None:
        self._start_backup(SyncIntent.PREVIEW, deep)

    def _start_execute(self) -> None:
        self._start_backup(SyncIntent.MANUAL)

    def _start_backup(self, intent: SyncIntent, deep: bool = False, *, display_selection=None) -> None:
        if self._task_active or self._global_busy:
            return
        if intent is SyncIntent.MANUAL and self._external_recovery_pending:
            self.set_status("存在待恢复事务，已阻止新的仓库备份写入。", "warning")
            return
        source, target = self._paths()
        if not source or not target:
            self.set_status("请先填写笔记本轻量仓库和移动硬盘完整仓库。", "warning")
            return
        if intent is SyncIntent.MANUAL and (input_error := sync_input_error(source, target)):
            self.set_status(input_error, "warning")
            return
        reviewed = self._reviewed_plan if intent is SyncIntent.MANUAL else None
        if reviewed is not None and not self._selection_ready():
            return
        selected = self.vault_preview.partial_selection if reviewed is not None else None
        self._reviewed_plan = None
        if reviewed is None:
            self._invalidate_plan("正在读取两个仓库。")
        self.last_result = None
        self._refresh_direction_text()
        engine = self._engine
        source_name, target_name = self._endpoint_names()
        request = SyncRequest(source, target, source_name, target_name, SYNC_MODE_NO_VIDEO, intent, deep, reviewed,
                              selected, display_selection=display_selection, reuse_attachments=self.daily_sync.isChecked())

        def operation(cancel, progress, confirm=None):
            def approve(plan):
                return confirm(TaskConfirmation(*confirmation_text(request, plan), payload=preview_copy(plan)))

            return run_sync(
                engine, request, cancel, progress,
                confirm=approve if confirm is not None else None,
                executing=lambda _: progress(Progress("execute", "正在同步非视频内容。")),
            )

        self._sync_request = request
        self._byte_rate = ByteRate()
        if intent is SyncIntent.MANUAL:
            self.start_task("sync", ConfirmableOperation(operation))
        else:
            self.start_task("analyze_deep" if deep else "analyze", operation)
        if not self._task_active:
            self._sync_request = None
            return
        action = "复核已预览的变更" if reviewed is not None else "完整内容校验" if deep else "分析非视频差异"
        self.set_status(f"正在{action} · {source_name} → {target_name}", "busy")
        self.message_logged.emit(f"无视频备份{action}：{source} → {target}")

    def task_confirmation(self, prompt: TaskConfirmation) -> bool:
        plan = prompt.payload
        self._accept_plan(plan)
        if self.plan is not plan:
            return False
        self.set_status("等待确认本轮方向和非视频差异。", "busy")
        return True

    def _display_plan(self, plan: SyncPlan, *, initial=None) -> bool:
        if plan.mode != SYNC_MODE_NO_VIDEO:
            self._invalidate_plan("后台返回了错误的同步模式，请重新分析。")
            self.set_status("后台返回了错误的同步模式，已拒绝预览。", "error")
            return False
        self.plan = plan
        if not self._plan_matches_paths():
            self._invalidate_plan("分析期间路径或方向发生变化，请重新分析。")
            self.set_status("分析期间路径或方向发生变化，请重新分析。", "warning")
            return False
        source_name, target_name = self._endpoint_names()
        self.model.set_context(plan.source, plan.target, source_name, target_name)
        self.vault_preview.set_groups(sync_groups(plan), initial=initial)
        self._update_summary(plan.counts, plan.bytes_to_copy)
        counts = plan.counts
        complete = plan.can_select_vaults
        for index, (name, actions) in enumerate(BACKUP_FILTERS):
            if not complete:
                self.filter_tabs.setTabText(index, name)
                continue
            total = (
                len(plan.items)
                if actions is None
                else sum(counts.get(action, 0) for action in actions)
            )
            self.filter_tabs.setTabText(index, f"{name} {total:,}")
        self.filter_tabs.setCurrentIndex(0)
        self._filter_changed(0)
        return True

    def _accept_plan(self, plan: SyncPlan, *, initial=None) -> None:
        if not self._display_plan(plan, initial=initial):
            return
        _, target_name = self._endpoint_names()
        counts = plan.counts
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(1000)
        excluded_bytes = max(plan.excluded_source_bytes, plan.excluded_target_bytes)
        if not plan.can_execute:
            detail = plan.errors[0] if plan.errors else "存在无法安全处理的路径。"
            hint = "可取消勾选异常仓库，再备份其他仓库。" if plan.can_select_vaults else "本轮无法备份。"
            self.set_status(f"{hint} {detail}", "error")
        elif not plan.has_changes and (counts["verify"] or counts["baseline"]):
            pending = f" 另有 {counts['defer']:,} 个活动配置待备份。" if counts["defer"] else ""
            detail = f"{counts['verify']:,} 个非视频文件待复核，点击同步会核实正文。" if counts["verify"] else ""
            if counts["baseline"]:
                detail += f"{counts['baseline']:,} 个文件沿用记录，可用完整校验非视频内容核实正文。"
            self.set_status(detail + pending)
            self.empty_title.setText("尚未发现需要写入的变更")
            self.empty_detail.setText(detail)
        elif not plan.has_changes and counts["defer"]:
            self.set_status(f"{counts['defer']:,} 个活动配置待备份，可在保存完成后重新预览。", "warning")
        elif not plan.has_changes:
            self.set_status(
                f"本轮扫描中两端非视频内容一致，已排除 {counts['exclude']:,} 个视频"
                f"（约 {format_bytes(excluded_bytes)}）。",
                "success",
            )
        elif initial is not None:
            self.set_status("实时同步后仍有非视频差异，可查看明细。", "warning")
        else:
            hint = "同步时需确认清空非视频内容。" if would_empty_target(plan) else f"点击“同步到{target_name}”即可执行。"
            if counts["defer"]:
                hint += f" {counts['defer']:,} 个活动配置及删除留待下次同步。"
            if counts["verify"]:
                hint += f" 写入前会复核 {counts['verify']:,} 个上次一致的文件。"
            if counts["baseline"]:
                hint += f" {counts['baseline']:,} 个文件沿用记录。"
            self.set_status(f"已排除 {counts['exclude']:,} 个视频。{hint}", "success")
        self.message_logged.emit(
            f"无视频备份分析完成：新增 {counts['add']} 文件 / {counts['mkdir']} 文件夹，"
            f"更新 {counts['update']}，重命名 {counts['rename']}，"
            f"删除 {counts['delete']} 文件 / {counts['rmdir']} 文件夹，"
            f"排除视频 {counts['exclude']}，跳过 {counts['skip']}。"
            + (f" {plan.analysis_summary}。" if plan.analysis_summary else "")
        )
        if counts["defer"]:
            for path in plan.pending_settings:
                self.message_logged.emit(f"待同步配置：{path}")

    def _update_summary(self, counts, size):
        if self.plan is not None and not self.plan.can_select_vaults:
            self.preview_title.setText("非视频差异预览未完成")
            for value in self.summary_values.values():
                value.setText("—")
            return
        self.summary_values["add"].setText(f"{counts['add'] + counts['mkdir']:,}")
        self.summary_values["update"].setText(f"{counts['update'] + counts['rename']:,}")
        self.summary_values["delete"].setText(f"{counts['delete'] + counts['rmdir']:,}")
        self.summary_values["exclude"].setText(f"{counts['exclude']:,}")
        self.summary_values["bytes"].setText(format_bytes(size))

    def _selection_ready(self):
        return (self._reviewed_plan is None or bool(self.vault_preview.selection)
                and (not self._reviewed_plan.has_changes and self._reviewed_plan.can_execute
                     or self.vault_preview.can_sync(self._reviewed_plan.vaults)))

    def _selection_changed(self):
        if self.plan is not None:
            self._update_summary(*self.vault_preview.totals(self.plan.vaults))
            if self._reviewed_plan is not None:
                self.set_status("已更新本轮范围，请核对所选变更。" if self._selection_ready()
                                else "请勾选有变更且可执行的仓库。")
        self.refresh_actions()

    def _accept_result(self, result: SyncResult) -> None:
        self.last_result = result
        self._reviewed_plan = None
        target_name = self._sync_request.target_name
        remaining = result.remaining_plan
        if remaining is not None and self._display_plan(remaining, initial=result.selected_vaults):
            self.preview_title.setText(f"同步后剩余非视频差异 · {target_name}")
            if remaining.can_execute and not remaining.has_changes and not remaining.pending_settings:
                self.empty_title.setText("没有待同步的非视频变更")
                self.empty_detail.setText("沿用记录的文件可用完整校验非视频内容核实正文。" if remaining.counts["baseline"]
                                          else "本轮结束时已核对两端。可在“排除视频”中查看保留项。")
        else:
            self._invalidate_plan("剩余差异尚未核实。")
            self.preview_title.setText("剩余非视频差异尚未核实")
            self.empty_title.setText("需要重新预览变更")
            self.empty_detail.setText(result.preview_error or "本轮结束前未取得完整清单。")
        summary = (
            f"复制 {result.copied_files:,} 个文件（{format_bytes(result.copied_bytes)}），"
            f"删除 {result.deleted_files:,} 个文件、{result.deleted_dirs:,} 个文件夹"
        )
        if result.renamed_items:
            summary += f"，重命名 {result.renamed_items:,} 项"
        if result.baseline_files:
            summary += f"，另有 {result.baseline_files:,} 个文件沿用记录"
        if result.status == "success" and result.preview_error:
            self.set_status("所选备份操作已完成，剩余差异尚未核实。请重新预览。", "warning")
            self.status_label.setToolTip(result.preview_error)
        elif result.status == "success":
            self.set_status(
                f"仓库备份完成：{target_name}{summary}；所有视频保持原样。",
                "success",
            )
            self.progress_bar.setValue(1000)
        elif result.status == "pending":
            self.set_status(f"{summary}。{result.pending_summary()}", "warning")
            self.status_label.setToolTip(self.status_label.text() + "\n" + "\n".join(result.pending_details()))
        elif result.status == "cancelled":
            self.set_status(
                f"备份已取消；已完成部分保留，视频未处理。请重新分析。{summary}",
                "warning",
            )
        else:
            detail = result.errors[0] if result.errors else "未知错误"
            if result.preflight_failed:
                self.set_status(f"执行前复核失败，仓库尚未修改。请重新预览。{detail}", "warning")
            else:
                self.set_status(f"备份未完整完成：{summary}。首个问题：{detail}", "error")
        self.message_logged.emit(self.status_label.text())
        if result.timing_summary:
            self.message_logged.emit(result.timing_summary)
        for detail in result.pending_details():
            self.message_logged.emit(f"待同步配置：{detail}")
        for entry in result.deletion_log(self._sync_request.target):
            self.message_logged.emit(entry)
        if result.preview_error:
            self.message_logged.emit(f"剩余差异复核未完成：{result.preview_error}")

    def task_progress(self, event: Progress) -> None:
        if self._sync_request is None or event.activity is None:
            super().task_progress(event)
            return
        self.current_file.show()
        show_progress(event, self._sync_request, "无视频备份", self._byte_rate, self.set_status,
                      self.progress_detail, self.current_file, self.progress_bar)

    def task_finished(self, status: str, payload: Any) -> None:
        self.current_file.hide()
        kind = self._task_kind
        super().task_finished(status, payload)
        if status == "ok":
            if isinstance(payload, SyncPlan):
                if self._sync_request is not None:
                    if (self._sync_request.intent is SyncIntent.PREVIEW
                            and self._engine.prepared(payload) and payload.can_select_vaults):
                        self._reviewed_plan = payload
                    selection = self._sync_request.display_selection
                    self._accept_plan(payload if selection is not None else preview_copy(payload), initial=selection)
                    if selection is not None and self.plan is not None:
                        self.preview_title.setText(f"实时同步后剩余非视频差异 · {self._sync_request.target_name}")
                    if kind == "sync" and self.plan and self.plan.can_execute and not self.plan.has_changes:
                        self.preview_title.setText(f"同步后剩余非视频差异 · {self._sync_request.target_name}")
            elif kind == "sync":
                self._accept_result(payload)
        elif kind.startswith("analyze"):
            self._invalidate_plan(
                "分析已取消，请重新开始。" if status == "cancelled" else str(payload)
            )
        elif kind == "sync":
            self._invalidate_plan("剩余非视频差异尚未核实。")
            self.set_status(
                "本轮已取消，尚未执行写入。"
                if status == "cancelled"
                else str(payload),
                "warning" if status == "cancelled" else "error",
            )
        self._task_kind = ""
        self._sync_request = None
        self.refresh_actions()

    @Slot()
    def copy_selected_target_paths(self) -> None:
        values = [
            index.siblingAtColumn(BackupPlanTableModel.TARGET_COLUMN).data()
            for index in self.table.selectionModel().selectedRows()
        ]
        values = [str(value) for value in values if value]
        if values:
            QApplication.clipboard().setText("\n".join(values))

    def refresh_actions(self) -> None:
        if not hasattr(self, "local_picker"):
            return
        available = not self._global_busy and not self._task_active
        self.daily_sync.setEnabled(available)
        self.local_picker.set_controls_enabled(available)
        self.portable_picker.set_controls_enabled(available)
        self.to_local_button.setEnabled(available)
        self.to_portable_button.setEnabled(available)
        source, target = self._paths()
        paths_ready = bool(source and target)
        self.analyze_button.setEnabled(available and paths_ready)
        self.deep_button.setEnabled(available and paths_ready)
        input_error = sync_input_error(source, target)
        self.vault_preview.model.editable = available and self._reviewed_plan is not None
        self.execute_button.setEnabled(available and not input_error and not self._external_recovery_pending
                                      and self._selection_ready())
        self.execute_button.setToolTip(input_error or f"仅修改 {target} 的非视频内容；{source} 只读取。")
        self.cancel_button.setVisible(self._task_active)
        self.cancel_button.setEnabled(self._task_active)
        self.copy_button.setEnabled(
            available and bool(self.table.selectionModel().selectedRows())
        )


__all__ = [
    "BACKUP_FILTERS",
    "BackupPlanTableModel",
    "BackupPlanTableView",
    "VaultBackupPage",
]
