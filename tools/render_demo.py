"""Render a real ObManage page with synthetic inputs, without scanning a vault."""
from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from obmanage.engine import SYNC_MODE_NO_VIDEO
from obmanage.models import PlanItem, SyncPlan
from obmanage.management.incremental import IncrementalAnalysis, VaultPair
from obmanage.management.deployment import FileChange
from obmanage.management.comsync import DatedVault
from obmanage.management.comsync_targets import DirectoryBinding, TargetCatalog
from obmanage.management.models import VaultCatalogResult, VaultInfo
from obmanage.management.running_vaults import RuntimeSnapshot
from obmanage.management.archive import ArchiveEntry, ArchivePlan
from obmanage.operation_log import LogEntry
from obmanage.pages.distribution import CatalogTaskResult, TargetScope
from obmanage.pages.vault_chooser import VaultSourceDialog
from obmanage.pages.registry import FEATURES
from obmanage.settings import AppSettings, SettingsStore
from obmanage.ui import MainWindow
from obmanage.vault_scope import VaultLayout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "images" / "main-window.png")
    parser.add_argument("--width", type=int, default=1320)
    parser.add_argument("--height", type=int, default=880)
    parser.add_argument("--maximized", action="store_true")
    parser.add_argument("--source-chooser", action="store_true", help="render the demo source chooser")
    parser.add_argument("--logs", action="store_true", help="render synthetic operation log filters")
    parser.add_argument(
        "--page", choices=[feature.key for feature in FEATURES], default="mirror",
        help="page to render (default: mirror)",
    )
    args = parser.parse_args()
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    with tempfile.TemporaryDirectory(prefix="obmanage-demo-") as temporary:
        settings = AppSettings()
        settings.set_endpoints(r"C:\Obsidian\仓库集合", r"H:\ObsidianVault\仓库集合", "to_local")
        SettingsStore(temporary).save(settings)
        window = MainWindow(Path(temporary))
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, not args.maximized)
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        window.resize(args.width, args.height)
        items = [
            PlanItem("add", "日记/2026-09-10.md", 4380, "目标中不存在"),
            PlanItem("add", "学习笔记/图像处理.md", 15280, "目标中不存在"),
            PlanItem("add", "附件/阅读摘要.pdf", 1820000, "目标中不存在"),
            PlanItem("mkdir", "项目/旅行计划", reason="目标中不存在"),
            PlanItem("add", "项目/旅行计划/行程.md", 6720, "目标中不存在"),
            PlanItem("update", "知识库/摄影/构图技巧.md", 19480, "内容不同，以源端为准"),
            PlanItem("update", ".obsidian/workspace.json", 8100, "内容不同，以源端为准"),
            PlanItem("delete", "收集箱/旧草稿.md", 2100, "来源中不存在"),
            PlanItem("delete", "附件/旧封面.png", 320000, "来源中不存在"),
            PlanItem("rmdir", "归档/空项目", reason="来源中不存在"),
            *[PlanItem("skip", f"归档/笔记{index:04d}.md", 4096, "两端与上次校验记录一致")
              for index in range(1250)],
            PlanItem("skip", "视频/旅行记录.mp4", 2_800_000_000, "两端与上次校验记录一致"),
        ]
        layout = VaultLayout(("工作笔记", "学习资料", "个人日记"))
        by_folder = {"日记": "个人日记", "视频": "个人日记", "收集箱": "个人日记",
                     "附件": "学习资料", "学习笔记": "学习资料", "知识库": "学习资料"}
        items = [replace(item, relative_path=by_folder.get(item.relative_path.split("/")[0], "工作笔记")
                         + "/" + item.relative_path) for item in items]
        if args.page == "mirror":
            window._accept_plan(SyncPlan(settings.source, settings.target, items, vaults=layout), scheduled=False)
        elif args.page == "incremental":
            page = window.pages["incremental"]
            local, portable = r"C:\Obsidian\仓库集合", r"H:\ObsidianVault\仓库集合"
            page.local_picker.set_value(local)
            page.portable_picker.set_value(portable)
            pairs = []
            for key, label in (("a", "工作/A仓库"), ("b", "学习/B仓库"), ("c", "资料/C仓库")):
                left, right = str(Path(local) / label), str(Path(portable) / label)
                forward = SyncPlan(left, right, [
                    PlanItem("add", "笔记/电脑新稿.md", 4380, "目标中不存在"),
                    PlanItem("update", "笔记/项目进度.md", 15280, "内容不同，以源端为准"),
                    PlanItem("delete", "归档/旧草稿.md", 2100, "源端已不存在"),
                ], context={"validated": True})
                backward = SyncPlan(right, left, [
                    PlanItem("add", "归档/旧草稿.md", 2100, "目标中不存在"),
                    PlanItem("update", "笔记/项目进度.md", 19480, "内容不同，以源端为准"),
                    PlanItem("delete", "笔记/电脑新稿.md", 4380, "源端已不存在"),
                ], context={"validated": True})
                pairs.append(VaultPair(key, label, left, right, forward, backward))
            page._accept_analysis(IncrementalAnalysis(local, portable, tuple(pairs), 6))
            for key, side in (("a", "portable"), ("b", "local")):
                selector = page.source_selectors[key]
                selector.setCurrentIndex(selector.findData(side))
            window._show_page(args.page, persist=False)
        elif args.page == "vault_backup":
            page = window.pages["vault_backup"]
            page.local_picker.set_value(r"C:\Obsidian\ObsidianTest")
            page.portable_picker.set_value(r"H:\ObsidianVault\完整仓库")
            page.set_direction("to_local")
            source, target = page._paths()
            backup_items = [
                item for item in items if not item.relative_path.casefold().endswith(".mp4")
            ]
            backup_items.extend((
                PlanItem("exclude", "个人日记/视频/旅行记录.mp4", 2_800_000_000,
                         "视频已排除；两端现有文件均保持原样，不比较内容"),
                PlanItem("exclude", "学习资料/视频/课程录像.mkv", 4_600_000_000,
                         "来源视频已排除，不会复制到目标"),
            ))
            page._accept_plan(SyncPlan(
                source,
                target,
                backup_items,
                mode=SYNC_MODE_NO_VIDEO,
                vaults=layout,
                excluded_source_files=2,
                excluded_source_bytes=7_400_000_000,
                excluded_target_files=1,
                excluded_target_bytes=2_800_000_000,
            ))
            window._show_page(args.page, persist=False)
        elif args.page == "comsync":
            page = window.pages[args.page]
            root = r"C:\Obsidian\仓库集合"
            source = str(Path(root) / "配置范本")
            page.root_picker.set_value(root)
            page.source_picker.set_value(source)
            names = ("配置范本", "工作笔记", "学习笔记", "读书笔记", "项目资料", "旅行记录", "新建知识库")
            vaults = tuple(DatedVault(str(Path(root) / name), name,
                created_ns=1790478000000000000 - max(0, 5 - i) * 86400000000000)
                for i, name in enumerate(names))
            catalog = VaultCatalogResult(vaults)
            # Model-only fixture. These bindings cannot pass a live filesystem precheck.
            root_binding = DirectoryBinding(root, root, ("dir", 0, 1), "demo")
            bindings = tuple(DirectoryBinding(vault.path, vault.path, ("dir", 0, i + 2), "demo")
                             for i, vault in enumerate(vaults))
            page._accept_catalog_task(CatalogTaskResult(page._target_catalog_version,
                TargetCatalog(root, root_binding, catalog, bindings), RuntimeSnapshot()))
            page.component_boxes["file"].setChecked(True)
            page.component_boxes["claude"].setChecked(True)
            page.component_boxes["claudian"].setChecked(True)
            page.target_scope_buttons.button(TargetScope.LATEST).click()
            row = next(i for i, vault in enumerate(page.target_model.rows) if vault == vaults[-1])
            page.target_model.setData(page.target_model.index(row, 0),
                Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
            # Presentation-only values: no executable engine plan or filesystem scan.
            targets = tuple(SimpleNamespace(
                target_root=vault.path, component_id="obsidian",
                target_path=str(Path(vault.path) / ".obsidian"),
                changes=(
                    FileChange("add", "snippets/reading.css", 2860, "新增样式"),
                    FileChange("update", "appearance.json", 480, "设置不同，以来源为准"),
                    FileChange("delete", "snippets/old-theme.css", 1200, "来源不存在"),
                    FileChange("skip", "hotkeys.json", 320, "内容一致"),
                ),
            ) for vault in page.target_model.checked_vaults())
            target = page.target_model.checked_vaults()[0]
            targets += tuple(SimpleNamespace(target_root=target.path, component_id=component,
                target_path=str(Path(target.path) / path), changes=changes)
                for component, path, changes in (
                    ("claude", ".claude", (FileChange("add", "rules.md", 450, "新增规则"),)),
                    ("claudian", ".claudian", (FileChange("add", "settings.json", 320, "新增配置"),)),
                    ("templater", "File/Templater", (FileChange("add", "日记.md", 820, "新增模板"),)),
                    ("file_note", "File/Note", (FileChange("add", "", 0, "仅创建空目录", kind="dir"),)),
                    ("file_attachment", "File/Attachment", (FileChange("add", "", 0, "仅创建空目录", kind="dir"),)),
                ))
            page._accept_plan(SimpleNamespace(targets=targets, needs_deploy=True))
            page.refresh_actions()
            window._show_page(args.page, persist=False)
            if args.source_chooser:
                chooser = VaultSourceDialog(catalog, page)
                chooser.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                chooser.show()
        elif args.page == "archive":
            page = window.pages[args.page]
            page.source_picker.set_value(r"C:\Obsidian\仓库集合")
            page.destination_mode.setCurrentIndex(1)
            page.output_edit.setText(r"H:\BaiduSyncdisk\仓库归档")
            page.launch_baidu.setChecked(True)
            page.client_edit.setText(r"C:\Apps\BaiduNetdisk\BaiduNetdisk.exe")
            page.exclude_videos.setChecked(True)
            page.level.setValue(6)
            rows = tuple(ArchiveEntry(path, {"kind": kind, "size": size}, reason) for path, kind, size, reason in (
                (".obsidian", "dir", 0, ""), (".obsidian/app.json", "file", 2860, ""),
                ("笔记/项目记录.md", "file", 16840, ""), ("笔记/读书摘要.md", "file", 8210, ""),
                ("附件/阅读资料.pdf", "file", 1820000, ""), ("附件/封面.png", "file", 480000, ""),
                ("归档/空目录", "dir", 0, ""), ("视频/课程.mp4", "file", 2800000000, "视频"),
            ))
            rows = tuple(replace(entry, path=f"{name}/{entry.path}") for name in layout.roots for entry in rows)
            page.task_finished("ok", ArchivePlan(page.source_picker.value,
                r"H:\BaiduSyncdisk\仓库归档\仓库集合_20261129_180000.zip", 6, True, rows, {}, {}, "", "", layout))
            window._show_page(args.page, persist=False)
        else:
            window._show_page(args.page, persist=False)
        # Only presentation is exercised: no analyze/execute worker is started.
        if args.maximized:
            # The first Windows show may honor the launcher's STARTUPINFO;
            # request maximization after the native window has been created.
            window.show()
            app.processEvents()
            window.showMaximized()
        else:
            window.show()
        for _ in range(15):
            app.processEvents()
            time.sleep(.01)
        assert not window.busy and window._worker_confirmation_dialog is None
        args.output.parent.mkdir(parents=True, exist_ok=True)
        capture = chooser if args.source_chooser and args.page == "comsync" else window
        if args.logs:
            window.show_logs()
            dialog = window._log_dialog
            dialog.set_entries([
                LogEntry("2026-09-27 14:30:00", "任务开始。", "archive", "打包", "a10001"),
                LogEntry("2026-09-27 14:30:18", r"打包完成并校验通过：H:\归档\知识仓库.zip；428 个文件，18.6 MB。", "archive", "打包", "a10001", "success"),
                LogEntry("2026-09-27 15:10:00", "任务开始。", "mirror", "分析差异", "b10002"),
                LogEntry("2026-09-27 15:10:06", "新增 12 项，更新 3 项，删除 0 项。", "mirror", "分析差异", "b10002", "success"),
                LogEntry("2026-09-27 16:05:00", "任务开始。", "archive", "打包", "c10003"),
                LogEntry("2026-09-27 16:05:08", "来源清单已改变，请重新预览。压缩包未发布。", "archive", "打包", "c10003", "error"),
            ])
            dialog.feature.setCurrentIndex(dialog.feature.findData("archive"))
            dialog.resize(min(args.width, 980), min(args.height, 640))
            for _ in range(5):
                app.processEvents()
            capture = dialog
        assert capture.grab().save(str(args.output)), "Could not save demo screenshot"
        table = (
            window.vault_preview.table
            if args.page == "mirror"
            else window.pages[args.page].vault_table if args.page == "incremental"
            else window.pages[args.page].vault_preview.table
            if args.page in {"vault_backup", "comsync", "archive"}
            else None
        )
        details = (
            f" viewport={table.viewport().width()} columns={table.horizontalHeader().length()} "
            f"horizontal_scroll={table.horizontalScrollBar().maximum()}"
            if table is not None else ""
        )
        print(f"page={args.page} window={window.width()}x{window.height()}{details}")
        window._timer.stop()
        window._save_timer.stop()
        window.tray.hide()
        window.close()


if __name__ == "__main__":
    main()
