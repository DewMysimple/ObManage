from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHeaderView, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QTabBar,
)

from ..management.incremental import (
    IncrementalAnalysis, IncrementalEngine, IncrementalResult, exclude_nested, selected_plans,
)
from ..models import SyncError
from .backup import BackupPlanTableModel, BackupPlanTableView
from .vault_preview import VaultCheckDelegate
from .common import FeaturePage, PathPicker, format_bytes, panel


def _own_changes(plan):
    return (item for item in plan.items if item.action != "skip" and not plan.vaults.owner(item.relative_path))


class IncrementalPage(FeaturePage):
    """Choose an authoritative endpoint independently for each differing vault."""

    def __init__(self, state_dir: Path, settings: dict[str, Any],
                 default_local: str, default_portable: str) -> None:
        super().__init__(
            "仓库增量处理",
            "按相对路径配对，只列有差异的仓库；逐个指定来源，可在同一批次选择不同方向。",
        )
        self.state_dir = Path(state_dir)
        self.analysis: IncrementalAnalysis | None = None
        self.last_result: IncrementalResult | None = None
        self.choices: dict[str, str] = {}
        self.excluded: set[str] = set()
        self.detail_row = -1
        self.source_selectors: dict[str, QComboBox] = {}
        _, inputs = panel(self.body)
        local = settings.get("local_path", default_local)
        portable = settings.get("portable_path", default_portable)
        self.local_picker = PathPicker("电脑仓库集合", local if isinstance(local, str) else default_local)
        self.portable_picker = PathPicker("移动硬盘集合", portable if isinstance(portable, str) else default_portable)
        inputs.addWidget(self.local_picker)
        inputs.addWidget(self.portable_picker)
        actions = QHBoxLayout()
        self.analyze_button = QPushButton("扫描对应仓库差异")
        self.analyze_button.setObjectName("Primary")
        actions.addWidget(self.analyze_button)
        hint = QLabel("包含视频、配置和 .trash；相同仓库自动隐藏。")
        hint.setWordWrap(True)
        actions.addWidget(hint, 1)
        inputs.addLayout(actions)
        self.deep_checkbox = QCheckBox("完整内容校验（重新读取全部文件，较慢）")
        self.deep_checkbox.setToolTip("默认快速扫描复用已校验且两端快照未变的记录；首次或变化文件仍做 SHA-256。\n"
                                     "若怀疑静默损坏或修改后元数据未变，请勾选完整内容校验。")
        inputs.addWidget(self.deep_checkbox)

        _, vaults = panel(self.body)
        self.summary_label = QLabel("选择两端集合目录后扫描；程序不判断哪一端更新。")
        self.summary_label.setWordWrap(True)
        vaults.addWidget(self.summary_label)
        self.vault_table = QTableWidget(0, 5)
        self.vault_table.setHorizontalHeaderLabels(("选择", "对应仓库", "差异（文件与目录）", "本轮来源", "状态"))
        self.vault_table.setItemDelegateForColumn(0, VaultCheckDelegate(self.vault_table))
        self.vault_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.vault_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.vault_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.vault_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.vault_table.verticalHeader().hide()
        self.vault_table.verticalHeader().setDefaultSectionSize(36)
        self.vault_table.setMinimumHeight(160)
        self.vault_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.vault_table.horizontalHeader()
        header.setMinimumSectionSize(40)
        for column in (1, 2, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(0, 50)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(3, 138)
        vaults.addWidget(self.vault_table, 1)
        self.issues_label = QLabel()
        self.issues_label.setWordWrap(True)
        self.issues_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.issues_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.issues_label.hide()
        vaults.addWidget(self.issues_label)

        self.details_panel, details = panel(self.body)
        self.details_panel.hide()
        self.preview_title = QLabel("选中仓库，可分别查看两种来源方案的影响")
        self.preview_title.setWordWrap(True)
        detail_header = QHBoxLayout()
        detail_header.addWidget(self.preview_title, 1)
        collapse = QPushButton("收起明细")
        collapse.clicked.connect(self._close_details)
        detail_header.addWidget(collapse)
        details.addLayout(detail_header)
        self.preview_tabs = QTabBar()
        self.preview_tabs.addTab("方案：电脑为源")
        self.preview_tabs.addTab("方案：移动硬盘为源")
        details.addWidget(self.preview_tabs)
        self.model = BackupPlanTableModel(self)
        self.table = BackupPlanTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(self.table.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(self.table.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(190)
        details.addWidget(self.table, 1)

        _, footer = panel(self.body)
        self.selection_label = QLabel("请为本轮要执行的仓库选择来源。")
        self.selection_label.setWordWrap(True)
        footer.addWidget(self.selection_label)
        self.confirm_checkbox = QCheckBox("我已确认所选仓库的同步方向与目标删除范围")
        footer.addWidget(self.confirm_checkbox)
        buttons = QHBoxLayout()
        self.execute_button = QPushButton("执行所选仓库更新")
        self.execute_button.setObjectName("Primary")
        self.cancel_button = QPushButton("取消")
        buttons.addWidget(self.execute_button)
        buttons.addWidget(self.cancel_button)
        buttons.addStretch(1)
        footer.addLayout(buttons)

        self.local_picker.changed.connect(self._inputs_changed)
        self.portable_picker.changed.connect(self._inputs_changed)
        self.analyze_button.clicked.connect(self._start_scan)
        self.deep_checkbox.toggled.connect(self._scan_mode_changed)
        self.execute_button.clicked.connect(self._start_execute)
        self.cancel_button.clicked.connect(self.cancel_requested)
        self.confirm_checkbox.toggled.connect(self.refresh_actions)
        self.vault_table.cellClicked.connect(self._browse_row)
        self.vault_table.cellActivated.connect(self._browse_row)
        self.vault_table.itemChanged.connect(self._checked_changed)
        self.preview_tabs.currentChanged.connect(self._refresh_preview)
        self.refresh_actions()

    def settings_payload(self) -> dict[str, Any]:
        return {"local_path": self.local_picker.value, "portable_path": self.portable_picker.value}

    def repository_paths(self) -> tuple[str, ...]:
        return tuple(value for value in (self.local_picker.value, self.portable_picker.value) if value)

    def _paths_match(self) -> bool:
        def normalized(path):
            return os.path.normcase(os.path.realpath(os.path.expanduser(path)))
        return self.analysis is not None and (
            normalized(self.local_picker.value), normalized(self.portable_picker.value)
        ) == (normalized(self.analysis.local_root), normalized(self.analysis.portable_root))

    def invalidate_confirmation(self) -> None:
        self.confirm_checkbox.setChecked(False)

    def _clear_analysis(self) -> None:
        self.analysis = None
        self.last_result = None
        self.choices.clear()
        self.excluded.clear()
        self.source_selectors.clear()
        self.confirm_checkbox.setChecked(False)
        self.vault_table.setRowCount(0)
        self._close_details()
        self.preview_title.setText("选中仓库，可分别查看两种来源方案的影响")
        self.issues_label.hide()
        self.summary_label.setText("尚未扫描；所有仓库来源需逐个选择。")
        self.refresh_actions()

    def _inputs_changed(self, *_: Any) -> None:
        self._clear_analysis()
        self.settings_changed.emit()
        self.set_status("路径已改变，请重新扫描对应仓库。")

    def _start_scan(self) -> None:
        if self._task_active or self._global_busy:
            return
        local, portable = self.local_picker.value, self.portable_picker.value
        if not local or not portable:
            self.set_status("请先选择电脑和移动硬盘的仓库集合目录。", "warning")
            return
        self._clear_analysis()
        state = self.state_dir
        deep = self.deep_checkbox.isChecked()
        self.start_task("scan", lambda cancel, progress: IncrementalEngine(state).analyze(
            local, portable, deep=deep, cancel=cancel, progress=progress))
        if self._task_active:
            self.message_logged.emit(f"开始{'完整内容校验' if deep else '快速扫描'}对应仓库差异；两端仓库只读取。")

    def _scan_mode_changed(self) -> None:
        self._clear_analysis()
        self.set_status("扫描模式已改变，请重新扫描。")

    def _accept_analysis(self, analysis: IncrementalAnalysis) -> None:
        self._clear_analysis()
        self.analysis = analysis
        if not self._paths_match():
            self._clear_analysis()
            self.set_status("扫描期间路径已改变，请重新扫描。", "warning")
            return
        self.vault_table.setRowCount(len(analysis.pairs))
        for row, pair in enumerate(analysis.pairs):
            plan = pair.local_plan or pair.portable_plan
            counts = Counter(item.action for item in _own_changes(plan)) if plan else {}
            local_only = counts.get("add", 0) + counts.get("mkdir", 0)
            portable_only = counts.get("delete", 0) + counts.get("rmdir", 0)
            if pair.local_plan is None:
                local_only, portable_only = portable_only, local_only
            differences = counts.get("update", 0) + counts.get("rename", 0)
            summary = ("仅嵌套仓库有变更" if plan and plan.has_changes and not counts else
                       f"电脑独有 {local_only} / 硬盘独有 {portable_only} / 不同 {differences}")
            tooltip = (f"对应路径：{pair.relative_path}\n电脑：{pair.local_path}\n"
                       f"移动硬盘：{pair.portable_path}\n{summary}\n"
                       "按内容与目录结构比较，不以数量或时间判定新旧。")
            usable = not pair.errors and not analysis.issues
            box = QTableWidgetItem()
            box.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable if usable else Qt.ItemFlag.NoItemFlags)
            box.setCheckState(Qt.CheckState.Checked if usable else Qt.CheckState.Unchecked)
            if not usable:
                self.excluded.add(pair.key)
            self.vault_table.setItem(row, 0, box)
            for column, value in ((1, pair.relative_path), (2, summary),
                                  (4, "待选来源" if usable else "无法处理")):
                item = QTableWidgetItem(value)
                item.setToolTip("\n".join(pair.errors) if pair.errors and column == 4 else tooltip)
                self.vault_table.setItem(row, column, item)
            selector = QComboBox()
            selector.addItem("暂不处理", "")
            if not pair.errors and not analysis.issues:
                for side, label in (("local", "电脑为源"), ("portable", "移动硬盘为源")):
                    selected = pair.plan_for(side)
                    if selected and selected.can_execute and selected.has_changes:
                        selector.addItem(label, side)
            selector.setToolTip("按此来源新增、覆盖和删除目标内容。取消勾选的子仓库会跳过。")
            self.source_selectors[pair.key] = selector
            self.vault_table.setCellWidget(row, 3, selector)
            selector.currentIndexChanged.connect(lambda _index, key=pair.key: self._choice_changed(key))
        summary = ("扫描不完整，本批无法执行。" if analysis.issues else
                   f"待查看 {len(analysis.pairs)} 个仓库；已隐藏 {analysis.identical_count} 个一致仓库。")
        self.summary_label.setText(
            f"{summary}{'完整校验' if analysis.deep else '快速扫描'}耗时 {analysis.duration_seconds:.1f} 秒。")
        issues = [*analysis.issues, *(error for pair in analysis.pairs for error in pair.errors)]
        issue_text = "\n".join(issues)
        self.issues_label.setText(issue_text)
        self.issues_label.setToolTip(issue_text)
        self.issues_label.setVisible(bool(issues))
        if analysis.issues:
            self.set_status("扫描不完整，本批无法执行。请查看明细后重新扫描。", "warning")
        elif issues:
            self.set_status("扫描存在问题；异常仓库不能执行，请查看明细。", "warning")
        else:
            self.set_status("点击仓库查看明细，为要执行的仓库选择来源。" if analysis.pairs else "两端对应仓库一致，无需更新。",
                            "success")
        self.message_logged.emit(self.summary_label.text())
        self.refresh_actions()

    def _choice_changed(self, key: str) -> None:
        side = self.source_selectors[key].currentData()
        if side:
            self.choices[key] = side
        else:
            self.choices.pop(key, None)
        self.confirm_checkbox.setChecked(False)
        if self.analysis:
            row = next(index for index, pair in enumerate(self.analysis.pairs) if pair.key == key)
            self._update_choice_labels()
            if row == self.detail_row:
                self._browse_row(row, 1)
            elif self.detail_row >= 0:
                self._refresh_preview()
        self.refresh_actions()

    def _browse_row(self, row, column):
        if not column or self.analysis is None:
            return
        self.detail_row = row
        self.details_panel.show()
        pair = self.analysis.pairs[row]
        side = self.choices.get(self._choice_owner(pair.key)) or ("local" if pair.local_plan else "portable")
        self.preview_tabs.setCurrentIndex(0 if side == "local" else 1)
        self._refresh_preview()

    def _close_details(self):
        self.detail_row = -1
        self.details_panel.hide()
        self.model.set_rows([])

    def _choice_owner(self, key):
        while key not in self.excluded:
            if key in self.choices:
                return key
            if key == ".":
                break
            key = key.rpartition("/")[0] or "."
        return None

    def _update_choice_labels(self):
        for row, pair in enumerate(self.analysis.pairs):
            if pair.errors or self.analysis.issues:
                continue
            side = self.choices.get(self._choice_owner(pair.key))
            if pair.key in self.excluded:
                status = "本轮跳过"
            elif pair.key in self.choices:
                status = "待执行"
            elif side:
                status = "随父仓库 · " + ("电脑为源" if side == "local" else "移动硬盘为源")
            else:
                status = "待选来源"
            self.vault_table.item(row, 4).setText(status)

    def _checked_changed(self, item):
        if item.column() != 0 or self.analysis is None:
            return
        key = self.analysis.pairs[item.row()].key
        if key not in self.source_selectors:  # The row is still being populated.
            return
        if item.checkState() == Qt.CheckState.Checked:
            self.excluded.discard(key)
            side = self.source_selectors[key].currentData()
            if side:
                self.choices[key] = side
        else:
            self.excluded.add(key)
            self.choices.pop(key, None)
        self._update_choice_labels()
        self.confirm_checkbox.setChecked(False)
        if self.detail_row >= 0:
            self._refresh_preview()
        self.refresh_actions()

    def _refresh_preview(self, *_: Any) -> None:
        row = self.detail_row
        if self.analysis is None or not 0 <= row < len(self.analysis.pairs):
            self.model.set_rows([])
            return
        pair = self.analysis.pairs[row]
        side = "local" if self.preview_tabs.currentIndex() == 0 else "portable"
        plan = pair.plan_for(side)
        source, target = ("电脑", "移动硬盘") if side == "local" else ("移动硬盘", "电脑")
        chosen = self.choices.get(self._choice_owner(pair.key))
        selection = "本轮已选" if chosen == side else "仅供查看，未选择此方案"
        self.preview_title.setText(f"{pair.relative_path} · {source} → {target} · {selection}")
        self.preview_title.setToolTip(f"电脑：{pair.local_path}\n移动硬盘：{pair.portable_path}")
        if plan:
            try:
                plan = exclude_nested(pair, plan, self.excluded)
            except SyncError as exc:
                self.model.set_rows([])
                self.preview_title.setText(str(exc))
                return
            self.model.set_context(plan.source, plan.target, source, target)
            self.model.set_rows(list(_own_changes(plan)))
        else:
            self.model.set_rows([])
            self.preview_title.setText(f"{pair.relative_path} · 此来源不可用（仓库缺失或存在扫描问题）")
        self.table.fit_columns()

    def _selected(self):
        if not self._paths_match() or self.analysis is None:
            raise SyncError("请先扫描当前路径。")
        return selected_plans(self.analysis, self.choices, excluded=self.excluded)

    def _start_execute(self) -> None:
        if self._task_active or self._global_busy or self._external_recovery_pending:
            return
        try:
            selected = self._selected()
        except SyncError as exc:
            self.set_status(str(exc), "warning")
            return
        if not self.confirm_checkbox.isChecked():
            return
        empty = [pair.relative_path for pair, plan in selected if plan.source_empty
                 and any(item.action in {"delete", "rmdir"} for item in plan.items)]
        if empty and QMessageBox.warning(
            self, "空来源将清空对应目标", "以下仓库的来源为空：\n" + "\n".join(empty)
            + "\n继续将清除预览中的目标内容，确认继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return
        analysis, choices, state = self.analysis, dict(self.choices), self.state_dir
        excluded = frozenset(self.excluded)
        self.confirm_checkbox.setChecked(False)
        self.start_task("execute", lambda cancel, progress: IncrementalEngine(state).execute(
            analysis, choices, excluded=excluded, allow_empty=bool(empty), cancel=cancel, progress=progress))
        if self._task_active:
            for pair, plan in selected:
                self.message_logged.emit(f"计划更新（尚未完成） {pair.relative_path}：{plan.source} → {plan.target}；"
                                         f"预计复制 {format_bytes(plan.bytes_to_copy)}。")

    def task_finished(self, status: str, payload: Any) -> None:
        kind = self._task_kind
        super().task_finished(status, payload)
        if kind == "scan" and status == "ok":
            self._accept_analysis(payload)
        elif kind == "execute":
            if status == "ok":
                self.last_result = payload
                outcomes = {outcome.key: outcome.result for outcome in payload.outcomes}
                completed = sum(item.status == "success" for item in outcomes.values())
                requested = len(self.choices)
                if self.analysis:
                    for row, pair in enumerate(self.analysis.pairs):
                        owner = self._choice_owner(pair.key)
                        if owner is None:
                            continue
                        result = outcomes.get(owner)
                        if owner != pair.key:
                            requested += 1
                            completed += bool(result and result.status == "success")
                        if result and owner != pair.key:
                            self.vault_table.item(row, 4).setText(
                                "随父仓库完成" if result.status == "success" else "父仓库未完整执行")
                            self.vault_table.item(row, 4).setToolTip("\n".join(result.errors))
                        elif result:
                            text = (f"{'完成' if result.status == 'success' else '未完成'} · "
                                    f"复制 {result.copied_files} / 删 {result.deleted_files + result.deleted_dirs}")
                            self.vault_table.item(row, 4).setText(text)
                            self.vault_table.item(row, 4).setToolTip(text + "\n" + "\n".join(result.errors))
                            self.message_logged.emit(f"{pair.relative_path}：{text}；实际复制 {format_bytes(result.copied_bytes)}。")
                        else:
                            self.vault_table.item(row, 4).setText("未执行")
                            self.vault_table.item(row, 4).setToolTip("\n".join(payload.errors))
                summary = (f"完成 {completed}/{requested} 个仓库；"
                           + ("请重新扫描核对。" if payload.status == "success"
                              else "执行前已停止，本批尚未写入任何仓库；请重新扫描。"
                              if not payload.outcomes
                              else "执行中已停止，可能已有部分修改；请重新扫描。"))
                if payload.errors:
                    summary += " " + " | ".join(payload.errors)
                self.set_status(summary if len(summary) <= 200 else summary[:200] + "…（完整诊断见悬停或操作日志）",
                                "success" if payload.status == "success" else "warning")
                self.status_label.setToolTip(summary)
                self.message_logged.emit(summary)
            else:
                self.set_status("任务已停止，可能已有部分修改；请重新扫描。 " + str(payload or ""), "error")
                self.message_logged.emit(self.status_label.text())
            # Keep the preview as an execution record, but revoke all write authority.
            self.choices.clear()
            self.confirm_checkbox.setChecked(False)
            for selector in self.source_selectors.values():
                selector.setEnabled(False)
            self.analysis = None
        self._task_kind = ""
        self.refresh_actions()

    def refresh_actions(self, *_: Any) -> None:
        if not hasattr(self, "execute_button"):
            return
        available = not self._task_active and not self._global_busy
        self.local_picker.set_controls_enabled(available)
        self.portable_picker.set_controls_enabled(available)
        self.analyze_button.setEnabled(available and bool(self.local_picker.value and self.portable_picker.value))
        self.deep_checkbox.setEnabled(available)
        self.vault_table.setEnabled(available and self.analysis is not None)
        for key, selector in self.source_selectors.items():
            selector.setEnabled(available and self.analysis is not None and selector.count() > 1 and key not in self.excluded)
        executable = False
        try:
            selected = self._selected()
            counts = [plan.counts for _, plan in selected]
            deleted = sum(count["delete"] + count["rmdir"] for count in counts)
            size = sum(plan.bytes_to_copy for _, plan in selected)
            vault_count = sum(self._choice_owner(pair.key) is not None for pair in self.analysis.pairs)
            self.selection_label.setText(f"已选 {vault_count} 个仓库 · 复制 {format_bytes(size)} · "
                                         f"从各自目标删除 {deleted} 项。")
            self.selection_label.setToolTip("\n".join(f"{pair.relative_path}：{plan.source} → {plan.target}"
                                                       for pair, plan in selected))
            executable = available and not self._external_recovery_pending
        except SyncError as exc:
            self.selection_label.setText(str(exc) if self.choices else "请为本轮要执行的仓库选择来源。")
        self.confirm_checkbox.setEnabled(executable)
        self.execute_button.setEnabled(executable and self.confirm_checkbox.isChecked())
        self.cancel_button.setVisible(self._task_active)
