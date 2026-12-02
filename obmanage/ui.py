from __future__ import annotations

import logging
import ctypes
from ctypes import wintypes
import ntpath
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QObject,
    QRectF,
    QSignalBlocker,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QTime,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QTableView,
    QTabBar,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from .engine import SYNC_MODE_MIRROR, SyncEngine
from .models import PlanItem, Progress, SyncCancelled, SyncError, SyncPlan, SyncResult, format_bytes
from .paths import validate_state_separation
from .scheduler import Scheduler
from .settings import SettingsStore
from .tasking import ConfirmationDialog, ConfirmationExchange, FeatureWorker, TaskConfirmation
from .sync_workflow import (
    SyncIntent, SyncRequest, confirmation_text, preview_copy, run_sync, sync_input_error,
    would_empty_target,
)
from .pages.backup import BackupPlanTableModel, BackupPlanTableView, VaultBackupPage
from .pages.archive import ArchivePage
from .pages.common import FeaturePage, PathPicker
from .pages.controls import DropDownCombo
from .pages.create_vault import CreateVaultPage
from .pages.vault_selection import CatalogPresentationCache, VaultSelection
from .pages.vault_preview import WRITE_ACTIONS, VaultPreview, daily_sync_option, sync_groups
from .vault_scope import VaultScope
from .pages.icons import action_icon
from .pages.incremental import IncrementalPage
from .pages.distribution import ComSyncPage, DeploymentPreviewTableModel, approval_details, deployment_groups
from .management.comsync_workflow import SyncApproval
from .pages.registry import FEATURES
from .pages.realtime import RealtimePanel
from .realtime import automatic_overlap
from .pages.statistics import StatisticsPage
from .pages.trash_cleanup import TrashCleanupPage
from .pages.transactions import TransactionsPage
from .pages.logs import OperationLogDialog
from .operation_log import append_entry, new_entry, read_entries


BACKUP_MAINTENANCE_INTERVAL_SECONDS = 60 * 60

ACTION_NAMES = {
    "add": "新增文件",
    "update": "更新文件",
    "rename": "重命名",
    "delete": "删除文件",
    "skip": "跳过",
    "mkdir": "新增文件夹",
    "rmdir": "删除文件夹",
    "error": "无法处理",
    "defer": "待下次同步",
    "verify": "待复核",
    "baseline": "沿用记录",
}
ACTION_COLORS = {
    "add": "#27735B",
    "mkdir": "#27735B",
    "update": "#326B94",
    "rename": "#326B94",
    "delete": "#AD5748",
    "rmdir": "#AD5748",
    "skip": "#79848B",
    "error": "#AD5748",
}
FILTERS = (
    ("待执行", {"add", "mkdir", "update", "rename", "delete", "rmdir", "error", "defer"}),
    ("全部", None),
    ("新增", {"add", "mkdir"}),
    ("更新", {"update", "rename"}),
    ("删除", {"delete", "rmdir"}),
    ("跳过", {"skip"}),
    ("异常", {"error"}),
    ("待复核", {"verify"}),
    ("沿用记录", {"baseline"}),
)


def drive_label(path: str) -> str:
    """Show the configured drive/share, including Windows paths in headless tests."""
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    drive = ntpath.splitdrive(path)[0]
    return drive.upper() if len(drive) == 2 and drive[1] == ":" else drive


def endpoint_label(name: str, path: str) -> str:
    drive = drive_label(path)
    return f"{name}（{drive}）" if drive else name


def absolute_item_path(root: str, relative: str) -> str:
    if not root:
        return relative
    if ntpath.splitdrive(root)[0]:
        return ntpath.normpath(ntpath.join(root, relative))
    return os.path.abspath(os.path.join(root, relative))


def app_icon() -> QIcon:
    """An original, legible document-and-arrow icon for the window and tray."""
    pixmap = QPixmap(128, 128)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#2E526D"))
    painter.drawRoundedRect(QRectF(2, 2, 124, 124), 28, 28)
    painter.setBrush(QColor("#96B6C7"))
    painter.drawRoundedRect(QRectF(28, 27, 51, 62), 7, 7)
    painter.setBrush(QColor("#F4F8FA"))
    painter.drawRoundedRect(QRectF(41, 40, 51, 62), 7, 7)
    painter.setPen(QPen(QColor("#2E526D"), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.drawLine(54, 71, 80, 71)
    painter.drawLine(72, 62, 81, 71)
    painter.drawLine(72, 80, 81, 71)
    painter.end()
    return QIcon(pixmap)


class PlanTableModel(QAbstractTableModel):
    """Keep a large vault preview in a plain list, without per-cell widgets."""

    ACTION_COLUMN, TARGET_COLUMN, SIZE_COLUMN, REASON_COLUMN = range(4)
    HEADERS = ("操作", "实际修改位置", "大小", "说明")

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.items: list[PlanItem] = []
        self.source_path = ""
        self.target_path = ""
        self.source_name = "来源仓库"
        self.target_name = "目标仓库"

    def set_context(self, source: str, target: str, source_name: str, target_name: str) -> None:
        self.beginResetModel()
        self.source_path, self.target_path = source, target
        self.source_name, self.target_name = source_name, target_name
        self.endResetModel()

    def action_text(self, item: PlanItem) -> str:
        if item.action in ("delete", "rmdir"):
            return f"仅从{self.target_name}删除"
        if item.action == "skip":
            return "跳过 · 无需修改"
        if item.action == "defer":
            return "待下次同步"
        if item.action == "verify":
            return "待复核正文"
        if item.action == "baseline":
            return "沿用记录"
        if item.action == "error":
            return "无法处理"
        verb = {"add": "新增", "mkdir": "新建文件夹", "update": "覆盖更新", "rename": "重命名"}.get(item.action, item.action)
        return f"在{self.target_name}{verb}"

    def reason_text(self, item: PlanItem) -> str:
        if item.action in ("delete", "rmdir"):
            return "来源中已不存在"
        if item.action == "add":
            return "目标缺少此文件，复制来源内容"
        if item.action == "mkdir":
            return "目标缺少此文件夹"
        if item.action == "update":
            return "内容不同，使用来源版本"
        return item.reason.replace("源端", f"{self.source_name}来源").replace("目标端", self.target_name).replace("源仓库", self.source_name)

    def set_items(self, items: list[PlanItem]) -> None:
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section] if 0 <= section < len(self.HEADERS) else None
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self.items):
            return None
        item = self.items[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if column == self.ACTION_COLUMN:
                return self.action_text(item)
            if column == self.TARGET_COLUMN:
                return absolute_item_path(self.target_path, item.relative_path)
            if column == self.SIZE_COLUMN:
                return "—" if item.action in ("mkdir", "rmdir") else format_bytes(item.size)
            return self.reason_text(item)
        if role == Qt.ItemDataRole.UserRole:
            return item.action
        if role == Qt.ItemDataRole.ToolTipRole:
            return (
                f"{self.action_text(item)}\n"
                f"实际修改位置：{'无' if item.action in ('skip', 'verify', 'baseline', 'error') else absolute_item_path(self.target_path, item.relative_path)}\n"
                f"目标位置：{absolute_item_path(self.target_path, item.relative_path)}\n"
                f"对应来源：{absolute_item_path(self.source_path, item.relative_path)}\n"
                f"{self.reason_text(item)}\n"
                f"{item.reason}\n"
                f"{self.source_name}只读取，不覆盖或删除。"
            )
        if role == Qt.ItemDataRole.ForegroundRole and column == 0:
            return QColor(ACTION_COLORS.get(item.action, "#273A46"))
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if column == 2:
                return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        return None


class PlanFilterModel(QSortFilterProxyModel):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.actions: set[str] | None = None

    def set_actions(self, actions: set[str] | None) -> None:
        self.beginFilterChange()
        self.actions = actions
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:
        if self.actions is None:
            return True
        return self.sourceModel().items[row].action in self.actions


class ResponsivePlanTableView(QTableView):
    """Give every viewport pixel to a column, including after scrollbar changes."""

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
            # A filter can add/remove the vertical scrollbar without resizing
            # the table itself. Fit to the viewport after Qt updates its layout.
            QTimer.singleShot(0, self, self.fit_columns)
        return result

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self.fit_columns()

    @Slot()
    def fit_columns(self) -> None:
        if self.model() is None or self.model().columnCount() != len(PlanTableModel.HEADERS):
            return
        width = self.viewport().width()
        action_width, size_width = 210, 88
        flexible = max(80, width - action_width - size_width)
        path_width = round(flexible * 0.68)
        widths = (action_width, path_width, size_width, flexible - path_width)
        for column, column_width in enumerate(widths):
            self.horizontalHeader().resizeSection(column, column_width)


class SyncWorker(QThread):
    progress = Signal(object)
    completed = Signal(object)
    confirmation_requested = Signal(object)
    execution_started = Signal(object)

    def __init__(
        self,
        engine: SyncEngine,
        request: SyncRequest,
        cancel: threading.Event,
    ) -> None:
        super().__init__()
        self.engine = engine
        self.request = request
        self.cancel = cancel
        self.confirmation_exchange = (
            ConfirmationExchange(self.confirmation_requested.emit, cancel)
            if request.intent is SyncIntent.MANUAL else None
        )
        self.last_progress = 0.0
        self.last_phase = ""
        self._rate_key: tuple[str, str] | None = None
        self._rate_started = 0.0
        self._rate_initial_bytes = 0
        self._rate_last_bytes = 0
        self._copy_started = 0.0
        self._copy_initial_bytes = 0

    def _progress(self, progress: Progress) -> None:
        # Avoid flooding the GUI event queue when scanning tens of thousands of files.
        now = time.monotonic()
        # Calculate timing before throttling, so a fast source→target hash boundary
        # cannot be missed by the UI and counted as one progressively slower file.
        key = (progress.phase, progress.relative_path)
        if key != self._rate_key or progress.completed_bytes < self._rate_last_bytes:
            self._rate_key = key
            self._rate_started = now
            self._rate_initial_bytes = progress.completed_bytes
        self._rate_last_bytes = progress.completed_bytes
        if progress.phase in ("copy", "copied"):
            if not self._copy_started:
                self._copy_started = now
                self._copy_initial_bytes = progress.completed_bytes
            progress._rate_started = self._copy_started
            progress._rate_initial_bytes = self._copy_initial_bytes
        else:
            progress._rate_started = self._rate_started
            progress._rate_initial_bytes = self._rate_initial_bytes
        if now - self.last_progress >= 0.08 or (progress.phase == "done" and self.last_phase != "done"):
            self.last_progress = now
            self.last_phase = progress.phase
            self.progress.emit(progress)

    @Slot()
    def run(self) -> None:
        try:
            result = run_sync(self.engine, self.request, self.cancel, self._progress,
                              confirm=self._confirm, executing=self._executing)
            self.completed.emit(("ok", result))
        except SyncCancelled:
            self.completed.emit(("cancelled", None))
        except Exception as exc:
            self.completed.emit(("error", f"{type(exc).__name__}: {exc}"))

    def _confirm(self, plan: SyncPlan) -> bool | frozenset[str]:
        if self.confirmation_exchange is None:
            return False
        return self.confirmation_exchange.ask(
            TaskConfirmation(*confirmation_text(self.request, plan), payload=preview_copy(plan))
        )

    def _executing(self, plan: SyncPlan) -> None:
        self.execution_started.emit(
            preview_copy(plan) if self.request.intent is SyncIntent.SCHEDULED else None
        )


STYLE = """
QMainWindow, QDialog { background: #F3F5F4; }
QWidget { color: #23353F; font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"; font-size: 13px; }
QLabel { background: transparent; }
QLabel#Brand { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; }
QLabel#PageTitle { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; }
QFrame#Navigation { background: #E9EEEF; border-right: 1px solid #D9E1E3; }
QLabel#NavBrand { color: #294F66; font-size: 17px; font-weight: 700; }
QLabel#NavCaption { color: #7A898F; font-size: 11px; padding: 1px 5px; }
QPushButton#NavButton { min-height: 38px; text-align: left; padding: 1px 12px; background: transparent; border: 1px solid transparent; color: #50646F; }
QPushButton#NavButton:hover { background: #F4F7F7; border-color: #DCE4E6; }
QPushButton#NavButton:checked { background: #FFFFFF; border-color: #D5E0E4; color: #28536C; font-weight: 600; }
QPushButton#NavUtility { min-height: 32px; text-align: left; padding: 1px 12px; background: transparent; border: 1px solid transparent; color: #60747E; }
QPushButton#NavUtility:hover { background: #F4F7F7; border-color: #DCE4E6; color: #274E69; }
QLabel#Subtitle, QLabel#Muted { color: #758189; font-size: 12px; }
QLabel#SectionTitle { font-size: 14px; font-weight: 600; }
QLabel#Direction { font-size: 13px; font-weight: 600; color: #315F7B; }
QLabel#SourceSafety { color: #27735B; font-size: 12px; }
QLabel#TargetEffect { color: #845B35; font-size: 12px; }
QLabel#Badge { background: #E5EBED; color: #48626F; border-radius: 12px; padding: 7px 12px; font-size: 12px; }
QFrame#Panel, QFrame#Stat { background: #FFFFFF; border: 1px solid #DFE5E5; border-radius: 12px; }
QLabel#StatLabel { color: #6A7980; font-size: 12px; }
QLabel#StatValue { font-size: 21px; font-weight: 600; }
QLineEdit, QComboBox, QSpinBox, QTimeEdit { min-height: 32px; border: 1px solid #DAE1E3; border-radius: 6px; background: #FAFBFB; padding: 1px 10px; selection-background-color: #DCE9F0; selection-color: #23353F; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTimeEdit:focus { border-color: #7195AA; background: #FFFFFF; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QTimeEdit:disabled { color: #929CA2; background: #F2F4F4; }
QComboBox::drop-down { width: 22px; border: none; }
QSpinBox::up-button, QTimeEdit::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 20px; height: 17px; border-left: 1px solid #DAE1E3; }
QSpinBox::down-button, QTimeEdit::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 20px; height: 17px; border-left: 1px solid #DAE1E3; }
QComboBox QAbstractItemView { background: #FFFFFF; border: 1px solid #DDE4E5; selection-background-color: #E9F0F3; selection-color: #23353F; padding: 4px; }
QPushButton { background: #FFFFFF; border: 1px solid #D9E1E3; border-radius: 7px; min-height: 34px; padding: 1px 15px; font-weight: 500; }
QPushButton:hover { background: #F1F5F6; border-color: #ADC0C9; }
QPushButton:pressed { background: #E6EDF0; }
QPushButton:disabled { color: #A2AAAD; background: #F1F3F3; border-color: #E3E7E7; }
QPushButton#DirectionChoice { min-height: 30px; font-size: 13px; }
QPushButton#DirectionChoice:checked { background: #EAF2F6; color: #254E68; border: 2px solid #60859B; font-weight: 600; }
QPushButton#DirectionChoice:disabled { color: #8296A0; border-color: #D4DEE3; }
QPushButton#Primary { background: #315F7B; color: #FFFFFF; border: 1px solid #315F7B; font-weight: 600; padding: 1px 24px; }
QPushButton#Primary:hover { background: #264F69; border-color: #264F69; }
QPushButton#Primary:pressed { background: #203F55; }
QPushButton#Primary:disabled { background: #C6D2D9; border-color: #C6D2D9; color: #F7F9FA; }
QPushButton#TextButton { background: transparent; border-color: transparent; color: #5B7180; padding-left: 3px; }
QPushButton#TextButton:hover { color: #274E69; background: #E9EEEF; }
QPushButton[pathAction="true"] { min-height: 26px; padding: 1px 11px; }
QPushButton#Cancel { color: #A04F44; }
QCheckBox { spacing: 8px; }
QTabBar { background: transparent; }
QTabBar::tab { color: #78868D; background: transparent; padding: 9px 13px 8px; border-bottom: 2px solid transparent; font-size: 12px; }
QTabBar::tab:selected { color: #315F7B; border-bottom: 2px solid #315F7B; }
QTabBar::tab:hover { background: #F2F6F7; }
QTableView { background: #FFFFFF; border: none; border-top: 1px solid #EBEFEF; selection-background-color: #EAF1F5; selection-color: #23353F; gridline-color: #DEE5E8; outline: none; }
QTableView::item { padding: 0 10px; border-bottom: 1px solid #F0F3F4; border-right: 1px solid #DEE5E8; }
QTableView::item:selected { background: #EAF1F5; color: #23353F; }
QHeaderView::section { background: #F8FAFA; color: #74818A; border: none; border-bottom: 1px solid #DEE5E8; border-right: 1px solid #D3DDE1; padding: 8px 10px; text-align: left; font-size: 12px; font-weight: 400; }
QProgressBar { min-height: 5px; max-height: 5px; border: none; border-radius: 2px; background: #E8EDEF; }
QProgressBar::chunk { background: #5E8AA2; border-radius: 2px; }
QScrollBar:vertical { border: none; background: #F7F9F9; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #CFD9DC; border-radius: 4px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { border: none; background: #F7F9F9; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #CFD9DC; border-radius: 4px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QPlainTextEdit { border: 1px solid #DAE1E3; border-radius: 7px; background: #FFFFFF; padding: 9px; font-size: 12px; }
QMenu { background: #FFFFFF; border: 1px solid #DAE1E3; padding: 5px; }
QMenu::item { padding: 7px 28px 7px 13px; border-radius: 4px; }
QMenu::item:selected { background: #EAF1F5; }
QToolTip { color: #23353F; background: #FFFFFF; border: 1px solid #CCD7DC; padding: 5px; }
"""


class MainWindow(QMainWindow):
    """Application shell hosting one isolated page per repository-management feature."""

    def __init__(self, state_dir: Path) -> None:
        super().__init__()
        self.state_dir = Path(state_dir)
        self.store = SettingsStore(self.state_dir)
        self.settings_document = self.store.load_document()
        self.settings = self.settings_document.mirror
        self.scheduler = Scheduler()
        self._mirror_engine = SyncEngine(self.state_dir)
        self.plan: SyncPlan | None = None
        self._preview_request: SyncRequest | None = None
        self._reviewed_plan: SyncPlan | None = None
        self.last_result: SyncResult | None = None
        self._thread: QThread | None = None
        self._worker: SyncWorker | None = None
        self._feature_worker: FeatureWorker | None = None
        self._feature_page: FeaturePage | None = None
        self._feature_outcome: tuple[str, Any] | None = None
        self._worker_confirmation_dialog: ConfirmationDialog | None = None
        self._catalog_display = CatalogPresentationCache()
        self._cancel_event = threading.Event()
        self._pending_outcome: tuple[str, Any] | None = None
        self._operation = ""
        self._job_started = 0.0
        self._progress_key: tuple[str, str] | None = None
        self._progress_started = 0.0
        self._progress_initial_bytes = 0
        self._progress_last_bytes = 0
        self._copy_started = 0.0
        self._copy_initial_bytes = 0
        self._exit_requested = False
        self._tray_close_notified = False
        self._log_dialog: QDialog | None = None
        self._log_lines: list[str] = []
        self._log_context = None
        self._log_entries = []
        self._log_issues = []
        self._next_backup_maintenance = time.monotonic()
        self.live_panels: dict[str, RealtimePanel] = {}
        self._last_live_page = ""
        self._load_log()

        self.setWindowTitle("ObManage · Obsidian 仓库管理")
        self.setObjectName("main_window")
        self.setWindowIcon(app_icon())
        self.resize(1140, 920)
        self.setMinimumSize(980, 620)
        self.setStyleSheet(STYLE)
        self._build_ui()
        self._build_tray()
        self._connect_signals()
        self._refresh_direction_text()
        self.scheduler.configure(self.settings)
        self._refresh_schedule_controls()
        self._refresh_actions()
        self._timer = QTimer(self)
        self._timer.setInterval(500 if any(p.enabled for p in self.live_panels.values()) else 1000)
        self._timer.timeout.connect(self._timer_tick)
        self._timer.start()
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._persist)
        if self.store.last_error:
            self._log(self.store.last_error, feature="system", event="设置", level="warning")
            self._set_status("设置已重置，请检查同步位置。", "warning")

    @property
    def busy(self) -> bool:
        return self._thread is not None or self._feature_worker is not None

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        navigation = QFrame()
        navigation.setObjectName("Navigation")
        navigation.setFixedWidth(164)
        nav_layout = QVBoxLayout(navigation)
        nav_layout.setContentsMargins(10, 13, 10, 12)
        nav_layout.setSpacing(5)
        nav_brand = QHBoxLayout()
        nav_mark = QLabel()
        nav_mark.setPixmap(self.windowIcon().pixmap(27, 27))
        nav_mark.setFixedSize(29, 29)
        nav_brand.addWidget(nav_mark)
        nav_name = QLabel("ObManage")
        nav_name.setObjectName("NavBrand")
        nav_brand.addWidget(nav_name)
        nav_brand.addStretch()
        nav_layout.addLayout(nav_brand)
        nav_caption = QLabel("仓库管理中心")
        nav_caption.setObjectName("NavCaption")
        nav_layout.addWidget(nav_caption)
        nav_layout.addSpacing(8)
        self.navigation_group = QButtonGroup(self)
        self.navigation_group.setExclusive(True)
        self.navigation_buttons: dict[str, QPushButton] = {}
        for index, feature in enumerate(FEATURES):
            button = QPushButton(feature.short_title)
            button.setObjectName("NavButton")
            button.setCheckable(True)
            button.setProperty("pageKey", feature.key)
            button.setToolTip(feature.description)
            self.navigation_group.addButton(button, index)
            self.navigation_buttons[feature.key] = button
            nav_layout.addWidget(button)
            button.clicked.connect(lambda checked=False, key=feature.key: self._show_page(key))
        nav_layout.addStretch()
        self.nav_cancel_button = QPushButton("取消当前任务")
        self.nav_cancel_button.setObjectName("Cancel")
        self.nav_cancel_button.hide()
        nav_layout.addWidget(self.nav_cancel_button)
        self.logs_button = QPushButton("查看操作日志")
        self.logs_button.setObjectName("NavUtility")
        nav_layout.addWidget(self.logs_button)
        nav_hint = QLabel("可先预览，再按方向同步")
        nav_hint.setObjectName("NavCaption")
        nav_hint.setWordWrap(True)
        nav_layout.addWidget(nav_hint)
        shell.addWidget(navigation)

        self.page_stack = QStackedWidget()
        shell.addWidget(self.page_stack, 1)
        self.pages: dict[str, QWidget] = {}
        self.page_containers: dict[str, QWidget] = {}
        self._current_page_key = "mirror"
        self.mirror_page = QWidget()
        self.pages["mirror"] = self.mirror_page
        self.page_containers["mirror"] = self.mirror_page
        self.page_stack.addWidget(self.mirror_page)
        outer = QVBoxLayout(self.mirror_page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        self.content_scroll.setWidget(content)
        outer.addWidget(self.content_scroll, 1)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(20, 12, 20, 6)
        layout.setSpacing(8)

        header = QHBoxLayout()
        mark = QLabel()
        mark.setPixmap(self.windowIcon().pixmap(32, 32))
        mark.setFixedSize(32, 32)
        header.addWidget(mark)
        brand = QLabel("仓库镜像")
        brand.setObjectName("Brand")
        header.addWidget(brand)
        subtitle = QLabel("本机与移动硬盘之间的增量镜像")
        subtitle.setObjectName("Subtitle")
        header.addSpacing(8)
        header.addWidget(subtitle)
        header.addStretch()
        layout.addLayout(header)

        self.paths_panel = paths = QFrame()
        paths.setObjectName("Panel")
        paths_layout = QVBoxLayout(paths)
        paths_layout.setContentsMargins(14, 10, 14, 10)
        paths_layout.setSpacing(6)

        direction_row = QHBoxLayout()
        direction_row.setSpacing(10)
        paths_title = QLabel("同步方向")
        paths_title.setFixedWidth(90)
        direction_row.addWidget(paths_title)
        self.direction_to_local_button = QPushButton("带回本机  ·  移动硬盘 → 本机")
        self.direction_to_portable_button = QPushButton("带到移动硬盘  ·  本机 → 移动硬盘")
        for button in (self.direction_to_local_button, self.direction_to_portable_button):
            button.setObjectName("DirectionChoice")
            button.setCheckable(True)
            direction_row.addWidget(button, 1)
        self.direction_to_local_button.setToolTip("笔记本工作完成后，以移动硬盘仓库为准，更新当前电脑的仓库。")
        self.direction_to_portable_button.setToolTip("当前电脑工作完成后，以本机仓库为准，更新移动硬盘，随后带到另一台电脑。")
        paths_layout.addLayout(direction_row)

        source_row = QHBoxLayout()
        source_row.setSpacing(10)
        source_label = QLabel("本机仓库")
        source_label.setFixedWidth(90)
        source_row.addWidget(source_label)
        self.local_edit = QLineEdit(self.settings.local_path)
        self.source_edit = self.local_edit
        self.source_edit.setObjectName("local_edit")
        self.source_edit.setPlaceholderText("当前电脑（主机或笔记本）的 Obsidian 仓库")
        self.source_edit.setClearButtonEnabled(True)
        source_label.setBuddy(self.source_edit)
        source_row.addWidget(self.source_edit, 1)
        self.source_browse = QPushButton("选择文件夹")
        self.source_browse.setObjectName("source_browse")
        source_row.addWidget(self.source_browse)
        self.local_selection = self._vault_selection_buttons(
            source_row, self.local_edit.setText, lambda: self._browse(True),
            lambda: (self.local_edit.text().strip(),))
        paths_layout.addLayout(source_row)

        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_label = QLabel("移动硬盘仓库")
        target_label.setFixedWidth(90)
        target_row.addWidget(target_label)
        self.portable_combo = DropDownCombo()
        self.target_combo = self.portable_combo
        self.target_combo.setObjectName("portable_combo")
        self.target_combo.setEditable(True)
        self.target_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.target_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.target_combo.setMinimumContentsLength(10)
        self.target_combo.addItems(list(dict.fromkeys([self.settings.portable_path, *self.settings.recent_targets])))
        self.target_combo.setCurrentText(self.settings.portable_path)
        self.target_combo.lineEdit().setPlaceholderText("移动硬盘上的仓库根目录，可选择任意盘符")
        target_label.setBuddy(self.target_combo)
        target_row.addWidget(self.target_combo, 1)
        self.target_browse = QPushButton("选择文件夹")
        self.target_browse.setObjectName("target_browse")
        target_row.addWidget(self.target_browse)
        self.portable_selection = self._vault_selection_buttons(
            target_row, self.portable_combo.setCurrentText, lambda: self._browse(False),
            lambda: (self.portable_combo.currentText().strip(),))
        for button in (self.source_browse, self.target_browse):
            button.setText("浏览…")
            button.setIcon(action_icon("folder"))
        paths_layout.addLayout(target_row)
        self.direction_label = QLabel()
        self.direction_label.setObjectName("Direction")
        self.source_safety_label = QLabel()
        self.source_safety_label.setObjectName("SourceSafety")
        self.target_effect_label = QLabel()
        self.target_effect_label.setObjectName("TargetEffect")
        safety_row = QHBoxLayout()
        safety_row.setSpacing(16)
        safety_row.addWidget(self.direction_label)
        for label in (self.source_safety_label, self.target_effect_label):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            safety_row.addWidget(label)
        safety_row.addStretch()
        paths_layout.addLayout(safety_row)
        self.paths_panel.setToolTip("先选方向，再分析差异；所有删除与覆盖只发生在本次接收更新的仓库。")
        layout.addWidget(paths)

        self.stats_panel = QFrame()
        self.stats_panel.setObjectName("Panel")
        stats = QHBoxLayout(self.stats_panel)
        stats.setContentsMargins(0, 0, 0, 0)
        stats.setSpacing(0)
        self.stat_values: dict[str, QLabel] = {}
        self.stat_details: dict[str, QLabel] = {}
        self.stat_titles: dict[str, QLabel] = {}
        for action, title, color in (
            ("add", "新增", "#27735B"),
            ("update", "更新", "#326B94"),
            ("delete", "删除", "#AD5748"),
            ("skip", "跳过", "#79848B"),
        ):
            tile = QFrame()
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(14, 5, 14, 5)
            tile_layout.setSpacing(0)
            top = QHBoxLayout()
            label = QLabel(title)
            label.setObjectName("StatLabel")
            self.stat_titles[action] = label
            top.addWidget(label)
            top.addStretch()
            value = QLabel("—")
            value.setObjectName("StatValue")
            value.setStyleSheet(f"color: {color};")
            top.addWidget(value)
            tile_layout.addLayout(top)
            detail = QLabel("等待分析")
            detail.setObjectName("Muted")
            tile_layout.addWidget(detail)
            self.stat_values[action] = value
            self.stat_details[action] = detail
            stats.addWidget(tile, 1)
            if action != "skip":
                divider = QFrame()
                divider.setFrameShape(QFrame.Shape.VLine)
                divider.setStyleSheet("color: #E1E7E9; background: #E1E7E9;")
                divider.setFixedWidth(1)
                stats.addWidget(divider)
        layout.addWidget(self.stats_panel)

        preview = QFrame()
        preview.setObjectName("Panel")
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(0, 0, 0, 8)
        preview_layout.setSpacing(0)
        preview_header = QHBoxLayout()
        preview_header.setContentsMargins(14, 8, 14, 0)
        self.preview_title = QLabel()
        self.preview_title.setObjectName("SectionTitle")
        preview_header.addWidget(self.preview_title)
        preview_header.addStretch()
        self.copy_summary = QLabel("待复制  —")
        self.copy_summary.setObjectName("Muted")
        preview_header.addWidget(self.copy_summary)
        preview_layout.addLayout(preview_header)
        tabs_row = QHBoxLayout()
        tabs_row.setContentsMargins(5, 0, 10, 0)
        self.filter_tabs = QTabBar()
        self.filter_tabs.setObjectName("filter_tabs")
        self.filter_tabs.setExpanding(False)
        self.filter_tabs.setDrawBase(False)
        for name, _ in FILTERS:
            self.filter_tabs.addTab(name)
        tabs_row.addWidget(self.filter_tabs)
        tabs_row.addStretch()
        preview_layout.addLayout(tabs_row)
        self.preview_stack = QStackedWidget()
        self.preview_stack.setMinimumHeight(145)
        self.preview_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        empty_page = QWidget()
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setContentsMargins(20, 18, 20, 18)
        empty_layout.addStretch()
        self.empty_title = QLabel("等待分析仓库差异")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title.setStyleSheet("color: #657984; font-size: 16px; font-weight: 500;")
        self.empty_detail = QLabel("点击同步会自动分析差异，并在写入前确认本轮方向与删除范围。")
        self.empty_detail.setObjectName("Muted")
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_detail.setWordWrap(True)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_detail)
        empty_layout.addStretch()
        self.preview_stack.addWidget(empty_page)
        self.table = ResponsivePlanTableView()
        self.table.setObjectName("preview_table")
        self.table_model = PlanTableModel(self)
        self.filter_model = PlanFilterModel(self)
        self.filter_model.setSourceModel(self.table_model)
        self.table.setModel(self.filter_model)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.table.fit_columns()
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._table_context_menu)
        self.vault_preview = VaultPreview(self.table, self.table_model.set_items)
        self.vault_preview.selection_changed.connect(self._mirror_selection_changed)
        self.preview_stack.addWidget(self.vault_preview)
        preview_layout.addWidget(self.preview_stack, 1)
        layout.addWidget(preview, 1)

        schedule_panel = QFrame()
        schedule_panel.setObjectName("Panel")
        schedule_layout = QHBoxLayout(schedule_panel)
        schedule_layout.setContentsMargins(14, 5, 14, 5)
        schedule_layout.setSpacing(10)
        self.schedule_toggle = QCheckBox("定时按此方向同步（含删除）")
        self.schedule_toggle.setObjectName("schedule_toggle")
        self.schedule_toggle.setChecked(self.settings.schedule_enabled)
        self.schedule_toggle.setToolTip("勾选即按上方方向自动更新目标，包括删除。切换方向或仓库会暂停定时，需重新勾选。")
        schedule_layout.addWidget(self.schedule_toggle)
        self.schedule_mode = DropDownCombo()
        self.schedule_mode.setObjectName("schedule_mode")
        self.schedule_mode.addItem("每隔", "interval")
        self.schedule_mode.addItem("每天", "daily")
        self.schedule_mode.setCurrentIndex(0 if self.settings.schedule_mode == "interval" else 1)
        self.schedule_mode.setFixedWidth(90)
        schedule_layout.addWidget(self.schedule_mode)
        self.interval_spin = QSpinBox()
        self.interval_spin.setObjectName("interval_spin")
        self.interval_spin.setRange(1, 10080)
        self.interval_spin.setValue(self.settings.interval_minutes)
        self.interval_spin.setSuffix(" 分钟")
        self.interval_spin.setFixedWidth(136)
        schedule_layout.addWidget(self.interval_spin)
        self.daily_time = QTimeEdit(QTime.fromString(self.settings.daily_time, "HH:mm"))
        self.daily_time.setObjectName("daily_time")
        self.daily_time.setDisplayFormat("HH:mm")
        self.daily_time.setFixedWidth(112)
        schedule_layout.addWidget(self.daily_time)
        schedule_layout.addStretch()
        self.next_run_label = QLabel()
        self.next_run_label.setObjectName("Muted")
        schedule_layout.addWidget(self.next_run_label)
        self.live_panels["mirror"] = RealtimePanel(self, "mirror")
        schedule_layout.addWidget(self.live_panels["mirror"])
        layout.addWidget(schedule_panel)

        progress_layout = QVBoxLayout()
        progress_layout.setSpacing(4)
        progress_row = QHBoxLayout()
        self.status_dot = QLabel("●")
        self.status_dot.setFixedWidth(12)
        self.status_dot.setStyleSheet("color: #87A38F; font-size: 9px;")
        progress_row.addWidget(self.status_dot)
        self.status_label = QLabel("就绪。首次分析会校验已有副本的内容，以后会更快。")
        self.status_label.setObjectName("status_label")
        self.status_label.setWordWrap(True)
        progress_row.addWidget(self.status_label, 1)
        self.speed_label = QLabel("")
        self.speed_label.setObjectName("Muted")
        progress_row.addWidget(self.speed_label)
        progress_layout.addLayout(progress_row)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("progress_bar")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        progress_layout.addWidget(self.progress_bar)
        self.current_file = QLabel("")
        self.current_file.setObjectName("Muted")
        self.current_file.setMinimumWidth(0)
        self.current_file.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        progress_layout.addWidget(self.current_file)

        footer = QWidget()
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(20, 6, 20, 10)
        footer_layout.setSpacing(6)
        footer_layout.addLayout(progress_layout)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.daily_sync = daily_sync_option(self.settings.reuse_attachments)
        actions.addWidget(self.daily_sync)
        actions.addStretch()
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("Cancel")
        self.cancel_button.setVisible(False)
        actions.addWidget(self.cancel_button)
        self.deep_button = QPushButton("完整内容校验")
        self.deep_button.setObjectName("deep_button")
        self.deep_button.setToolTip("只读。重新读取两端每个受管文件并计算 SHA-256。点击同步才会修改目标。")
        actions.addWidget(self.deep_button)
        self.analyze_button = QPushButton("预览变更")
        self.analyze_button.setObjectName("analyze_button")
        actions.addWidget(self.analyze_button)
        self.sync_button = QPushButton("开始同步")
        self.sync_button.setObjectName("Primary")
        actions.addWidget(self.sync_button)
        footer_layout.addLayout(actions)
        outer.addWidget(footer)

        distribution_pages = {
            "comsync": ComSyncPage,
        }
        for feature in FEATURES[1:]:
            if feature.key == "incremental":
                page = IncrementalPage(
                    self.state_dir,
                    self.settings_document.features.get(feature.key, {}),
                    self.settings.local_path,
                    self.settings.portable_path,
                )
            elif feature.key == "vault_backup":
                page = VaultBackupPage(
                    self.state_dir,
                    self.settings_document.features.get(feature.key, {}),
                    str(Path.home() / "Desktop" / "ObsidianTest"),
                    self.settings.portable_path,
                )
            elif feature.key == "archive":
                page = ArchivePage(self.state_dir,
                    self.settings_document.features.get(feature.key, {}), self.settings.local_path)
            elif feature.key == "statistics":
                page = StatisticsPage(
                    self.settings_document.features.get(feature.key, {}),
                    self.settings.local_path,
                )
            elif feature.key in distribution_pages:
                page = distribution_pages[feature.key](
                    self.state_dir,
                    self.settings_document.features.get(feature.key, {}),
                    self.settings.local_path,
                )
            elif feature.key == "create_vault":
                page = CreateVaultPage(self.state_dir, self.settings_document.feature(feature.key), self.pages["comsync"])
                page.edit_preset_requested.connect(lambda: self._show_page("comsync"))
            elif feature.key == "transactions":
                page = TransactionsPage(
                    self.state_dir, self.pages["comsync"], self.pages["trash_cleanup"],
                    self.settings_document.features.get(feature.key, {}),
                )
                page.backup_retention_requested.connect(self._apply_backup_retention)
            elif feature.key == "trash_cleanup":
                page = TrashCleanupPage(
                    self.state_dir,
                    self.settings_document.features.get(feature.key, {}),
                    self.settings.local_path,
                )
            else:
                raise RuntimeError(f"未注册功能页面：{feature.key}")
            page.task_requested.connect(
                lambda operation, current=page: self._route_feature_task(current, operation)
            )
            page.cancel_requested.connect(self.cancel_operation)
            page.settings_changed.connect(self._queue_settings_save)
            page.message_logged.connect(lambda message, key=feature.key: self._log(message, feature=key))
            for picker in page.findChildren(PathPicker):
                selection = picker.selection
                selection.cache = self._catalog_display
                selection.cancel_requested.connect(self.cancel_operation)
                selection.task_requested.connect(
                    lambda operation, current=selection: self._start_feature_task(current, operation))
                selection.status_changed.connect(page.set_status)
            self.pages[feature.key] = page
            if feature.key == "vault_backup":
                live = RealtimePanel(self, feature.key)
                self.live_panels[feature.key] = live
                page.body.addWidget(live)
                page.settings_changed.connect(live.inputs_changed)
            page_scroll = QScrollArea()
            page_scroll.setObjectName(f"{feature.key}_scroll")
            page_scroll.setWidgetResizable(True)
            page_scroll.setFrameShape(QFrame.Shape.NoFrame)
            page_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            page_scroll.setWidget(page)
            self.page_containers[feature.key] = page_scroll
            self.page_stack.addWidget(page_scroll)

        self.pages["transactions"].refresh_button.clicked.connect(self._refresh_actions)
        self.pages["transactions"].records_changed.connect(self._catalog_display.invalidate)
        selected = self.settings_document.selected_page
        self._show_page(selected if selected in self.pages else "mirror", persist=False)

    def _route_feature_task(self, page, operation):
        transactions = self.pages.get("transactions")
        if transactions is not None and page in transactions.owners and page._task_kind in {
                "inspect_recovery", "resolve", "rollback", "finalize", "restore"}:
            transactions.adopt_task(page)
            page = transactions
        self._start_feature_task(page, operation)
        if page is transactions and self._feature_page is not transactions and transactions._delegate is not None:
            owner = transactions._delegate
            owner._task_active = False
            owner.set_status(transactions.status_label.text(), transactions._status_kind)
            transactions._delegate = None
            owner.refresh_actions()

    def _show_page(self, key: str, *, persist: bool = True) -> None:
        page = self.pages.get(key)
        if page is None:
            return
        current = self.pages.get(self._current_page_key)
        if (key != self._current_page_key and isinstance(self._feature_page, RealtimePanel)
                and self._feature_worker.confirmation_exchange is not None):
            self._feature_worker.request_cancel()
            self._dismiss_worker_confirmation()
        if current is self.mirror_page and page is not current:
            if self._reviewed_plan is not None or self._preview_request is not None:
                self._invalidate_plan()
                self._set_status("可重新预览，或直接同步并确认本轮差异。")
            if getattr(self._worker, "confirmation_exchange", None) is not None:
                self._cancel_event.set()
                self._dismiss_worker_confirmation()
            self.local_selection.dismiss()
            self.portable_selection.dismiss()
        elif isinstance(current, FeaturePage) and page is not current:
            if self._feature_page is current and self._feature_worker.confirmation_exchange is not None:
                self._feature_worker.request_cancel()
                self._dismiss_worker_confirmation()
            current.invalidate_confirmation()
            for selection in current.findChildren(VaultSelection):
                selection.dismiss()
        self.page_stack.setCurrentWidget(self.page_containers[key])
        self._current_page_key = key
        self.navigation_buttons[key].setChecked(True)
        if isinstance(page, CreateVaultPage):
            page.name_edit.setFocus()
        self.settings_document.selected_page = key
        feature = next(item for item in FEATURES if item.key == key)
        self.setWindowTitle(f"ObManage · {feature.title}")
        if persist:
            self._queue_settings_save()

    def _queue_settings_save(self) -> None:
        if hasattr(self, "_save_timer"):
            self._save_timer.start()

    @Slot(int)
    def _apply_backup_retention(self, days: int) -> None:
        if self.busy or self._exit_requested:
            return
        page = self.pages["transactions"]
        previous = page.backup_retention_days
        page.backup_retention_days = days or None
        if not self._persist():
            page.backup_retention_days = previous
            self.settings_document.features[page.page_key] = page.settings_payload()
            page.set_status("自动清理设置保存失败，仍使用上次设置。", "error")
        else:
            message = f"已启用部署备份自动清理，保留 {days} 天。" if days else "已关闭部署备份自动清理。"
            page.set_status(message, "success")
            self._log(message, feature=page.page_key, event="备份设置", task="")
            self._next_backup_maintenance = time.monotonic()
        page.refresh_actions()

    def _configured_repository_paths(self) -> tuple[str, ...]:
        roots = [*self._paths()]
        for page in self.pages.values():
            if isinstance(page, FeaturePage):
                roots.extend(page.repository_paths())
        return tuple(path for path in roots if path and path.strip())

    def _state_location_error(self) -> str:
        try:
            validate_state_separation(
                self.state_dir, self._configured_repository_paths()
            )
        except (OSError, ValueError, SyncError) as exc:
            return str(exc)
        return ""

    def _reject_unsafe_state_location(self, page: FeaturePage | None = None) -> bool:
        error = self._state_location_error()
        if not error:
            return False
        message = f"程序数据目录与当前仓库路径冲突，已阻止操作：{error}"
        if page is not None:
            page.set_status(message, "error")
            page._task_active = False
            page.refresh_actions()
        else:
            self._set_status(message, "error")
        return True

    def _vault_selection_buttons(self, layout, accept, browse, roots):
        selection = VaultSelection(self, accept, browse, roots)
        selection.cache = self._catalog_display
        selection.cancel_requested.connect(self.cancel_operation)
        selection.preview_stale.connect(self._invalidate_plan)
        browse_button = layout.itemAt(layout.count() - 1).widget()
        selection.buttons = []
        for text, icon, running in (("仓库列表", "search", False),
                                    ("当前运行", "refresh", True)):
            button = QPushButton(text)
            button.setProperty("pathAction", True)
            button.setIcon(action_icon(icon))
            button.setToolTip("识别当前正在 Obsidian 中运行的仓库" if running else "从仓库列表中选择")
            button.clicked.connect(lambda checked=False, mode=running: selection.start(mode))
            layout.insertWidget(layout.count() - 1, button)
            selection.buttons.append(button)
        browse_button.setProperty("pathAction", True)
        selection.task_requested.connect(lambda operation: self._start_feature_task(selection, operation))
        selection.status_changed.connect(self._set_status)
        return selection

    def _start_feature_task(self, page: FeaturePage | VaultSelection, operation: Any) -> None:
        if self._reject_unsafe_state_location(page):
            self._refresh_actions()
            return
        if self.busy or self._exit_requested:
            page._task_active = False
            page.set_status("已有任务正在运行，请等待完成或先取消。", "warning")
            page.refresh_actions()
            return
        if not isinstance(page, VaultSelection) and page._task_kind in {
                "execute", "sync", "archive", "clear", "clear_all", "finalize", "resolve", "restore", "rollback",
                "实时同步", "开启实时同步", "新建仓库"}:
            # A failed or cancelled writer can still have changed the filesystem.
            self._catalog_display.invalidate()
        worker = FeatureWorker(operation, cancellable=page.task_cancellable())
        worker.setParent(self)
        worker.confirmation_requested.connect(self._show_worker_confirmation)
        worker.progress.connect(page.task_progress)
        worker.progress.connect(self._on_feature_stage_changed)
        worker.completed.connect(self._on_feature_completed)
        worker.finished.connect(self._feature_thread_finished)
        worker.finished.connect(worker.deleteLater)
        self._feature_worker = worker
        self._feature_page = page
        self._feature_outcome = None
        feature = (page.page_key if isinstance(page, RealtimePanel) else
                   next((key for key, value in self.pages.items() if value is page), self._current_page_key))
        kind = "选择仓库" if isinstance(page, VaultSelection) else page._task_kind
        self._begin_log_task(feature, kind)
        self._refresh_actions()
        worker.start()

    @Slot(object)
    def _on_feature_stage_changed(self, event) -> None:
        if event.phase in {"recovering-deployment", "restoring-sessions"}:
            self._refresh_actions()

    @Slot(object)
    def _show_worker_confirmation(self, pending) -> None:
        worker = self.sender()
        if (self._exit_requested or worker is None or
                (not self.isVisible() and any(p.enabled for p in self.live_panels.values()))):
            pending.resolve(False)
            return
        try:
            if worker is self._feature_worker:
                owner = (self.pages.get(self._feature_page.page_key) if isinstance(self._feature_page, RealtimePanel)
                         else self._feature_page)
                valid = (
                    self.pages.get(self._current_page_key) is owner
                    and not worker.cancel_event.is_set()
                    and self._feature_page.task_confirmation(pending.prompt)
                )
            elif worker is self._worker:
                valid = (
                    self._current_page_key == "mirror"
                    and not self._cancel_event.is_set()
                    and self._show_mirror_confirmation(pending.prompt.payload)
                )
            else:
                valid = False
            if not valid:
                pending.resolve(False)
                return
            dialog = ConfirmationDialog(pending.prompt, self)
            self._add_confirmation_preview(dialog, pending.prompt, worker)
        except Exception as exc:
            pending.resolve(False)
            self._log(f"无法显示最终确认，已撤销本轮写入授权：{exc}", level="error")
            return
        self._worker_confirmation_dialog = dialog

        def finish(result: int) -> None:
            if self._worker_confirmation_dialog is dialog:
                self._worker_confirmation_dialog = None
            decision = dialog.decision() if result == ConfirmationDialog.DialogCode.Accepted and dialog.approve.isEnabled() else False
            if isinstance(decision, frozenset) and not isinstance(self._feature_page, RealtimePanel):
                browser = self.vault_preview if worker is self._worker else self._feature_page.vault_preview
                browser.set_selection(decision)
            pending.resolve(decision)
            dialog.deleteLater()

        dialog.finished.connect(finish)
        dialog.show()

    def _add_confirmation_preview(self, dialog, prompt, worker):
        plan = prompt.payload
        if isinstance(plan, SyncPlan):
            live = isinstance(self._feature_page, RealtimePanel)
            if live:
                request = SyncRequest(plan.source, plan.target, "本机", "移动硬盘", plan.mode, SyncIntent.MANUAL)
            else:
                request = worker.request if worker is self._worker else self._feature_page._sync_request
            model = BackupPlanTableModel(dialog)
            model.set_context(plan.source, plan.target, request.source_name, request.target_name)
            table = BackupPlanTableView()
            groups = sync_groups(plan)
        elif isinstance(plan, SyncApproval):
            model = DeploymentPreviewTableModel(dialog)
            table = QTableView()
            groups = deployment_groups(plan.plan, plan.request.collection.path)
        else:
            return
        table.setModel(model)
        table.verticalHeader().hide()
        table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        if isinstance(plan, SyncApproval):
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        browser = VaultPreview(table, model.set_rows)
        browser.set_groups(groups, initial=prompt.initial_selection)

        def update():
            keys = browser.selection
            if isinstance(plan, SyncPlan):
                counts, _ = browser.totals(plan.vaults)
                partial = keys if keys != groups.keys() else None
                title, summary, _, approve = confirmation_text(request, plan, counts=counts, selected=partial)
                if live:
                    summary += "\n开启后持续同步本次勾选的范围。"
                    approve = ("开启并" + approve if would_empty_target(plan, counts=counts, selected=partial)
                               else "开启实时同步")
                else:
                    dialog.setWindowTitle(title)
                dialog.approve.setText(approve)
                enabled = bool(keys) and not counts["error"] and (live or any(counts[a] for a in WRITE_ACTIONS))
            else:
                counts, _ = browser.totals()
                dialog.details.setPlainText(approval_details(plan, keys))
                summary = (f"本轮写入 {len(keys)} 个仓库。新增 {counts['add']} 项，"
                           f"更新 {counts['update']} 项，删除 {counts['delete']} 项。")
                enabled = bool(keys)
            dialog.summary.setText(summary)
            dialog.approve.setEnabled(enabled)
        dialog.add_review(browser, update)

    def _dismiss_worker_confirmation(self) -> None:
        dialog = getattr(self, "_worker_confirmation_dialog", None)
        if dialog is not None:
            dialog.reject()

    def _recovery_page_keys(self) -> tuple[str, ...]:
        return tuple(
            key for key, page in self.pages.items()
            if key != "mirror" and isinstance(page, FeaturePage)
            and page.has_pending_recovery()
        )

    @Slot(object)
    def _on_feature_completed(self, outcome: tuple[str, Any]) -> None:
        self._feature_outcome = outcome

    @Slot()
    def _feature_thread_finished(self) -> None:
        self._dismiss_worker_confirmation()
        worker = self._feature_worker
        page = self._feature_page
        outcome = self._feature_outcome or ("error", "后台任务结束，但未返回结果。")
        log_context = self._log_context
        kind = getattr(page, "_task_kind", "")
        previous_issues = dict(page.issues) if isinstance(page, RealtimePanel) else {}
        transactions = self.pages["transactions"]
        self._feature_worker = None
        self._feature_page = None
        self._feature_outcome = None
        if page is not None:
            if isinstance(page, VaultSelection):
                transactions.refresh_records()
                if self._exit_requested:
                    page.dismiss()
                if worker is not None and worker.cancel_event.is_set():
                    outcome = ("cancelled", None)
            status, payload = outcome
            page.task_finished(status, payload)
            if status == "error":
                self._log(str(payload), level="error")
            elif status == "cancelled":
                self._log("管理任务已取消。", level="cancelled")
        self._end_log_task(log_context, outcome)
        if not isinstance(page, (VaultSelection, RealtimePanel)) and page is not transactions:
            transactions.refresh_records()
        if page is self.pages.get("vault_backup") and kind == "sync":
            self.live_panels["vault_backup"].check_now()
        if ((page is self.pages["comsync"] and kind in {"execute", "sync"})
                or (page is transactions and kind == "rollback")):
            self._next_backup_maintenance = time.monotonic()
        self._refresh_actions()
        if self._exit_requested:
            self._finish_exit()
        elif isinstance(page, RealtimePanel):
            self._refresh_live_preview(page, kind, outcome, previous_issues)

    def _refresh_live_preview(self, panel, kind, outcome, previous_issues):
        mirror = panel.page_key == "mirror"
        owner = self if mirror else self.pages[panel.page_key]
        if owner.plan is None:
            return
        status, payload = outcome
        first = kind == "开启实时同步"
        if status == "ok" and not first and not payload.changed and panel.issues == previous_issues:
            return
        selection = frozenset(owner.vault_preview.selection)
        reviewed = owner._reviewed_plan is not None
        owner._reviewed_plan = None
        view = payload[1] if status == "ok" and first else None
        label = "实时同步后剩余差异" if mirror else "实时同步后剩余非视频差异"
        same_target = (panel.connected and panel.matches() and panel.active_target is not None
                       and os.path.normcase(panel.active_target) == os.path.normcase(panel.config["target"]))
        if view is not None and same_target and owner._display_plan(view, initial=selection):
            owner.preview_title.setText(label)
            if mirror:
                self._set_status("实时同步已完成，已更新本轮差异。", "success")
            else:
                owner.set_status("实时同步已完成，已更新本轮非视频差异。", "success")
            self._refresh_actions()
            return
        # Refresh a visible user-reviewed table once. Background saves only own
        # their notified paths and must not trigger another whole-drive read on every edit.
        if (status == "ok" and reviewed and same_target and self.isVisible()
                and self._current_page_key == panel.page_key):
            start = self._start_mirror if mirror else owner._start_backup
            start(SyncIntent.PREVIEW, display_selection=selection)
            return
        hint = "本轮实时任务结束，可重新预览整个仓库的剩余差异。"
        if mirror:
            self._invalidate_plan()
            self._set_status(hint)
        else:
            owner._invalidate_plan(hint)
        owner.preview_title.setText(label + "尚未核实")
        owner.empty_title.setText("需要重新预览变更")
        owner.empty_detail.setText(hint)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip("ObManage · Obsidian 仓库管理")
        menu = QMenu(self)
        self.tray_open_action = QAction("打开 ObManage", self)
        self.tray_open_action.triggered.connect(self._show_window)
        menu.addAction(self.tray_open_action)
        self.tray_sync_action = QAction("分析镜像差异…", self)
        self.tray_sync_action.triggered.connect(self._tray_sync)
        menu.addAction(self.tray_sync_action)
        self.tray_pause_action = QAction("暂停定时", self)
        self.tray_pause_action.triggered.connect(self.pause_schedule)
        menu.addAction(self.tray_pause_action)
        menu.addSeparator()
        self.tray_exit_action = QAction("退出", self)
        self.tray_exit_action.triggered.connect(self.request_exit)
        menu.addAction(self.tray_exit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.messageClicked.connect(self._show_window)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _connect_signals(self) -> None:
        self.direction_to_local_button.clicked.connect(lambda: self.set_direction("to_local"))
        self.direction_to_portable_button.clicked.connect(lambda: self.set_direction("to_portable"))
        self.source_browse.clicked.connect(lambda: self._browse(True))
        self.target_browse.clicked.connect(lambda: self._browse(False))
        self.source_edit.textChanged.connect(self._paths_changed)
        self.target_combo.currentTextChanged.connect(self._paths_changed)
        self.analyze_button.clicked.connect(lambda: self.analyze())
        self.daily_sync.toggled.connect(self._daily_sync_changed)
        self.deep_button.clicked.connect(lambda: self.analyze(deep=True))
        self.sync_button.clicked.connect(self.start_sync)
        self.cancel_button.clicked.connect(self.cancel_operation)
        self.nav_cancel_button.clicked.connect(self.cancel_operation)
        self.logs_button.clicked.connect(self.show_logs)
        self.filter_tabs.currentChanged.connect(self._change_filter)
        self.schedule_toggle.toggled.connect(self._schedule_changed)
        self.schedule_mode.currentIndexChanged.connect(self._schedule_changed)
        self.interval_spin.valueChanged.connect(self._schedule_changed)
        self.daily_time.timeChanged.connect(self._schedule_changed)

    def _paths(self) -> tuple[str, str]:
        local, portable = self.local_edit.text().strip(), self.portable_combo.currentText().strip()
        return (portable, local) if self.settings.direction == "to_local" else (local, portable)

    def _endpoint_names(self) -> tuple[str, str]:
        local = endpoint_label("本机", self.local_edit.text().strip())
        portable = endpoint_label("移动硬盘", self.portable_combo.currentText().strip())
        return (portable, local) if self.settings.direction == "to_local" else (local, portable)

    def _refresh_direction_text(self) -> None:
        source, target = self._paths()
        source_name, target_name = self._endpoint_names()
        to_local = self.settings.direction == "to_local"
        self.direction_to_local_button.setChecked(to_local)
        self.direction_to_portable_button.setChecked(not to_local)
        self.direction_label.setText(f"{source_name}  →  {target_name}")
        self.direction_label.setToolTip(f"本次以来源为准：{source}\n仅修改目标：{target}")
        self.source_safety_label.setText("来源只读取")
        self.source_safety_label.setToolTip(f"{source_name}只读取，不覆盖或删除。\n{source}")
        self.target_effect_label.setText("仅目标新增、覆盖与删除")
        self.target_effect_label.setToolTip(f"新增、覆盖与删除仅发生在{target_name}。\n{target}")
        self.preview_title.setText(f"差异预览 · 仅修改{target_name}")
        self.preview_title.setToolTip(f"本次所有操作的目标根目录：{target}\n来源只读取：{source}")
        for action, verb in (("add", "新增"), ("update", "更新"), ("delete", "删除"), ("skip", "跳过")):
            self.stat_titles[action].setText(verb)
            self.stat_titles[action].setToolTip(f"本次目标：{target_name}\n{target}")
        self.sync_button.setText(f"同步到{target_name}")
        self.sync_button.setToolTip(f"仅修改 {target}；{source} 只读取，不覆盖或删除。")
        self.table_model.set_context(source, target, source_name, target_name)
        if hasattr(self, "tray_sync_action"):
            self.tray_sync_action.setText(f"分析{source_name} → {target_name}…")

    def set_direction(self, direction: str) -> None:
        if direction not in ("to_local", "to_portable"):
            raise ValueError("同步方向无效")
        if self.busy or self._exit_requested:
            self._refresh_direction_text()
            return
        if direction == self.settings.direction:
            self._refresh_direction_text()
            return
        self.settings.set_endpoints(self.local_edit.text().strip(), self.portable_combo.currentText().strip())
        self.settings.set_direction(direction)
        self.live_panels["mirror"].inputs_changed()
        self.local_selection.dismiss()
        self.portable_selection.dismiss()
        self._invalidate_plan()
        self.pause_schedule()
        self._refresh_direction_text()
        source_name, target_name = self._endpoint_names()
        self.paths_panel.setToolTip("方向已切换，旧预览已清除，定时已暂停。")
        self.current_file.setText(f"{source_name}只读取；新增、更新与删除仅发生在{target_name}。")
        self._set_status(f"已切换为 {source_name} → {target_name}。")
        self._log(f"已切换方向：{source_name} {self._paths()[0]} → {target_name} {self._paths()[1]}；定时已暂停。", feature="mirror", event="切换方向", task="")
        self._refresh_actions()
        self._persist()

    @staticmethod
    def _normalized_path(path: str) -> str:
        if path.startswith("\\\\?\\UNC\\"):
            path = "\\\\" + path[8:]
        elif path.startswith("\\\\?\\"):
            path = path[4:]
        return os.path.normcase(os.path.realpath(os.path.expanduser(path)))

    def _plan_matches_paths(self) -> bool:
        if self.plan is None:
            return False
        source, target = self._paths()
        return (
            self._normalized_path(source) == self._normalized_path(self.plan.source)
            and self._normalized_path(target) == self._normalized_path(self.plan.target)
        )

    def _browse(self, source: bool) -> None:
        if self.busy or self._exit_requested:
            return
        current = self.source_edit.text() if source else self.target_combo.currentText()
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择本机仓库（主机或笔记本）" if source else "选择移动硬盘上的仓库根目录",
            current,
        )
        if chosen:
            if source:
                self.source_edit.setText(os.path.normpath(chosen))
            else:
                self.target_combo.setCurrentText(os.path.normpath(chosen))

    @Slot()
    def _paths_changed(self, *_: Any) -> None:
        # Programmatic path changes are subject to the same invalidation as typing.
        if not self.busy:
            self._mirror_engine.content_cache.close()
        if self._worker is not None and self._worker.request.intent is not SyncIntent.PREVIEW:
            self._cancel_event.set()
            self._dismiss_worker_confirmation()
        self._invalidate_plan()
        was_enabled = self.schedule_toggle.isChecked()
        self.settings.set_endpoints(self.local_edit.text().strip(), self.portable_combo.currentText().strip())
        self.live_panels["mirror"].inputs_changed()
        self.pause_schedule()
        self._refresh_direction_text()
        self.paths_panel.setToolTip(
            "同步位置已变更，定时已暂停。重新开启定时后绑定当前位置。"
            if was_enabled
            else "上方方向决定本次以哪一端为准。"
        )
        if not self.busy:
            self._set_status("路径已变更，旧预览已清除。")
        self._refresh_actions()
        self._save_timer.start()

    @Slot()
    def _daily_sync_changed(self) -> None:
        self._invalidate_plan()
        self._set_status("手动同步方式已更改，下次按当前选择分析。")
        self._refresh_actions()
        self._save_timer.start()

    def _invalidate_plan(self) -> None:
        self.plan = None
        self._preview_request = None
        self._reviewed_plan = None
        self.vault_preview.set_groups({})
        self.preview_stack.setCurrentIndex(0)
        self.empty_title.setText("等待分析仓库差异")
        self.empty_detail.setText("可先预览变更，再点击同步执行。直接同步会先显示本轮差异。")
        self.copy_summary.setText("待复制  —")
        for action in self.stat_values:
            self.stat_values[action].setText("—")
            self.stat_details[action].setText("等待分析")
        for index, (name, _) in enumerate(FILTERS):
            self.filter_tabs.setTabText(index, name)
        self.filter_tabs.setCurrentIndex(0)
        self._change_filter(0)

        self._refresh_direction_text()

    def _persist(self, remember_target: bool = False) -> bool:
        source, target = self._paths()
        if self._reject_unsafe_state_location():
            return False
        self.settings.set_endpoints(self.local_edit.text().strip(), self.portable_combo.currentText().strip())
        self.settings.reuse_attachments = self.daily_sync.isChecked()
        self.settings.schedule_enabled = self.schedule_toggle.isChecked()
        self.settings.schedule_mode = self.schedule_mode.currentData()
        self.settings.interval_minutes = self.interval_spin.value()
        self.settings.daily_time = self.daily_time.time().toString("HH:mm")
        if remember_target and target:
            portable = self.portable_combo.currentText().strip()
            self.settings.recent_targets = list(dict.fromkeys([portable, *self.settings.recent_targets]))[:10]
            blocker = QSignalBlocker(self.target_combo)
            self.target_combo.clear()
            self.target_combo.addItems(self.settings.recent_targets)
            self.target_combo.setCurrentText(portable)
            del blocker
        self.settings_document.mirror = self.settings
        for key, page in self.pages.items():
            if key != "mirror" and isinstance(page, FeaturePage):
                self.settings_document.features[key] = page.settings_payload()
        try:
            self.store.save_document(self.settings_document)
        except (OSError, ValueError) as exc:
            self._log(f"无法保存设置：{exc}", feature="system", event="设置", level="error", task="")
            self._set_status("无法保存设置，详情见日志。", "warning")
            return False
        return True

    @Slot()
    def _schedule_changed(self, *_: Any) -> None:
        self.settings.set_endpoints(self.local_edit.text().strip(), self.portable_combo.currentText().strip())
        if self._state_location_error():
            blocker = QSignalBlocker(self.schedule_toggle)
            self.schedule_toggle.setChecked(False)
            del blocker
            self.settings.schedule_enabled = False
            self.settings.bound_source = ""
            self.settings.bound_target = ""
            self.scheduler.pause()
            self._reject_unsafe_state_location()
            self._refresh_schedule_controls()
            self._refresh_actions()
            return
        if self.schedule_toggle.isChecked():
            source, target = self._paths()
            turning_on = not self.settings.schedule_enabled
            selection = self.vault_preview.selection
            partial = (self._reviewed_plan is not None and selection != self.vault_preview.model.groups.keys())
            conflict = source and target and any(p.enabled and automatic_overlap(
                source, target, p.config["source"], p.active_target or p.config["target"])
                for p in self.live_panels.values())
            if conflict or not source or not target or turning_on and partial and not selection:
                blocker = QSignalBlocker(self.schedule_toggle)
                self.schedule_toggle.setChecked(False)
                del blocker
                self._set_status("此范围正在实时同步，请先暂停实时同步。" if conflict else
                                 "请先填写本机仓库和移动硬盘仓库的位置。" if not source or not target else
                                 "请先勾选要定时同步的仓库。", "warning")
            else:
                self.settings.bound_source = source
                self.settings.bound_target = target
                if turning_on:
                    self.settings.bound_vault_scope = (
                        VaultScope(self._reviewed_plan.vaults, selection).record() if partial else None)
        if not self.schedule_toggle.isChecked():
            self.settings.bound_vault_scope = None
        self._persist()
        self.scheduler.configure(self.settings)
        self._refresh_schedule_controls()
        self._refresh_actions()
        if self.settings.schedule_enabled:
            source_name, target_name = self._endpoint_names()
            self.paths_panel.setToolTip(f"定时已绑定 {source_name} → {target_name}，仅自动更新{target_name}（含删除）；切换方向后自动暂停。")
            self._log(f"已启用定时同步：只读取 {source_name} {self.settings.source} → 仅更新 {target_name} {self.settings.target}（含删除）", feature="mirror", event="定时设置", task="")

    @Slot()
    def pause_schedule(self) -> None:
        was_enabled = self.schedule_toggle.isChecked()
        blocker = QSignalBlocker(self.schedule_toggle)
        self.schedule_toggle.setChecked(False)
        del blocker
        self.settings.schedule_enabled = False
        self.settings.bound_source = ""
        self.settings.bound_target = ""
        self.settings.bound_vault_scope = None
        self.scheduler.pause()
        self._persist()
        self._refresh_schedule_controls()
        self._refresh_actions()
        if was_enabled:
            self._log("定时同步已暂停。", feature="mirror", event="定时设置", task="")
            self.paths_panel.setToolTip("定时已暂停。手动同步会按上方方向更新接收端。")

    def _refresh_schedule_controls(self) -> None:
        live = self.live_panels["mirror"].enabled
        interval = self.schedule_mode.currentData() == "interval"
        self.schedule_mode.setVisible(not live)
        self.interval_spin.setVisible(interval and not live)
        self.daily_time.setVisible(not interval and not live)
        self.next_run_label.setVisible(not live)
        enabled = self.schedule_toggle.isChecked()
        next_run = self.scheduler.next_run
        if enabled and next_run:
            binding = self.settings.bound_vault_scope
            scope = f"所选 {len(binding['selected'])} 组" if binding else "全部仓库"
            self.next_run_label.setText(f"{scope} · 下次同步  {next_run:%m-%d %H:%M}")
        else:
            self.next_run_label.setText("已关闭 · 手动同步")
        self.tray_pause_action.setEnabled(enabled and not self._exit_requested)
        tips = [f"{'镜像' if key == 'mirror' else '备份'}实时 · {p.summary}"
                for key, p in self.live_panels.items() if p.enabled]
        if enabled and next_run:
            tips.append(f"下次定时同步 {next_run:%H:%M}")
        self.tray.setToolTip("ObManage · " + ("\n".join(tips) or "手动同步"))

    @Slot()
    def _timer_tick(self) -> None:
        if self._exit_requested:
            return
        now = time.monotonic()
        for panel in self.live_panels.values():
            panel.observe(now)
        was_due = self.scheduler.next_run is not None and datetime.now() >= self.scheduler.next_run
        recovery_pending = bool(self._recovery_page_keys())
        occupied = self.busy or recovery_pending
        due = self.scheduler.tick(occupied)
        if was_due and recovery_pending:
            self._log("到达定时时间，但存在待恢复事务；本轮镜像已跳过，不累计任务。", feature="mirror", event="定时跳过", task="", level="warning")
        elif was_due and occupied:
            self._log("到达定时时间，本轮已有任务运行；已跳过，不累计任务。", feature="mirror", event="定时跳过", task="", level="warning")
        if due:
            if self._paths() != (self.settings.bound_source, self.settings.bound_target):
                self.pause_schedule()
                self._set_status("同步位置已变更，定时已暂停。", "warning")
            else:
                self.analyze(scheduled=True)
        if (not self.busy and not recovery_pending and QApplication.activeModalWidget() is None
                and any(p.enabled and p.connected and p.pending for p in self.live_panels.values())
                and not self._state_location_error()):
            for key in sorted(self.live_panels, key=lambda k: k == self._last_live_page):
                if self.live_panels[key].dispatch(now):
                    self._last_live_page = key
                    break
        self._refresh_schedule_controls()
        self._maybe_maintain_backups()

    def _maybe_maintain_backups(self) -> None:
        now = time.monotonic()
        if (now < self._next_backup_maintenance or self.busy or self._exit_requested
                or QApplication.activeModalWidget() is not None):
            return
        page = self.pages["transactions"]
        if page._clear_preview is not None:
            return
        self._next_backup_maintenance = now + BACKUP_MAINTENANCE_INTERVAL_SECONDS
        if page.has_deployment_records() and not self._state_location_error():
            page.start_backup_maintenance()

    def _refresh_actions(self) -> None:
        available = not self.busy and not self._exit_requested
        state_location_safe = not self._state_location_error()
        recovery_keys = self._recovery_page_keys()
        recovery_pending = bool(recovery_keys)
        for control in (
            self.direction_to_local_button,
            self.direction_to_portable_button,
            self.source_edit,
            self.source_browse,
            self.target_combo,
            self.target_browse,
            *self.local_selection.buttons,
            *self.portable_selection.buttons,
            self.schedule_toggle,
            self.schedule_mode,
            self.interval_spin,
            self.daily_time,
        ):
            control.setEnabled(available)
        source, target = self._paths()
        self.analyze_button.setEnabled(available and state_location_safe and bool(source and target))
        self.deep_button.setEnabled(available and state_location_safe and bool(source and target))
        self.daily_sync.setEnabled(available)
        input_error = sync_input_error(source, target)
        self.sync_button.setEnabled(
            available
            and state_location_safe
            and not recovery_pending
            and not input_error
            and self._mirror_selection_ready()
        )
        self.vault_preview.model.editable = available and self._reviewed_plan is not None
        if recovery_pending:
            self.sync_button.setToolTip("请在事务处理页处理待确认或待恢复的事务后再同步。")
        else:
            self.sync_button.setToolTip(input_error or f"仅修改 {target}；{source} 只读取。")
        cancel_sent = (
            self._feature_worker.cancel_event.is_set()
            if self._feature_worker is not None else self._cancel_event.is_set()
        )
        feature_cancellable = (
            self._feature_page.task_cancellable()
            if self._feature_page is not None else False
        )
        cancellable = self._thread is not None or feature_cancellable
        self.cancel_button.setVisible(self._thread is not None)
        self.cancel_button.setEnabled(
            self._thread is not None and not cancel_sent and not self._exit_requested
        )
        self.nav_cancel_button.setVisible(cancellable)
        self.nav_cancel_button.setEnabled(cancellable and not cancel_sent and not self._exit_requested)
        self.tray_sync_action.setEnabled(available and state_location_safe)
        for panel in self.live_panels.values():
            panel.refresh_actions()
        if hasattr(self, "_timer"):
            interval = 500 if any(p.enabled for p in self.live_panels.values()) else 1000
            if self._timer.interval() != interval:
                self._timer.setInterval(interval)
        for key, page in self.pages.items():
            if key != "mirror" and isinstance(page, FeaturePage):
                page.set_global_busy(self.busy or self._exit_requested)
                page.set_external_recovery_pending(any(
                    recovery_key != key for recovery_key in recovery_keys
                ))

    def analyze(self, deep: bool = False, scheduled: bool = False) -> None:
        self._start_mirror(SyncIntent.SCHEDULED if scheduled else SyncIntent.PREVIEW, deep)

    @Slot()
    def start_sync(self) -> None:
        self._start_mirror(SyncIntent.MANUAL)

    def _mirror_selection_ready(self):
        return (self._reviewed_plan is None or bool(self.vault_preview.selection)
                and (not self._reviewed_plan.has_changes and self._reviewed_plan.can_execute
                     or self.vault_preview.can_sync(self._reviewed_plan.vaults)))

    def _mirror_selection_changed(self):
        if self.plan is not None:
            self._update_counts(self.plan, self.vault_preview.totals(self.plan.vaults))
            if self._reviewed_plan is not None:
                self._set_status("已更新本轮范围，请核对所选变更。" if self._mirror_selection_ready()
                                 else "请勾选有变更且可执行的仓库。")
        self._refresh_actions()

    def _start_mirror(self, intent: SyncIntent, deep: bool = False, *, display_selection=None) -> None:
        if self.busy or self._exit_requested:
            return
        if self._reject_unsafe_state_location():
            return
        if intent is not SyncIntent.PREVIEW and self._recovery_page_keys():
            self._set_status(
                "存在待处理事务，请到事务处理页选择确认完成或确认回退。", "warning",
            )
            return
        source, target = self._paths()
        if not source or not target:
            self._set_status("请先填写本机仓库和移动硬盘仓库的位置。", "warning")
            return
        if intent is SyncIntent.MANUAL and (input_error := sync_input_error(source, target)):
            self._set_status(input_error, "warning")
            return
        if intent is SyncIntent.SCHEDULED and (
            not self.settings.schedule_enabled
            or (source, target) != (self.settings.bound_source, self.settings.bound_target)
        ):
            return
        if intent is SyncIntent.SCHEDULED and any(
                panel.enabled and automatic_overlap(source, target, panel.config["source"],
                                                    panel.active_target or panel.config["target"])
                for panel in self.live_panels.values()):
            self.pause_schedule()
            self._set_status("定时范围与实时同步重叠，定时已暂停。", "warning")
            return
        reviewed = self._reviewed_plan if intent is SyncIntent.MANUAL else None
        if reviewed is not None and not self._mirror_selection_ready():
            return
        selected = self.vault_preview.partial_selection if reviewed is not None else None
        self._reviewed_plan = None
        if reviewed is None:
            self._invalidate_plan()
        self.last_result = None
        self._persist(remember_target=True)
        source_name, target_name = self._endpoint_names()
        if reviewed is None:
            self.empty_title.setText("正在读取仓库变化…")
            self.empty_detail.setText(
                "完整校验会重新读取两端需要比较的内容，可随时取消。" if deep
                else "首次比较会读取文件内容，完成的校验记录可供下次使用。"
            )
        action = "复核已预览的变更" if reviewed is not None else "完整内容校验" if deep else "分析差异"
        if display_selection is not None:
            action = "核对实时同步后剩余差异"
        self._set_status(f"正在{action} · {source_name} → {target_name}", "busy")
        trigger = "自动" if display_selection is not None else "定时" if intent is SyncIntent.SCHEDULED else "手动"
        self._log(f"{trigger}{action}：{source} → {target}",
                  feature="mirror", event=action)
        binding = self.settings.bound_vault_scope if intent is SyncIntent.SCHEDULED else None
        request = SyncRequest(source, target, source_name, target_name, SYNC_MODE_MIRROR, intent, deep, reviewed,
                              selected, VaultScope.from_record(binding) if binding is not None else None,
                              display_selection=display_selection, reuse_attachments=self.daily_sync.isChecked())
        self._preview_request = request if intent is SyncIntent.PREVIEW else None
        self._start_worker(request)

    def _start_worker(self, request: SyncRequest) -> None:
        self._cancel_event = threading.Event()
        self._pending_outcome = None
        self._operation = "analyze"
        self._job_started = time.monotonic()
        event = ("analyze_deep" if request.deep else "analyze") if request.intent is SyncIntent.PREVIEW else "sync"
        self._begin_log_task("mirror", event)
        self._progress_key = None
        self._copy_started = 0.0
        self.progress_bar.setRange(0, 0)
        self.current_file.setText("正在准备…")
        self.speed_label.setText("")
        worker = SyncWorker(self._mirror_engine, request, self._cancel_event)
        worker.setParent(self)
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_completed)
        worker.confirmation_requested.connect(self._show_worker_confirmation)
        worker.execution_started.connect(self._show_mirror_execution)
        worker.finished.connect(self._thread_finished)
        worker.finished.connect(worker.deleteLater)
        self._thread = worker
        self._worker = worker
        self._refresh_actions()
        worker.start()

    def _show_mirror_confirmation(self, plan: SyncPlan) -> bool:
        self._accept_plan(plan, scheduled=False)
        if self.plan is not plan:
            return False
        self._set_status("等待确认本轮方向和最终差异。", "busy")
        return True

    @Slot(object)
    def _show_mirror_execution(self, preview: SyncPlan | None) -> None:
        request = self._worker.request
        self._operation = "execute"
        self._catalog_display.invalidate()
        if self._cancel_event.is_set():
            return
        if preview is not None:
            self._accept_plan(preview, scheduled=False)
        self._set_status(
            f"正在更新{request.target_name}；{request.source_name}只读取。", "busy",
        )
        self._log(
            f"开始同步：以 {request.source_name} {request.source} 为准，仅更新 {request.target_name} "
            f"{request.target}，包括删除。",
            feature="mirror", event="执行",
        )

    @Slot(object)
    def _on_completed(self, outcome: tuple[str, Any]) -> None:
        self._pending_outcome = outcome

    @Slot()
    def _thread_finished(self) -> None:
        operation = self._operation
        request = self._worker.request
        scheduled = request.intent is SyncIntent.SCHEDULED
        outcome = self._pending_outcome or ("error", "后台任务结束，但未返回结果。")
        log_context = self._log_context
        if operation == "analyze" and self._cancel_event.is_set():
            outcome = ("cancelled", None)
        self._worker = None
        self._thread = None
        self._pending_outcome = None
        self._dismiss_worker_confirmation()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.speed_label.setText("")
        self._refresh_actions()
        if self._exit_requested:
            self._end_log_task(log_context, outcome)
            self._finish_exit()
            return

        status, payload = outcome
        if status == "cancelled":
            self._invalidate_plan()
            self._set_status("本轮已取消，尚未执行写入。已完成的校验记录可复用。", "warning")
            self.current_file.setText("已停止后续操作。")
            self.empty_title.setText("本轮已取消")
            self.empty_detail.setText("可以继续预览变更或启动新一轮同步。")
            self._log("任务已取消。", level="cancelled")
        elif status == "error":
            self._invalidate_plan()
            self._set_status("本轮未完成，请查看具体原因。", "error")
            self.current_file.setText(str(payload))
            self.current_file.setToolTip(str(payload))
            self.empty_title.setText("未能完成分析" if operation == "analyze" else "本轮同步未完成")
            self.empty_detail.setText(str(payload))
            self._log(str(payload), level="error")
            self._notify("本轮同步未完成", str(payload), warning=True)
        elif isinstance(payload, SyncPlan):
            if request.intent is not SyncIntent.PREVIEW or self._preview_request is request:
                if self._preview_request is request and self._mirror_engine.prepared(payload) and payload.can_select_vaults:
                    self._reviewed_plan = payload
                display = payload if request.display_selection is not None else preview_copy(payload)
                self._accept_plan(display, scheduled, initial=request.display_selection)
                if request.display_selection is not None and self.plan is not None:
                    self.preview_title.setText(f"实时同步后剩余差异 · {request.target_name}")
                if request.intent is not SyncIntent.PREVIEW and self.plan and self.plan.can_execute and not self.plan.has_changes:
                    self.preview_title.setText(f"同步后剩余差异 · {request.target_name}")
        else:
            self._accept_result(payload, request)
        self._preview_request = None
        self._end_log_task(log_context, outcome)
        self.pages["transactions"].refresh_records()
        self._refresh_actions()

    def _display_plan(self, plan: SyncPlan, *, initial=None) -> bool:
        self.plan = plan
        if not self._plan_matches_paths():
            self._invalidate_plan()
            self._set_status("分析期间路径发生变化，请重新分析差异。", "warning")
            return False
        source_name, target_name = self._endpoint_names()
        self.table_model.set_context(plan.source, plan.target, source_name, target_name)
        self.vault_preview.set_groups(sync_groups(plan), initial=initial)
        self._update_counts(plan)
        self.filter_tabs.setCurrentIndex(0)
        self._change_filter(0)
        return True

    def _accept_plan(self, plan: SyncPlan, scheduled: bool, *, initial=None) -> None:
        if not self._display_plan(plan, initial=initial):
            return
        source_name, target_name = self._endpoint_names()
        self.progress_bar.setValue(1000)
        self.current_file.setText(f"分析完成于 {datetime.now():%H:%M:%S} · 尚未修改仓库；预览中的删除仅发生在{target_name}。")
        self.current_file.setToolTip("")
        if not plan.can_execute:
            errors = plan.errors or [item.reason for item in plan.items if item.action == "error"]
            hint = "可取消勾选异常仓库，再同步其他仓库。" if plan.can_select_vaults else "本轮无法同步。"
            self._set_status(f"{hint} {errors[0] if errors else '存在无法处理的文件。'}", "error")
            self.empty_title.setText("本轮无法同步")
            self.empty_detail.setText(errors[0] if errors else "请查看异常列表及日志。")
            for error in errors:
                self._log(error, level="error")
            if scheduled:
                self._log("定时任务本轮跳过；下次到点重新检查。")
            self._notify("本轮无法同步", errors[0] if errors else "请查看日志。", warning=True)
            return
        counts = plan.counts
        self._log(
            f"分析完成：以下操作仅发生在 {target_name} {plan.target}；新增 {counts['add']} 文件 / {counts['mkdir']} 文件夹，"
            f"更新 {counts['update']}，重命名 {counts.get('rename', 0)}，删除 {counts['delete']} 文件 / {counts['rmdir']} 文件夹，"
            f"跳过 {counts['skip']}，待复制 {format_bytes(plan.bytes_to_copy)}。"
            + (f" {plan.analysis_summary}。" if plan.analysis_summary else "")
        )
        if counts["defer"]:
            for path in plan.pending_settings:
                self._log(f"待同步配置：{path}", level="warning")
        if not plan.has_changes:
            if counts["verify"] or counts["baseline"]:
                pending = f" 另有 {counts['defer']:,} 个活动配置待同步。" if counts["defer"] else ""
                detail = f"{counts['verify']:,} 个文件待复核，点击同步会核实正文。" if counts["verify"] else ""
                if counts["baseline"]:
                    detail += f"{counts['baseline']:,} 个文件沿用记录，可用完整内容校验核实正文。"
                self._set_status(detail + pending)
                self.empty_title.setText("尚未发现需要写入的变更")
                self.empty_detail.setText(detail)
                return
            if counts["defer"]:
                self._set_status(f"{counts['defer']:,} 个活动配置待同步，可在保存完成后重新预览。", "warning")
                self.empty_title.setText("配置待同步")
                self.empty_detail.setText("点击仓库查看正在变化的配置。")
                return
            self._set_status(f"本轮扫描中{target_name}与{source_name}一致，待复制 0 字节。", "success")
            self.empty_title.setText("两端已经一致")
            self.empty_detail.setText("没有需要同步的变化。")
            return
        if scheduled and would_empty_target(plan):
            self.pause_schedule()
            self._set_status(f"{source_name}来源仓库为空，定时已暂停。请检查预览并手动确认。", "warning")
            self._log(f"{source_name}来源仓库为空，本轮未清空{target_name}。需要手动确认后同步。")
            self._notify(f"需要确认：{source_name}来源仓库为空", f"定时已暂停，{target_name}内容已保留。请检查来源仓库后手动同步。", warning=True)
            return
        if self._reviewed_plan is not None:
            hint = "同步时需确认清空目标。" if would_empty_target(plan) else f"点击“同步到{target_name}”即可执行。"
            if counts["defer"]:
                hint += f" {counts['defer']:,} 个活动配置及删除留待下次同步。"
            if counts["verify"]:
                hint += f" 写入前会复核 {counts['verify']:,} 个上次一致的文件。"
            if counts["baseline"]:
                hint += f" {counts['baseline']:,} 个文件沿用记录。"
            self._set_status(f"预览已就绪。{hint}", "success")
        elif initial is not None:
            self._set_status("实时同步后仍有差异，可查看明细。", "warning")
        self._refresh_actions()

    def _update_counts(self, plan: SyncPlan, totals=None) -> None:
        if not plan.can_select_vaults:
            self.preview_title.setText("差异预览未完成")
            self.copy_summary.setText("待复制  未核实")
            for action, value in self.stat_values.items():
                value.setText("—")
                self.stat_details[action].setText("扫描未完成")
            for index, (name, _) in enumerate(FILTERS):
                self.filter_tabs.setTabText(index, name)
            return
        counts, size = totals if totals is not None else (plan.counts, plan.bytes_to_copy)
        source_name, target_name = self._endpoint_names()
        self.stat_values["add"].setText(f"{counts['add'] + counts['mkdir']:,}")
        self.stat_values["update"].setText(f"{counts['update'] + counts.get('rename', 0):,}")
        self.stat_values["delete"].setText(f"{counts['delete'] + counts['rmdir']:,}")
        self.stat_values["skip"].setText(f"{counts['skip']:,}")
        self.stat_details["add"].setText(f"{counts['add']:,} 文件 · {counts['mkdir']:,} 文件夹")
        self.stat_details["update"].setText(
            f"{counts['update']:,} 内容更新 · {counts['rename']:,} 重命名"
            if counts.get("rename") else f"使用{source_name}的内容"
        )
        self.stat_details["delete"].setText(f"{counts['delete']:,} 文件 · {counts['rmdir']:,} 文件夹")
        detail = " · ".join(f"{counts[a]:,} {label}" for a, label in (("verify", "待复核"), ("baseline", "沿用记录"))
                            if counts[a])
        self.stat_details["skip"].setText(detail or "内容未变化，无需复制")
        self.copy_summary.setText(f"待复制  {format_bytes(size)}")
        if totals is not None:
            return
        for index, (name, actions) in enumerate(FILTERS):
            total = len(plan.items) if actions is None else sum(counts.get(action, 0) for action in actions)
            self.filter_tabs.setTabText(index, f"{name} {total:,}")

    def _accept_result(self, result: SyncResult, request: SyncRequest) -> None:
        self.live_panels["mirror"].check_now()
        self.last_result = result
        self._reviewed_plan = None
        source_name, target_name = request.source_name, request.target_name
        remaining = result.remaining_plan
        if remaining is not None and self._display_plan(remaining, initial=result.selected_vaults):
            self.preview_title.setText(f"同步后剩余差异 · {target_name}")
            if remaining.can_execute and not remaining.has_changes and not remaining.pending_settings:
                self.empty_title.setText("没有待同步的变更")
                self.empty_detail.setText("沿用记录的文件可用完整内容校验核实正文。" if remaining.counts["baseline"]
                                          else "本轮结束时已核对两端。可在“全部”中查看文件。")
        else:
            self._invalidate_plan()
            self.preview_title.setText("剩余差异尚未核实")
            self.empty_title.setText("需要重新预览变更")
            self.empty_detail.setText(result.preview_error or "本轮结束前未取得完整清单。")
        summary = (
            f"{target_name}：复制 {result.copied_files:,} 个文件（{format_bytes(result.copied_bytes)}），"
            f"删除 {result.deleted_files:,} 个文件、{result.deleted_dirs:,} 个文件夹，"
            f"跳过 {result.skipped_files:,} 个文件。"
        )
        if getattr(result, "renamed_items", 0):
            summary += f" 重命名 {result.renamed_items:,} 项。"
        if result.baseline_files:
            summary += f" 另有 {result.baseline_files:,} 个文件沿用记录。"
        self.current_file.setText(summary)
        self.current_file.setToolTip(summary)
        self.speed_label.setText(f"用时 {result.duration_seconds:,.1f} 秒")
        if result.status == "success":
            self._set_status(f"同步完成，{target_name}已更新；本程序未覆盖或删除{source_name}的文件。", "success")
            self.progress_bar.setValue(1000)
            self._log(f"同步成功：{summary} {source_name}只读取，未覆盖或删除；用时 {result.duration_seconds:.1f} 秒。")
            if not self.isVisible():
                self._notify(f"{target_name}更新完成", f"{summary} {source_name}只读取，未覆盖或删除。")
        elif result.status == "pending":
            message = result.pending_summary()
            self._set_status(message, "warning")
            self.current_file.setToolTip(summary + "\n" + "\n".join(result.pending_details()))
            self._log(f"{summary} {message}", level="warning")
            if not self.isVisible():
                self._notify(f"{target_name}有配置待同步", message, warning=True)
        elif result.status == "cancelled":
            self._set_status(f"已取消更新{target_name}，已完成部分保留；{source_name}只读取。请重新分析。", "warning")
            self._log(f"同步已取消：{summary}", level="cancelled")
        else:
            if result.preflight_failed:
                self._set_status("执行前复核失败，仓库尚未修改。请重新预览变更。", "warning")
                self.current_file.setText(result.errors[0])
                self.current_file.setToolTip(result.errors[0])
            else:
                self._set_status(f"{target_name}本轮同步未完成，已停止后续操作。请查看日志并重新分析。", "error")
            self._log(f"同步未完成：{summary}")
            self._notify(f"{target_name}更新未完成", result.errors[0] if result.errors else "请查看日志。", warning=True)
        if result.status != "cancelled":
            for error in result.errors:
                self._log(error, level="error")
        if result.timing_summary:
            self._log(result.timing_summary)
        for detail in result.pending_details():
            self._log(f"待同步配置：{detail}", level="warning")
        for entry in result.deletion_log(request.target):
            self._log(entry)
        if result.preview_error:
            self._log(f"剩余差异复核未完成：{result.preview_error}", level="warning")

    @Slot(object)
    def _on_progress(self, progress: Progress) -> None:
        if self._worker is None or self._exit_requested:
            return
        if self._cancel_event.is_set():
            return
        request = self._worker.request
        source_name, target_name = request.source_name, request.target_name
        names = {
            "scan": "正在扫描文件",
            "hash": "正在校验文件内容",
            "compare": "正在比较差异",
            "copy": "正在复制文件",
            "copied": "正在复制文件",
            "delete": f"正在清理{target_name}多余内容",
            "done": "正在完成本轮任务",
        }
        if self._operation == "execute" and progress.phase in ("copy", "copied", "hash"):
            message = f"正在复制并校验至{target_name}；{source_name}只读取"
        elif progress.phase == "hash":
            message = "当前文件写入校验" if self._operation == "execute" else "当前文件内容校验"
        elif progress.phase == "delete":
            message = f"仅从{target_name}删除多余内容；{source_name}只读取"
        elif progress.phase in ("copy", "copied", "rename"):
            message = f"正在更新{target_name}；{source_name}只读取"
        else:
            message = (progress.message or names.get(progress.phase, "正在处理…")).replace("源端", source_name).replace("目标", target_name)
        self._set_status(message, "busy")
        path = progress.relative_path or "正在检查仓库…"
        actual = absolute_item_path(request.target, progress.relative_path)
        self.current_file.setText(f"{target_name}：{actual}" if self._operation == "execute" and progress.relative_path else path)
        self.current_file.setToolTip(
            f"本次只读取：{request.source}\n本次仅修改：{request.target}\n{path}"
        )
        if progress.total_bytes > 0:
            self.progress_bar.setRange(0, 1000)
            self.progress_bar.setValue(min(1000, int(progress.completed_bytes * 1000 / progress.total_bytes)))
            now = time.monotonic()
            key = (progress.phase, progress.relative_path)
            if key != self._progress_key or progress.completed_bytes < self._progress_last_bytes:
                self._progress_started = now
                self._progress_initial_bytes = progress.completed_bytes
            self._progress_key = key
            self._progress_last_bytes = progress.completed_bytes
            if progress.phase in ("copy", "copied"):
                if not self._copy_started:
                    self._copy_started = now
                    self._copy_initial_bytes = progress.completed_bytes
                started = self._copy_started
                initial_bytes = self._copy_initial_bytes
            else:
                started = self._progress_started
                initial_bytes = self._progress_initial_bytes
            started = getattr(progress, "_rate_started", started)
            initial_bytes = getattr(progress, "_rate_initial_bytes", initial_bytes)
            elapsed = now - started
            rate = max(0, progress.completed_bytes - initial_bytes) / max(0.1, elapsed)
            speed = f" · {format_bytes(rate)}/秒" if elapsed >= 0.15 else ""
            label = "当前文件 " if progress.phase in ("hash", "recheck") else "总计 "
            self.speed_label.setText(
                f"{label}{format_bytes(progress.completed_bytes)} / {format_bytes(progress.total_bytes)}{speed}"
            )
        elif progress.total_files > 0:
            self.progress_bar.setRange(0, 1000)
            self.progress_bar.setValue(min(1000, int(progress.completed_files * 1000 / progress.total_files)))
            self.speed_label.setText(f"{progress.completed_files:,} / {progress.total_files:,} 项")
        else:
            self.progress_bar.setRange(0, 0)
            self.speed_label.setText(f"{progress.completed_files:,} 项" if progress.completed_files else "")

    @Slot()
    def cancel_operation(self) -> None:
        if not self.busy:
            return
        if self._feature_worker is not None:
            self._feature_worker.request_cancel()
            if self._feature_page is not None:
                self._feature_page.set_status("正在取消，请等待当前步骤安全停止…", "warning")
        else:
            self._cancel_event.set()
        self._dismiss_worker_confirmation()
        self._set_status("正在取消，请等待当前操作安全停止…", "warning")
        self.cancel_button.setEnabled(False)
        self.nav_cancel_button.setEnabled(False)
        self._log("已请求取消，等待后台任务停止。")

    def _set_status(self, text: str, kind: str = "neutral") -> None:
        colors = {"neutral": "#8A9A9F", "busy": "#5E8AA2", "success": "#53916F", "warning": "#B38749", "error": "#B66B5D"}
        if self.status_label.text() == text and getattr(self, "_status_kind", "") == kind:
            return
        self._status_kind = kind
        self.status_label.setText(text)
        self.status_label.setToolTip(text)
        self.status_dot.setStyleSheet(f"color: {colors.get(kind, colors['neutral'])}; font-size: 9px;")

    @Slot(int)
    def _change_filter(self, index: int) -> None:
        self.filter_model.set_actions(FILTERS[max(0, index)][1])
        self.vault_preview.set_actions(FILTERS[max(0, index)][1])
        if self.vault_preview.model.rowCount():
            self.preview_stack.setCurrentIndex(1)
        else:
            self.preview_stack.setCurrentIndex(0)
            if self.vault_preview.model.groups:
                self.empty_title.setText("此分类没有文件")
                self.empty_detail.setText("切换其他分类查看本轮差异。")

    def _table_context_menu(self, position: Any) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        menu = QMenu(self)
        copy_target = menu.addAction("复制实际修改位置")
        copy = menu.addAction("复制相对路径")
        chosen = menu.exec(self.table.viewport().mapToGlobal(position))
        if chosen == copy:
            paths = [self.table_model.items[self.filter_model.mapToSource(index).row()].relative_path for index in rows]
            QApplication.clipboard().setText("\n".join(paths))
        elif chosen == copy_target:
            self.copy_selected_target_paths()

    def copy_selected_target_paths(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        paths = [self.filter_model.index(index.row(), PlanTableModel.TARGET_COLUMN).data() for index in rows]
        QApplication.clipboard().setText("\n".join(paths))

    def _load_log(self) -> None:
        self._log_entries, self._log_issues = read_entries(self.state_dir)
        self._log_lines = [f"[{entry.timestamp}] {entry.message}" for entry in self._log_entries][-3000:]

    def _begin_log_task(self, feature, kind):
        events = {"analyze": "分析差异", "preview": "预览", "sync": "同步", "execute": "执行", "archive": "打包",
                  "scan": "扫描", "rollback": "回退", "finalize": "清理事务备份", "clear": "清理",
                  "inspect_recovery": "检查恢复方案", "resolve": "保留现状结束事务",
                  "restore": "恢复", "statistics": "统计", "catalog": "读取仓库列表", "analyze_deep": "完整内容校验",
                  "prepare_clear": "检查完成范围", "clear_all": "确认完成", "maintain_backups": "整理部署备份"}
        event = events.get(kind, kind or "任务")
        self._log_context = (feature, event, uuid.uuid4().hex)
        self._log("任务开始。")

    def _end_log_task(self, context, outcome):
        if context is None:
            return
        status, payload = outcome
        result_status = getattr(payload, "status", status)
        errors = getattr(payload, "errors", ()) or getattr(payload, "failures", ())
        issues = getattr(payload, "issues", ()) or getattr(getattr(payload, "choices", None), "issues", ())
        level = ("cancelled" if result_status == "cancelled" else
                 "error" if status == "error" or errors or result_status in ("failed", "error", "partial") else
                 "warning" if issues or getattr(payload, "pending_settings", ()) else "success")
        label = {"success": "任务完成。", "error": "任务未完成，请查看本次任务记录。",
                 "cancelled": "任务已取消。", "warning": "任务返回了提示或不完整结果，请查看本次任务记录。"}[level]
        self._log(label, feature=context[0], event=context[1], task=context[2], level=level)
        if self._log_context == context:
            self._log_context = None

    def _log(self, message: str, *, feature=None, event=None, task=None, level="info") -> None:
        context = self._log_context
        if context and (feature is None or feature == context[0]):
            feature, default_event, default_task = context
        else:
            feature, default_event, default_task = feature or "system", "记录", ""
        entry = new_entry(message, feature, event or default_event, task if task is not None else default_task, level)
        line = f"[{entry.timestamp}] {message}"
        self._log_lines.append(line)
        self._log_lines = self._log_lines[-3000:]
        self._log_entries.append(entry)
        if self._log_dialog is not None:
            self._log_dialog.set_entries(self._log_entries, self._log_issues)
        if self._state_location_error():
            return
        logging.getLogger(__name__).info(message)
        try:
            append_entry(self.state_dir, entry)
            path = self.state_dir / "ui.log"
            if path.exists() and path.stat().st_size > 2_000_000:
                path.replace(self.state_dir / "ui.previous.log")
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except OSError as exc:
            self._log_issues.append(f"操作日志无法保存：{exc}")

    @Slot()
    def show_logs(self) -> None:
        if self._log_dialog is None:
            self._log_dialog = OperationLogDialog(self)
            self.log_view = self._log_dialog.view
        self._log_dialog.set_entries(self._log_entries, self._log_issues)
        self._log_dialog.show()
        self._log_dialog.raise_()
        self._log_dialog.activateWindow()

    def _notify(self, title: str, message: str, warning: bool = False) -> None:
        if self.tray.isVisible():
            self.tray.showMessage(
                title,
                message[:350],
                QSystemTrayIcon.MessageIcon.Warning if warning else QSystemTrayIcon.MessageIcon.Information,
                8000,
            )

    @Slot()
    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @Slot()
    def _tray_sync(self) -> None:
        self._show_window()
        if not self.busy:
            self._show_page("mirror")
            self.analyze()

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_window()

    @Slot()
    def request_exit(self) -> None:
        if self._exit_requested:
            return
        self._exit_requested = True
        self._timer.stop()
        for panel in self.live_panels.values():
            panel.close_watch()
        self._save_timer.stop()
        if self.busy:
            if self._feature_worker is not None:
                self._feature_worker.request_cancel()
            else:
                self._cancel_event.set()
            self._dismiss_worker_confirmation()
            self._persist()
            self._set_status("正在安全停止后台任务，完成后退出…", "warning")
            self._refresh_actions()
            return
        self._persist()
        self._finish_exit()

    def _finish_exit(self) -> None:
        self._mirror_engine.content_cache.close()
        self.pages["vault_backup"]._engine.content_cache.close()
        self.tray.hide()
        if self._log_dialog:
            self._log_dialog.hide()
        self.hide()
        QApplication.instance().quit()

    def nativeEvent(self, event_type, message):
        if os.name == "nt" and any(p.enabled for p in getattr(self, "live_panels", {}).values()):
            msg = wintypes.MSG.from_address(int(message))
            device = msg.message == 0x219 and msg.wParam in (7, 0x8000, 0x8004)
            resume = msg.message == 0x218 and msg.wParam in (7, 18)
            if device or resume:
                for panel in self.live_panels.values():
                    if panel.enabled:
                        panel.next_probe = 0
                        panel.device_changed = True
        return super().nativeEvent(event_type, message)

    def closeEvent(self, event: Any) -> None:
        if self._exit_requested:
            if self.busy:
                event.ignore()
            else:
                event.accept()
            return
        if any(getattr(worker, "confirmation_exchange", None) is not None
               for worker in (self._worker, self._feature_worker)):
            if any(p.enabled for p in self.live_panels.values()):
                if self._worker_confirmation_dialog is not None:
                    self.cancel_operation()
                    self._dismiss_worker_confirmation()
            else:
                event.ignore()
                self.request_exit()
                return
        background = self.busy or self.schedule_toggle.isChecked() or any(p.enabled for p in self.live_panels.values())
        tracking = not background and self.tray.isVisible() and (
            self._mirror_engine.content_cache.tracking_portable_files()
            or self.pages["vault_backup"]._engine.content_cache.tracking_portable_files())
        if background or tracking:
            event.ignore()
            self._persist()
            if self.tray.isVisible():
                self.hide()
                if not self._tray_close_notified:
                    detail = "后台任务继续运行。" if background else "移动盘文件继续跟踪，重新打开可复用校验结果。"
                    self._notify("ObManage 已进入托盘", detail + "从托盘菜单选择「退出」可结束程序。")
                    self._tray_close_notified = True
            else:
                self._set_status("系统托盘不可用，窗口保留以便管理后台任务。", "warning")
            return
        event.accept()
        self.request_exit()
