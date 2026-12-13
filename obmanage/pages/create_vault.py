from __future__ import annotations

import os
import sqlite3
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QCheckBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton

from ..management.comsync import source_root
from ..management.comsync_targets import DirectoryBinding
from ..management.create_vault import NewVaultRequest
from ..management.vault_registration import create_and_register, pending_entries
from ..models import SyncError
from .common import FeaturePage, panel


def _field(layout, title, *, read_only=False):
    row = QHBoxLayout()
    label = QLabel(title)
    label.setFixedWidth(92)
    row.addWidget(label)
    edit = QLineEdit()
    edit.setReadOnly(read_only)
    edit.setAccessibleName(title)
    label.setBuddy(edit)
    edit.textChanged.connect(edit.setToolTip)
    row.addWidget(edit, 1)
    layout.addLayout(row)
    return row, edit


class CreateVaultPage(FeaturePage):
    page_key = "create_vault"
    edit_preset_requested = Signal()

    def __init__(self, state_dir, settings, comsync):
        super().__init__("新建仓库", "在总仓库或子文件夹中创建仓库，并配置初始组件。")
        self.state_dir = state_dir
        self.comsync = comsync
        self._pending_path = ""
        self._registration_timer = QTimer(self)
        self._registration_timer.setInterval(2000)
        self._registration_timer.timeout.connect(self._check_registration)
        root = settings.get("root")
        self._custom_root = root if isinstance(root, str) else ""

        _, main = panel(self.body)
        row, self.name_edit = _field(main, "新仓库名称")
        self.name_edit.setObjectName("new_vault_name")
        self.name_edit.setPlaceholderText("输入名称")
        self.create_button = QPushButton("确认新建")
        self.create_button.setObjectName("Primary")
        row.addWidget(self.create_button)
        _, self.destination_edit = _field(main, "完整路径", read_only=True)
        self.open_after = QCheckBox("创建后用 Obsidian 打开新仓库")
        self.open_after.setObjectName("new_vault_open_after")
        self.open_after.setChecked(settings.get("open_after") is True)
        main.addWidget(self.open_after)

        _, location = panel(self.body)
        row, self.root_edit = _field(location, "总仓库位置", read_only=True)
        self.browse_root = QPushButton("更改位置")
        self.reset_root = QPushButton("使用预设")
        row.addWidget(self.browse_root)
        row.addWidget(self.reset_root)
        row, self.subfolder_edit = _field(location, "子文件夹")
        self.subfolder_edit.setObjectName("new_vault_subfolder")
        self.subfolder_edit.setClearButtonEnabled(True)
        self.subfolder_edit.setPlaceholderText("留空使用总仓库，或输入要新建的子文件夹")
        self.browse_subfolder = QPushButton("选择已有…")
        row.addWidget(self.browse_subfolder)

        _, config = panel(self.body)
        row, self.source_edit = _field(config, "配置来源", read_only=True)
        self.edit_preset = QPushButton("设置组件…")
        row.addWidget(self.edit_preset)
        self.component_label = QLabel()
        self.component_label.setWordWrap(True)
        self.component_label.setTextFormat(Qt.TextFormat.PlainText)
        self.component_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        config.addWidget(self.component_label)
        self.body.addStretch()

        self._load_preset()
        if settings.get("subfolder_root") == self.root_edit.text() and isinstance(settings.get("subfolder"), str):
            self.subfolder_edit.setText(settings["subfolder"])
        self.name_edit.textChanged.connect(self._inputs_changed)
        self.subfolder_edit.textChanged.connect(self._inputs_changed)
        self.subfolder_edit.textChanged.connect(self.settings_changed)
        self.browse_root.clicked.connect(self._choose_root)
        self.reset_root.clicked.connect(lambda: self._set_root(""))
        self.browse_subfolder.clicked.connect(self._choose_subfolder)
        self.create_button.clicked.connect(self.start_creation)
        self.name_edit.returnPressed.connect(self.start_creation)
        self.open_after.toggled.connect(self.settings_changed)
        self.edit_preset.clicked.connect(self.edit_preset_requested)
        comsync.settings_changed.connect(self._load_preset)
        self._inputs_changed()

    def _load_preset(self):
        root = self._custom_root or self.comsync.root_picker.value
        if self.root_edit.text() != root:
            self.subfolder_edit.clear()
            self.root_edit.setText(root)
            self.root_edit.setCursorPosition(0)
        self.reset_root.setVisible(bool(self._custom_root))
        source = self.comsync.source_picker.value
        self.source_edit.setText(str(source_root(source)) if source else "内置基础配置")
        self.source_edit.setCursorPosition(0)
        if source:
            labels = [self.comsync.component_boxes[key].text() for key in self.comsync.selected_component_ids()]
            text = "、".join(labels) if labels else "基础仓库目录 .obsidian"
        else:
            text = ".obsidian、File/Note（笔记）、File/Attachment（附件）、File/Templater（模板）"
        self.component_label.setText(f"初始组件　{text}")
        self._inputs_changed()

    def _set_root(self, root):
        self._custom_root = root
        self._load_preset()
        self.settings_changed.emit()

    def _choose_root(self):
        path = QFileDialog.getExistingDirectory(self, "选择总仓库位置", self.root_edit.text())
        if path:
            self._set_root(os.path.normpath(path))

    def _choose_subfolder(self):
        root = self.root_edit.text()
        path = QFileDialog.getExistingDirectory(self, "选择总仓库内的子文件夹", root,
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.ReadOnly)
        if path:
            try:
                collection = DirectoryBinding.capture(root)
                chosen = DirectoryBinding.capture(path)
                relative = Path(chosen.physical).relative_to(collection.physical)
            except ValueError:
                self.set_status("请选择总仓库位置以内的子文件夹。", "error")
                return
            except (OSError, SyncError) as exc:
                self.set_status(str(exc), "error")
                return
            self.subfolder_edit.setText(str(relative) if relative.parts else "")

    def settings_payload(self):
        return {"root": self._custom_root, "subfolder": self.subfolder_edit.text(),
                "subfolder_root": self.root_edit.text(), "open_after": self.open_after.isChecked()}

    def showEvent(self, event):
        super().showEvent(event)
        self._check_registration()

    def _check_registration(self):
        if self._task_active or self.name_edit.text() or not self.isVisible():
            return
        try:
            pending = pending_entries(self.state_dir)
        except (sqlite3.Error, OSError, ValueError, SyncError) as exc:
            self.set_status(f"无法读取 Obsidian 待登记记录。{exc}", "warning")
            return
        if self._pending_path and self._pending_path not in pending:
            self.set_status(f"已登记到 Obsidian　{self._pending_path}", "success")
            self.message_logged.emit(self.status_label.text())
            self._pending_path = ""
        if not pending:
            self._registration_timer.stop()
            return
        if self._pending_path not in pending:
            self._pending_path = next(iter(pending))
            self.set_status(f"Obsidian 退出后将自动登记　{self._pending_path}")
        if error := pending[self._pending_path]:
            self.set_status(f"待登记仓库　{self._pending_path}\n{error}", "warning")
        self._registration_timer.start()

    def repository_paths(self):
        return (self.root_edit.text(),)

    def _request(self):
        return NewVaultRequest(self.root_edit.text(), self.subfolder_edit.text(), self.name_edit.text(),
                               self.comsync.source_picker.value, self.comsync.selected_component_ids())

    def _inputs_changed(self):
        try:
            path = str(self._request().destination())
        except (SyncError, ValueError) as exc:
            path = ""
            if self.name_edit.text():
                self.set_status(str(exc), "error")
        else:
            self.set_status("就绪")
        self.destination_edit.setText(path)
        self.destination_edit.setCursorPosition(0)
        self.refresh_actions()

    def refresh_actions(self):
        available = not (self._global_busy or self._task_active)
        for widget in (self.name_edit, self.subfolder_edit, self.browse_root, self.reset_root, self.edit_preset, self.open_after):
            widget.setEnabled(available)
        self.browse_subfolder.setEnabled(available and bool(self.root_edit.text()))
        blocked = self._external_recovery_pending
        self.create_button.setEnabled(available and not blocked and bool(self.destination_edit.text()))
        self.create_button.setToolTip("请先在“事务处理”完成待恢复事务。" if blocked else self.destination_edit.text())

    def start_creation(self):
        if self.create_button.isEnabled():
            self.start_task("新建仓库", partial(create_and_register, self._request(), self.state_dir,
                                                open_after=self.open_after.isChecked()))

    def task_finished(self, status, payload):
        super().task_finished(status, payload)
        if status == "ok":
            self.name_edit.clear()
            self.set_status(f"已新建仓库　{payload.path}\n{payload.registration}", "warning" if payload.warning else "success")
            if payload.pending:
                self._pending_path = payload.path
                self._registration_timer.start()
            self.message_logged.emit(self.status_label.text())
            self.name_edit.setFocus()
        elif status == "cancelled":
            self.set_status("已取消新建仓库。", "warning")
