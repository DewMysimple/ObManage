"""Repository overview and on-demand detail view shared by the preview workbenches."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QStackedWidget,
                               QStyledItemDelegate, QTableView, QVBoxLayout, QWidget)

from .common import format_bytes
from ..vault_scope import VaultScope, path_key


_ACTIONS = (("新增", ("add", "mkdir")), ("更新", ("update", "rename")),
            ("删除", ("delete", "rmdir")), ("打包", ("archive",)), ("目录", ("directory",)),
            ("跳过", ("skip",)), ("沿用记录", ("baseline",)), ("排除", ("exclude",)),
            ("待同步", ("defer",)), ("待复核", ("verify",)),
            ("异常", ("error",)))
WRITE_ACTIONS = {"add", "mkdir", "update", "rename", "delete", "rmdir"}


def daily_sync_option(enabled: bool) -> QCheckBox:
    option = QCheckBox("日常同步（推荐）")
    def label(checked):
        option.setText("日常同步（推荐）" if checked else "日常同步（当前为严格核验）")
    option.toggled.connect(label)
    option.setChecked(enabled)
    label(enabled)
    option.setToolTip("勾选日常同步可沿用有记录且持续跟踪的未变附件。笔记、变化项和缺少证据的文件仍会核实。"
                      "取消勾选即使用严格核验，读盘量可能增加。两页分别记住选择。"
                      "完整内容校验会重读两端，也能发现程序关闭期间改写后还原大小和时间的附件。")
    return option


@dataclass
class PreviewGroup:
    key: str
    name: str
    path: str
    rows: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    size: int = 0
    shared_directories: list = field(default_factory=list)
    deleted_dirs: int = 0

    def add(self, row, action, size=0):
        self.rows.append(row)
        self.counts[action] += 1
        self.size += size

    def summary(self, actions):
        parts = []
        for label, kinds in _ACTIONS:
            count = sum(self.counts[k] for k in kinds if actions is None or k in actions)
            if count:
                parts.append(f"{label} {count:,}")
        return " · ".join(parts) or "无变更"


def sync_groups(plan):
    layout = plan.vaults
    ancestors = VaultScope(layout, frozenset(layout.names)).required_parents
    groups = {key: PreviewGroup(key, layout.label(key, plan.source),
                                str(Path(plan.target) / layout.names.get(key, "")))
              for key in plan.group_keys()}
    scaffold_groups = {}
    if plan.selected_vaults is not None:
        for key in sorted(groups):
            parent = key.rpartition("/")[0]
            while parent and parent not in scaffold_groups:
                scaffold_groups[parent] = groups[key]
                parent = parent.rpartition("/")[0]
    for item in plan.items:
        group = groups.get(layout.owner(item.relative_path))
        if group is None and item.action == "mkdir":
            group = scaffold_groups.get(path_key(item.relative_path))
        if group is not None:
            group.add(item, item.action, item.size if item.action in ("add", "update") else 0)
            if item.action in ("mkdir", "rmdir", "rename") and path_key(item.relative_path) in ancestors:
                group.shared_directories.append(item)
    return groups


class VaultCheckDelegate(QStyledItemDelegate):
    """The whole narrow selection cell is a click target. Keep native keyboard handling."""

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            flags = index.flags()
            if (flags & Qt.ItemFlag.ItemIsUserCheckable and flags & Qt.ItemFlag.ItemIsEnabled
                    and option.rect.contains(event.position().toPoint())):
                role = Qt.ItemDataRole.CheckStateRole
                checked = Qt.CheckState(index.data(role)) == Qt.CheckState.Checked
                value = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
                return model.setData(index, value, role)
        return super().editorEvent(event, model, option, index)


class VaultGroupModel(QAbstractTableModel):
    selection_changed = Signal()
    headers = ("选择", "仓库", "变动", "待复制")

    def __init__(self, size_title, parent):
        super().__init__(parent)
        self.headers = (*self.headers[:3], size_title)
        self.groups = {}
        self.visible = []
        self.selected = set()
        self.actions = None
        self.editable = True

    def reset(self, groups, actions=None, *, initial=None):
        self.beginResetModel()
        self.groups = groups
        self.selected = set(groups) if initial is None else set(groups).intersection(initial)
        self.actions = actions
        self._filter()
        self.endResetModel()

    def set_actions(self, actions):
        self.beginResetModel()
        self.actions = actions
        self._filter()
        self.endResetModel()

    def _filter(self):
        self.visible = sorted((g for g in self.groups.values() if self.actions is None
                               or not self.actions.isdisjoint(g.counts)),
                              key=lambda g: (g.name.casefold(), g.path.casefold(), g.key))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 4

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        g = self.visible[index.row()]
        if role == Qt.ItemDataRole.CheckStateRole and index.column() == 0:
            return Qt.CheckState.Checked if g.key in self.selected else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.DisplayRole:
            return ("", g.name, g.summary(self.actions), format_bytes(g.size))[index.column()]
        if role == Qt.ItemDataRole.ToolTipRole:
            return g.path + "\n" + g.summary(None)

    def flags(self, index):
        flags = super().flags(index)
        if self.editable and index.isValid() and index.column() == 0:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if not self.editable or not index.isValid() or index.column() != 0 or role != Qt.ItemDataRole.CheckStateRole:
            return False
        key = self.visible[index.row()].key
        checked = Qt.CheckState(value) == Qt.CheckState.Checked
        if checked == (key in self.selected):
            return False
        if checked:
            self.selected.add(key)
        else:
            self.selected.remove(key)
        self.dataChanged.emit(index, index, [role])
        self.selection_changed.emit()
        return True


class VaultPreview(QWidget):
    selection_changed = Signal()

    def __init__(self, detail_table, show_rows, *, size_title="待复制"):
        super().__init__()
        self.show_rows = show_rows
        self.current_key = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        bar = QHBoxLayout()
        self.back = QPushButton("‹  仓库列表")
        self.back.setObjectName("TextButton")
        self.back.setStyleSheet("min-height: 24px;")
        self.back.clicked.connect(self.overview)
        bar.addWidget(self.back)
        self.caption = QLabel()
        self.caption.setObjectName("Muted")
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.caption, 1)
        layout.addLayout(bar)
        self.stack = QStackedWidget()
        self.table = QTableView()
        self.table.setAccessibleName("按仓库浏览与勾选")
        self.model = VaultGroupModel(size_title, self)
        self.table.setModel(self.model)
        self.table.setItemDelegateForColumn(0, VaultCheckDelegate(self.table))
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(38)
        for col in (1, 2):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 52), (3, 88)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(col, width)
        self.table.clicked.connect(self._clicked)
        self.table.activated.connect(self._clicked)
        self.stack.addWidget(self.table)
        self.stack.addWidget(detail_table)
        layout.addWidget(self.stack, 1)
        self.model.selection_changed.connect(self._changed)
        self.overview()

    @property
    def selection(self):
        return frozenset(self.model.selected)

    @property
    def partial_selection(self):
        return None if self.model.selected == self.model.groups.keys() else self.selection

    def set_groups(self, groups, *, initial=None):
        self.model.reset(groups, initial=initial)
        self.overview()

    def set_selection(self, keys):
        self.model.reset(self.model.groups, self.model.actions, initial=keys)
        self._changed()

    def set_actions(self, actions):
        self.model.set_actions(actions)
        if self.current_key is not None and not any(g.key == self.current_key for g in self.model.visible):
            self.overview()

    def _changed(self):
        self._caption()
        self.selection_changed.emit()

    def _caption(self):
        if self.current_key is None:
            self.caption.setText(f"已选 {len(self.model.selected)} / {len(self.model.groups)} · 点击仓库查看明细")
        else:
            group = self.model.groups[self.current_key]
            self.caption.setText(group.name)
            self.caption.setToolTip(group.path)

    def _clicked(self, index):
        if index.isValid() and index.column() != 0:
            self.open_group(self.model.visible[index.row()].key)

    def open_group(self, key):
        self.current_key = key
        self.show_rows(self.model.groups[key].rows)
        self.stack.setCurrentIndex(1)
        self.back.show()
        self._caption()

    def overview(self):
        self.current_key = None
        self.show_rows([])
        self.stack.setCurrentIndex(0)
        self.back.hide()
        self.caption.setToolTip("")
        self._caption()

    def can_sync(self, layout=None):
        counts, _ = self.totals(layout)
        return not counts["error"] and any(counts[a] for a in WRITE_ACTIONS | {"verify", "baseline"})

    def totals(self, layout=None):
        counts, size = Counter(), 0
        chosen = self.model.selected
        for key in chosen:
            group = self.model.groups[key]
            counts.update(group.counts)
            size += group.size
        if layout is not None and len(chosen) < len(self.model.groups):
            scope = VaultScope(layout, frozenset(chosen))
            for group in self.model.groups.values():
                for item in group.shared_directories:
                    counts[item.action] += int(scope.includes(item.relative_path, item.action)) - int(group.key in chosen)
        return counts, size
