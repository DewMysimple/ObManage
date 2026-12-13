from __future__ import annotations

import os
import json
import time
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QPlainTextEdit, QPushButton

from obmanage.management.deployment import (
    BackupMaintenanceResult,
    DeploymentComponent,
    DeploymentEngine,
    DeploymentRequest,
    DeploymentSelection,
    DeploymentTarget,
)
from obmanage.management.trash import TrashCleanupEngine
from obmanage.models import PlanItem, SyncCancelled, SyncPlan
from obmanage.paths import canonical
from obmanage.pages.backup import VaultBackupPage
from obmanage.pages.create_vault import CreateVaultPage
from obmanage.pages.incremental import IncrementalPage
from obmanage.management import comsync_workflow
from obmanage.pages.distribution import ComSyncPage
from obmanage.pages.registry import FEATURES
from obmanage.pages.statistics import StatisticsPage
from obmanage.pages.trash_cleanup import TrashCleanupPage
from obmanage.pages import transactions as transactions_page
from obmanage.settings import SettingsStore
from obmanage.ui import MainWindow
from obmanage.pages.common import PathPicker
from obmanage.pages.vault_selection import VaultSelection
from obmanage.management.models import VaultCatalogResult, VaultInfo


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    yield app


def wait_until(app, condition, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    assert condition()


def dispose(app, window):
    if window.busy:
        window.cancel_operation()
        wait_until(app, lambda: not window.busy)
    window._timer.stop()
    window._save_timer.stop()
    window.tray.hide()
    window.hide()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def wait_clear(app, window):
    page = window.pages["transactions"]
    wait_until(app, lambda: not window.busy and not page._clear_confirm_timer.isActive()
               and page._clear_preview is None)


def test_deployment_backup_retention_persists_before_idle_maintenance(application, tmp_path, monkeypatch):
    calls = []

    def maintain(state_dir, retention_days, _cancel, _progress):
        calls.append((state_dir, retention_days))
        return SimpleNamespace(moved=0, removed=0, errors=())

    monkeypatch.setattr(transactions_page, "maintain_transaction_backups", maintain)
    state = tmp_path / "state"
    window = MainWindow(state)
    page = window.pages["transactions"]
    monkeypatch.setattr(page, "has_deployment_records", lambda: True)
    try:
        assert page.backup_directory.text() == str(state / "backups")
        assert page.backup_directory.isReadOnly()
        assert page.backup_retention_spin.value() == 0
        assert not page.backup_retention_apply.isEnabled()
        window._timer_tick()
        assert window.busy
        wait_until(application, lambda: not window.busy)
        assert calls == [(state, None)]

        page.backup_retention_spin.setValue(7)
        assert page.backup_retention_days is None
        assert page.backup_retention_apply.isEnabled()
        page.backup_retention_apply.click()
        assert SettingsStore(state).load_document().features["transactions"]["backup_retention_days"] == 7

        release = Event()

        def foreground_task(_cancel, _progress):
            release.wait(2)
            raise SyncCancelled("finished the foreground test task")

        window.pages["statistics"].start_task("statistics", foreground_task)
        try:
            active = window._feature_worker
            assert active is not None
            assert not page.backup_retention_apply.isEnabled()
            window._timer_tick()
            assert window._feature_worker is active
            assert calls == [(state, None)]
        finally:
            release.set()
        wait_until(application, lambda: not window.busy)
        window._timer_tick()
        wait_until(application, lambda: not window.busy)
        assert calls == [(state, None), (state, 7)]
    finally:
        dispose(application, window)

    restarted = MainWindow(state)
    try:
        page = restarted.pages["transactions"]
        assert page.backup_retention_spin.value() == 7
        page.backup_retention_spin.setValue(0)
        page.backup_retention_apply.click()
        assert SettingsStore(state).load_document().features["transactions"]["backup_retention_days"] is None
    finally:
        dispose(application, restarted)


def test_failed_backup_retention_save_does_not_enable_pruning(application, tmp_path, monkeypatch):
    def save_failed(_):
        raise OSError("cannot persist setting")

    window = MainWindow(tmp_path / "state")
    monkeypatch.setattr(window.store, "save_document", save_failed)
    page = window.pages["transactions"]
    try:
        page.backup_retention_spin.setValue(1)
        page.backup_retention_apply.click()
        assert page.backup_retention_days is None
        assert window.settings_document.features["transactions"]["backup_retention_days"] is None
        assert page.backup_retention_apply.isEnabled()
        assert "保存失败" in page.status_label.text()
    finally:
        dispose(application, window)


def test_startup_migrates_authenticated_legacy_deployment_with_retention_off(
        application, tmp_path, monkeypatch):
    source, target, state = (tmp_path / name for name in ("source", "vault", "state"))
    for root, content in ((source, b"new config"), (target, b"original config")):
        (root / ".obsidian").mkdir(parents=True)
        (root / ".obsidian/config.json").write_bytes(content)
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
    with monkeypatch.context() as legacy:
        legacy.setattr(DeploymentEngine, "_archive_batch_locked", lambda *_: BackupMaintenanceResult())
        assert engine.execute(plan).success
    record = engine.get_batch(plan.batch_id).targets[0]
    local_backup = target / os.path.basename(record.backup_path)
    managed_backup = state / "backups" / local_backup.name
    assert (local_backup / "config.json").read_bytes() == b"original config"
    assert not managed_backup.exists()

    window = MainWindow(state)
    try:
        assert window.pages["transactions"].backup_retention_days is None
        window._timer.setInterval(20)
        wait_until(application, lambda: not window.busy and not local_backup.exists())
        assert (managed_backup / "config.json").read_bytes() == b"original config"
        assert (target / ".obsidian/config.json").read_bytes() == b"new config"
        assert engine.inspect_recovery(plan.batch_id).can_rollback
        assert window._recovery_page_keys() == ("comsync",)
    finally:
        dispose(application, window)


def test_shell_registers_nine_pages_with_mirror_first(application, tmp_path):
    window = MainWindow(tmp_path / "state")
    try:
        assert tuple(window.pages) == tuple(feature.key for feature in FEATURES)
        assert tuple(window.pages)[0] == "mirror"
        assert len(window.pages) == 9
        assert window.page_stack.currentWidget() is window.mirror_page
        assert window.navigation_buttons["mirror"].isChecked()
        assert "仓库镜像" in window.windowTitle()
        assert isinstance(window.pages["vault_backup"], VaultBackupPage)
        assert isinstance(window.pages["incremental"], IncrementalPage)
        assert isinstance(window.pages["statistics"], StatisticsPage)
        assert isinstance(window.pages["comsync"], ComSyncPage)
        assert isinstance(window.pages["create_vault"], CreateVaultPage)
        assert isinstance(window.pages["trash_cleanup"], TrashCleanupPage)
        assert "页面正在初始化…" not in {label.text() for label in window.findChildren(QLabel)}
    finally:
        dispose(application, window)


def test_new_vault_from_live_preset_needs_only_a_name_and_one_click(application, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    collection, source, state = [tmp_path / n for n in ("collection", "template", "state")]
    (source / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/app.json").write_bytes(b'{"theme":"custom"}')
    (source / "欢迎.md").write_bytes(b"original")
    window = MainWindow(state)
    window.show()
    try:
        preset, page = window.pages["comsync"], window.pages["create_vault"]
        preset.root_picker.set_value(str(collection))
        preset.source_picker.set_value(str(source))
        window.navigation_buttons["create_vault"].click()
        assert page.source_edit.text() == str(source) and ".obsidian" in page.component_label.text()
        assert page.root_edit.text() == str(collection)
        assert not page.open_after.isChecked()
        assert not page.create_button.isEnabled()
        page.name_edit.setText("资料库")
        assert page.destination_edit.text() == str(collection / "资料库")
        page.create_button.click()
        worker = window._feature_worker
        assert worker is not None and worker.confirmation_exchange is None
        assert not page.create_button.isEnabled()
        wait_until(application, lambda: not window.busy)
        assert "已新建" in page.status_label.text()
        assert "已登记" in page.status_label.text()
        assert not page.name_edit.text()
        assert (collection / "资料库/.obsidian/app.json").read_bytes() == b'{"theme":"custom"}'
        assert (source / "欢迎.md").exists() and not (collection / "资料库/欢迎.md").exists()
        assert any(entry.feature == page.page_key and entry.level == "success" for entry in window._log_entries)
        page.name_edit.setText("资料库")
        QTest.keyClick(page.name_edit, Qt.Key.Key_Return)
        wait_until(application, lambda: not window.busy)
        assert "同名" in page.status_label.text()
        assert page.name_edit.text() == "资料库"
        page.edit_preset.click()
        assert window._current_page_key == "comsync"
    finally:
        dispose(application, window)


def test_new_vault_folder_chooser_and_saved_location(application, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    from obmanage.management import obsidian_profile
    opened = []
    monkeypatch.setattr(obsidian_profile, "_open_uri", opened.append)
    state, root = tmp_path / "state", tmp_path / "collection"
    group = root / "group"
    group.mkdir(parents=True)
    window = MainWindow(state)
    try:
        page = window.pages["create_vault"]
        window._show_page("create_vault")
        def choose(path, button):
            monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(path))
            button.click()
        choose(root, page.browse_root)
        choose(group, page.browse_subfolder)
        assert page.subfolder_edit.text() == "group"
        choose(tmp_path, page.browse_subfolder)
        assert page.subfolder_edit.text() == "group" and "以内" in page.status_label.text()
        page.name_edit.setText("one")
        page.name_edit.returnPressed.emit()
        wait_until(application, lambda: not window.busy)
        assert (group / "one/.obsidian/app.json").is_file()
        assert not opened
        page.subfolder_edit.setText("new/team")
        page.name_edit.setText("two")
        page.open_after.setChecked(True)
        assert window._persist()
        page.create_button.click()
        assert not page.open_after.isEnabled()
        wait_until(application, lambda: not window.busy)
        assert (root / "new/team/two/File/Note").is_dir()
        registrations = json.loads((tmp_path / "roaming/obsidian/obsidian.json").read_bytes())["vaults"]
        new_id, = (key for key, value in registrations.items() if value["path"] == str(root / "new/team/two"))
        assert opened == ["obsidian://open?vault=" + new_id]
    finally:
        dispose(application, window)
    reopened = MainWindow(state)
    try:
        page = reopened.pages["create_vault"]
        assert page.root_edit.text() == str(root) and page.subfolder_edit.text() == "new/team"
        assert not page.name_edit.text()
        assert page.open_after.isChecked()
        page.open_after.setChecked(False)
        assert reopened._persist()
        page.reset_root.click()
        assert not page.subfolder_edit.text() and page.root_edit.text() == reopened.pages["comsync"].root_picker.value
        page.name_edit.setText("three")
        page.set_external_recovery_pending(True)
        assert not page.create_button.isEnabled()
        page.start_creation()
        assert not reopened.busy
    finally:
        dispose(application, reopened)


def test_all_path_selectors_share_three_choices_and_runtime_uses_single_task_slot(application, tmp_path, monkeypatch):
    from obmanage.pages import vault_selection
    vault = tmp_path / "Live"
    (vault / ".obsidian").mkdir(parents=True)
    entered, release = Event(), Event()
    def runtime(_config, *, cancel):
        entered.set()
        while not release.wait(.01):
            if cancel.is_set():
                raise SyncCancelled()
        return VaultCatalogResult((VaultInfo(str(vault), "Live"),))
    monkeypatch.setattr(vault_selection, "read_running_vaults", runtime)
    window = MainWindow(tmp_path / "state")
    try:
        for page in window.pages.values():
            for picker in page.findChildren(PathPicker):
                assert picker.vault_list.text() == "仓库列表"
                assert picker.running_vault.text() == "当前运行"
                assert picker.browse.text() == "浏览…"
        page = window.pages["comsync"]
        window._show_page("comsync", persist=False)
        root_before = page.root_picker.value
        assert page.root_picker.edit.isReadOnly()
        page.source_picker.running_vault.click()
        wait_until(application, entered.is_set)
        assert window.busy
        assert isinstance(window._feature_page, VaultSelection)
        assert window._feature_page.task_cancellable()
        assert not window.analyze_button.isEnabled()
        assert not window.local_selection.buttons[0].isEnabled()
        assert not page.source_picker.browse.isEnabled()
        release.set()
        wait_until(application, lambda: not window.busy)
        assert page.source_picker.value == str(vault)
        assert page.root_picker.value == root_before
        assert page.catalog is None
        assert page.source_picker.vault_list.isEnabled()
        # Mirror uses the same adapter and ordinary input invalidation.
        window.plan = SyncPlan("old", "target", [PlanItem("add", "x")])
        window.local_selection.start(True)
        wait_until(application, lambda: not window.busy)
        assert window.local_edit.text() == str(vault)
        assert window.plan is None
    finally:
        release.set()
        dispose(application, window)


@pytest.fixture
def picker_catalog(application, tmp_path):
    root = (tmp_path / "collection").resolve()
    vault = root / "Pick Me"
    (vault / ".obsidian").mkdir(parents=True)
    config = tmp_path / "obsidian.json"
    config.write_text(json.dumps({"vaults": {}}), encoding="utf-8")
    window = MainWindow(tmp_path / "state")
    window.local_edit.setText(str(root))
    first = window.local_selection
    stats = window.pages["statistics"].root_picker
    stats.set_value(str(root))
    second = stats.selection
    first.config_path = second.config_path = config
    try:
        first.start()
        assert first.dialog is None
        wait_until(application, lambda: not window.busy)
        assert "已实时确认" in first.dialog.freshness.text()
        assert first.dialog.model.rowCount() == 1
        first.dialog.reject()
        window._show_page("statistics", persist=False)
        yield window, stats, first, second, root, vault, config
    finally:
        dispose(application, window)


def hold_picker_refresh(monkeypatch, failure=None):
    from obmanage.pages import vault_selection

    original = vault_selection.discover_vaults
    entered, release = Event(), Event()

    def blocked(*args, **kwargs):
        if kwargs.get("recursive", True):
            entered.set()
            while not release.wait(0.005):
                if kwargs["cancel"].is_set():
                    raise SyncCancelled()
            if failure is not None:
                raise failure
        return original(*args, **kwargs)

    monkeypatch.setattr(vault_selection, "discover_vaults", blocked)
    return entered, release


def test_history_click_waits_for_real_refresh_and_uses_the_shared_slot(
        application, picker_catalog, monkeypatch):
    window, stats, _first, selection, root, vault, _config = picker_catalog
    entered, release = hold_picker_refresh(monkeypatch)
    catalogs = []
    selection.catalog_ready.connect(catalogs.append)
    try:
        selection.start()
        wait_until(application, entered.is_set)
        assert window.busy and not window.analyze_button.isEnabled()
        dialog = selection.dialog
        assert "上次扫描结果" in dialog.freshness.text() and dialog.isVisible()
        assert dialog.proxy.index(0, 1).data() == canonical(vault)
        dialog.search.setText("Pick")
        dialog.table.selectRow(0)
        dialog.choose_button.click()
        assert dialog.isVisible() and not dialog.choose_button.isEnabled()
        assert stats.value == str(root) and not catalogs
        release.set()
        wait_until(application, lambda: not window.busy)
        assert stats.value == canonical(vault)
        assert len(catalogs) == 1 and not dialog.isVisible()
    finally:
        release.set()


def test_replaced_cached_marker_invalidates_existing_mirror_preview(application, picker_catalog):
    window, _stats, selection, _second, root, vault, _config = picker_catalog
    window._show_page("mirror", persist=False)
    window.plan = SyncPlan(str(root), str(root.with_name("other")), [PlanItem("add", "a.md")])
    (vault / ".obsidian").rename(vault / "moved-marker")
    (vault / ".obsidian").mkdir()
    selection.start()
    wait_until(application, lambda: not window.busy)
    assert window.local_edit.text() == str(root)
    assert window.plan is None


@pytest.mark.parametrize("change", ("root", "vault", "marker", "registry", "removed", "junction"))
def test_replaced_identity_cannot_accept_a_pending_history_choice(
        application, picker_catalog, monkeypatch, change):
    from test_benchmark_scanning import link_directory

    window, stats, _first, selection, root, vault, config = picker_catalog
    entered, release = hold_picker_refresh(monkeypatch)
    try:
        selection.start()
        wait_until(application, entered.is_set)
        dialog = selection.dialog
        dialog.table.selectRow(0)
        dialog.choose_button.click()
        if change == "marker":
            (vault / ".obsidian").rename(vault / "old-marker")
            (vault / ".obsidian").mkdir()
        elif change == "registry":
            config.write_text(json.dumps({"vaults": {"added": {"path": str(vault)}}}),
                              encoding="utf-8")
        elif change == "root":
            other = root.with_name("moved-root")
            root.rename(other)
            root.mkdir()
            (other / vault.name).rename(vault)
        else:
            moved = root.with_name("moved-vault")
            vault.rename(moved)
            if change == "vault":
                (vault / ".obsidian").mkdir(parents=True)
            elif change == "junction":
                link_directory(vault, moved)
        release.set()
        wait_until(application, lambda: not window.busy)
        assert stats.value == str(root)
        assert dialog.isVisible() and not dialog.choose_button.isEnabled()
        assert "重新选择" in dialog.freshness.text()
    finally:
        release.set()


@pytest.mark.parametrize("reason", ("exception", "cancel", "leave", "incomplete"))
def test_failed_refresh_cannot_replace_last_complete_display(
        application, picker_catalog, monkeypatch, reason):
    window, stats, _first, selection, root, vault, _config = picker_catalog
    entered, release = hold_picker_refresh(monkeypatch, OSError("injected") if reason == "exception" else None)
    try:
        selection.start()
        wait_until(application, entered.is_set)
        dialog = selection.dialog
        display = selection.cache.get(selection._query)
        if reason == "cancel":
            window.cancel_operation()
        elif reason == "leave":
            window._show_page("mirror", persist=False)
        elif reason == "incomplete":
            (vault / ".obsidian").rename(vault / "old")
            (vault / ".obsidian").write_text("invalid", encoding="utf-8")
        release.set()
        wait_until(application, lambda: not window.busy)
        assert selection.cache.get(selection._query) is display
        assert stats.value == str(root)
        if reason == "leave":
            assert selection.dialog is None
        else:
            assert "已实时确认" not in dialog.freshness.text()
            assert not dialog.choose_button.isEnabled()
    finally:
        release.set()


@pytest.mark.parametrize("scope_change", ("root", "registry_source", "transform", "running", "writer", "recovery"))
def test_history_is_scoped_and_dropped_after_writes_or_recovery_changes(
        application, picker_catalog, monkeypatch, scope_change):
    window, stats, first, selection, root, _vault, config = picker_catalog
    if scope_change == "root":
        other = root.with_name("different")
        other.mkdir()
        stats.set_value(str(other))
    elif scope_change == "registry_source":
        selection.config_path = config.with_name("other.json")
        selection.config_path.write_bytes(config.read_bytes())
    elif scope_change == "transform":
        selection.catalog_transform = lambda catalog, cancel: catalog
    elif scope_change == "writer":
        page = window.pages["vault_backup"]
        page.start_task("execute", lambda *_: (_ for _ in ()).throw(OSError("injected write failure")))
        wait_until(application, lambda: not window.busy)
        assert first.cache.get(first._query) is None
    elif scope_change == "recovery":
        def unreadable(*_):
            raise OSError("injected journal failure")

        monkeypatch.setattr(DeploymentEngine, "list_batches", unreadable)
        window.pages["transactions"].refresh_records()
        assert first.cache.get(first._query) is None
    if scope_change == "running":
        from obmanage.pages import vault_selection

        monkeypatch.setattr(vault_selection, "read_running_vaults",
                            lambda *_args, **_kwargs: VaultCatalogResult())
    selection.start(scope_change == "running")
    assert selection.dialog is None
    wait_until(application, lambda: not window.busy)


def test_leaving_mirror_cancels_final_confirmation_and_persists_page(application, tmp_path):
    state_dir = tmp_path / "state"
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "note.md").write_bytes(b"new")
    window = MainWindow(state_dir)
    try:
        window.local_edit.setText(str(source))
        window.portable_combo.setCurrentText(str(target))
        window.set_direction("to_portable")
        window.start_sync()
        wait_until(application, lambda: window._worker_confirmation_dialog is not None)
        window._show_page("statistics")

        wait_until(application, lambda: not window.busy)
        assert window._worker_confirmation_dialog is None
        assert not (target / "note.md").exists()
        assert window.page_stack.currentWidget() is window.page_containers["statistics"]
        window._persist()
        assert SettingsStore(state_dir).load_document().selected_page == "statistics"
    finally:
        dispose(application, window)


def test_feature_worker_owns_global_slot_and_cancels_without_residual_thread(application, tmp_path):
    window = MainWindow(tmp_path / "state")
    page = window.pages["statistics"]
    try:
        def operation(cancel, progress):
            if cancel.wait(5):
                raise SyncCancelled("cancelled")
            raise RuntimeError("cancel was not delivered")

        page.start_task("probe", operation)
        assert window.busy
        assert not window.analyze_button.isEnabled()
        window._show_page("comsync")
        assert not window.nav_cancel_button.isHidden()
        window.scheduler.next_run = datetime.now() - timedelta(seconds=1)
        window._timer_tick()
        assert window.busy
        assert window.scheduler.next_run > datetime.now()

        window.cancel_operation()
        wait_until(application, lambda: not window.busy)

        assert window._feature_worker is None
        assert not page._task_active
        assert window.analyze_button.isEnabled()
        assert window.nav_cancel_button.isHidden()
    finally:
        dispose(application, window)


def test_statistics_page_runs_read_only_service_and_reports_totals(application, tmp_path):
    root = tmp_path / "仓库集合"
    vault = root / "课程笔记"
    (vault / ".obsidian").mkdir(parents=True)
    note = vault / "第一课.md"
    note.write_text("你好\nObManage", encoding="utf-8")
    video = vault / "演示.mp4"
    video.write_bytes(b"video-data")
    reference_vault = root / "参考资料"
    (reference_vault / ".obsidian").mkdir(parents=True)
    reference = reference_vault / "规范.pdf"
    reference.write_bytes(b"pdf-data")
    before = {
        str(path.relative_to(root)): (path.is_dir(), path.read_bytes() if path.is_file() else b"")
        for path in root.rglob("*")
    }
    window = MainWindow(tmp_path / "state")
    page = window.pages["statistics"]
    try:
        window._show_page("statistics")
        page.root_picker.set_value(str(root))
        page.count_characters.setChecked(True)
        page.include_trash.setChecked(False)
        page._start_scan()
        wait_until(application, lambda: not window.busy)

        assert page.model.rowCount() == 2
        assert page.summary_values["vaults"].text() == "2"
        assert page.summary_values["files"].text() == "3"
        assert page.summary_values["size"].text() == (
            f"{note.stat().st_size + video.stat().st_size + reference.stat().st_size} B"
        )
        assert page.summary_values["notes"].text() == "1"
        assert page.summary_values["characters"].text() == str(
            len(note.read_bytes().decode("utf-8"))
        )
        type_rows = {item.label: item for item in page.type_model.rows}
        assert set(type_rows) == {"Markdown", "视频", "PDF"}
        assert type_rows["视频"].files == 1
        assert type_rows["视频"].total_bytes == video.stat().st_size
        source_row = next(
            index for index, item in enumerate(page.model.rows)
            if item.vault_path == str(vault)
        )
        proxy_index = page.proxy.mapFromSource(page.model.index(source_row, 0))
        page.table.selectRow(proxy_index.row())
        application.processEvents()
        assert "课程笔记" in page.type_scope_label.text()
        assert {item.label for item in page.type_model.rows} == {"Markdown", "视频"}
        page.show_all_types_button.click()
        application.processEvents()
        assert page.type_scope_label.text() == "全部仓库"
        assert set(item.label for item in page.type_model.rows) == {"Markdown", "视频", "PDF"}
        assert "统计完成" in page.status_label.text()
        after = {
            str(path.relative_to(root)): (path.is_dir(), path.read_bytes() if path.is_file() else b"")
            for path in root.rglob("*")
        }
        assert after == before
    finally:
        dispose(application, window)


def test_direct_trash_cleanup_creates_no_recovery_gate(application, tmp_path):
    state = tmp_path / "state"
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir()
    (vault / ".trash" / "remove.md").write_text("remove", encoding="utf-8")
    engine = TrashCleanupEngine(state)
    trash_plan = engine.analyze((vault,))
    cleared = engine.execute(trash_plan, (vault,))
    assert cleared.status == "success"
    assert cleared.operation_id is None
    assert not (state / "trash_backups").exists()
    assert not (state / "trash_journal").exists()

    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    window = MainWindow(state)
    try:
        window.local_edit.setText(str(source))
        window.portable_combo.setCurrentText(str(target))
        window.set_direction("to_portable")

        assert window.sync_button.isEnabled()
        assert not window.pages["trash_cleanup"].has_pending_recovery()
        for key in ("vault_backup", "comsync"):
            assert not window.pages[key]._external_recovery_pending
    finally:
        dispose(application, window)


def test_legacy_trash_quarantine_still_blocks_writes_until_finalized(
    application, tmp_path, seed_legacy_quarantine
):
    state = tmp_path / "state"
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir()
    (vault / ".trash" / "recover.md").write_text("recover", encoding="utf-8")
    operation_id, _ = seed_legacy_quarantine(state, vault)
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    window = MainWindow(state)
    try:
        window.local_edit.setText(str(source))
        window.portable_combo.setCurrentText(str(target))
        window.set_direction("to_portable")

        assert window._recovery_page_keys() == ("trash_cleanup",)
        assert not any(button.text() == "待恢复事务" for button in window.findChildren(QPushButton))
        assert not window.sync_button.isEnabled()
        assert window.pages["trash_cleanup"].has_pending_recovery()
        assert window.pages["vault_backup"]._external_recovery_pending
        for key in ("comsync",):
            assert window.pages[key]._external_recovery_pending
        window.start_sync()
        assert not window.busy

        window.scheduler.next_run = datetime.now() - timedelta(seconds=1)
        window._timer_tick()
        assert not window.busy
        assert window.scheduler.next_run > datetime.now()
        assert any("待恢复事务" in line and "跳过" in line for line in window._log_lines)
        window.navigation_buttons["transactions"].click()
        assert window._current_page_key == "transactions"

        finalized = TrashCleanupEngine(state).finalize(operation_id)
        assert finalized.status == "success"
        window.pages["trash_cleanup"]._reload_operations()
        window._refresh_actions()
        assert window._recovery_page_keys() == ()
        window._show_page("mirror")
        assert window.sync_button.isEnabled()
    finally:
        dispose(application, window)


def test_mirror_rechecks_recovery_gate_after_final_confirmation(
    application, tmp_path, seed_legacy_quarantine,
):
    state, source, target, other = (tmp_path / name for name in ("state", "source", "target", "other"))
    source.mkdir()
    target.mkdir()
    (source / "note.md").write_bytes(b"new")
    (other / ".obsidian").mkdir(parents=True)
    (other / ".trash").mkdir()
    (other / ".trash/recover.md").write_bytes(b"restore later")
    window = MainWindow(state)
    try:
        window.local_edit.setText(str(source))
        window.portable_combo.setCurrentText(str(target))
        window.set_direction("to_portable")
        window.start_sync()
        wait_until(application, lambda: window._worker_confirmation_dialog is not None)
        seed_legacy_quarantine(state, other)
        window._worker_confirmation_dialog.accept()
        wait_until(application, lambda: not window.busy)
        assert not (target / "note.md").exists()
        assert "待处理旧版回收站批次" in window.current_file.text()
        assert not window.sync_button.isEnabled()
    finally:
        dispose(application, window)


def test_unreadable_deployment_journal_fails_closed_across_pages(application, tmp_path):
    state = tmp_path / "state"
    journal = state / "deployment-journal"
    journal.mkdir(parents=True)
    (journal / "not-a-batch.json").write_text("{}", encoding="utf-8")

    window = MainWindow(state)
    try:
        blocked_pages = tuple(
            window.pages[key] for key in ("comsync",)
        )
        assert all(page._recovery_blocked for page in blocked_pages)
        assert all(page.has_pending_recovery() for page in blocked_pages)
        assert not window.sync_button.isEnabled()
        for page in blocked_pages:
            page._start_execute()
            assert "已阻止" in page.status_label.text()
    finally:
        dispose(application, window)


def test_unknown_legacy_deployment_is_globally_blocked_and_reachable(
        application, tmp_path):
    source = tmp_path / "legacy-source"
    target = tmp_path / "target"
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian" / "value.json").write_text("new", encoding="utf-8")
    (target / ".obsidian" / "value.json").write_text("old", encoding="utf-8")
    state = tmp_path / "state"
    engine = DeploymentEngine(state)
    request = DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source),
        DeploymentTarget("legacy-target", str(target)),
    ),), label="legacy-distribution-v0")
    plan = engine.analyze(request)
    assert engine.execute(plan).success

    window = MainWindow(state)
    try:
        assert "comsync" in window._recovery_page_keys()
        assert window.pages["comsync"].has_pending_recovery()
        assert window.pages["archive"]._external_recovery_pending
        assert window.pages["vault_backup"]._external_recovery_pending
        assert window.pages["trash_cleanup"]._external_recovery_pending

        window.navigation_buttons["transactions"].click()

        assert window._current_page_key == "transactions"
        page = window.pages["comsync"]
        assert page.current_batch is not None
        assert page.current_batch.batch_id == plan.batch_id
        assert "旧版" not in page.batch_selector.currentText()
    finally:
        dispose(application, window)


def test_global_cancel_is_hidden_for_non_cancellable_recovery_task(application, tmp_path):
    window = MainWindow(tmp_path / "state")
    page = window.pages["comsync"]
    release = Event()
    try:
        def operation(_cancel, _progress):
            release.wait(2)
            raise RuntimeError("probe finished")

        page.start_task("rollback", operation)
        wait_until(application, lambda: window.busy)

        assert window.nav_cancel_button.isHidden()
        assert page.cancel_button.isHidden()

        release.set()
        wait_until(application, lambda: not window.busy)
    finally:
        release.set()
        dispose(application, window)


def test_completing_changed_deployment_releases_all_pages_in_one_confirmation(
    application, tmp_path, monkeypatch
):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian" / "settings.json").write_text("new")
    (target / ".obsidian" / "settings.json").write_text("old")
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target)),
    ),), label="legacy-v1"))
    assert engine.execute(plan).success
    (target / ".obsidian" / "workspace.json").write_text("later")
    assert not engine.rollback(plan.batch_id).success
    window = MainWindow(state)
    try:
        assert window._recovery_page_keys() == ("comsync",)
        window.navigation_buttons["transactions"].click()
        page = window.pages["comsync"]
        window.show()
        wait_until(application, lambda: not window.busy and page.recovery_preview is not None)
        assert page.recovery_preview is not None
        assert page.resolve_confirm.isHidden()
        transactions = window.pages["transactions"]
        assert page.resolve_button.isHidden()
        assert transactions.clear_button.text() == "确认完成"
        assert page.rollback_button.text() == "确认回退"
        confirmations = []
        monkeypatch.setattr(transactions, "_confirm", lambda *args: confirmations.append(args) or True)
        transactions.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert confirmations[0][0] == "确认完成"
        assert not window._recovery_page_keys()
        for key in ("incremental", "vault_backup", "archive", "trash_cleanup"):
            assert not window.pages[key]._external_recovery_pending
        assert engine.list_batches() == ()
        assert (target / ".obsidian" / "workspace.json").read_text() == "later"
        assert (target / ".obsidian" / "settings.json").read_text() == "new"
        assert not tuple(target.glob(".obmanage-deploy-*.backup"))
        assert not tuple((state / "backups").glob("*.backup"))
        assert transactions.selector.count() == 0
    finally:
        dispose(application, window)


def test_state_inside_configured_repository_blocks_ui_state_and_tasks(
        application, tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    state = source / "app-state"
    window = MainWindow(state)
    try:
        window.local_edit.setText(str(source))
        window.portable_combo.setCurrentText(str(target))
        window.set_direction("to_portable")
        window._refresh_actions()

        assert not window._persist()
        window._log("这条消息只能保留在内存")
        window.analyze()

        assert not window.busy
        assert not state.exists()
        assert not window.analyze_button.isEnabled()
        assert "程序数据目录" in window.status_label.text()

        page = window.pages["statistics"]
        page.start_task("scan", lambda _cancel, _progress: None)
        assert not window.busy
        assert "程序数据目录" in page.status_label.text()
        assert not state.exists()
    finally:
        dispose(application, window)


def test_management_page_root_cannot_enclose_state_directory(application, tmp_path):
    collection = tmp_path / "collection"
    state = collection / "app-state"
    collection.mkdir()
    window = MainWindow(state)
    page = window.pages["statistics"]
    try:
        page.root_picker.set_value(str(collection))

        assert not window._persist()
        page.start_task("scan", lambda _cancel, _progress: None)

        assert not window.busy
        assert not state.exists()
        assert "程序数据目录" in page.status_label.text()
    finally:
        dispose(application, window)



def test_comsync_new_vault_full_worker_flow_and_rollback(application, tmp_path, monkeypatch):
    from obmanage.management.models import OpenedVaultCandidates
    source, target = tmp_path / "source", tmp_path / "collection" / "new"
    (source / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/app.json").write_text("new")
    (source / "File/Templater").mkdir(parents=True)
    (source / "File/Templater/template.md").write_text("template")
    (source / "File/Note").mkdir()
    (source / "File/Note/private.md").write_text("private")
    (target / ".obsidian").mkdir(parents=True)
    window = MainWindow(tmp_path / "state")
    page = window.pages["comsync"]
    obsidian_actions = []
    monkeypatch.setattr(comsync_workflow, "close_target_sessions",
                        lambda paths, **_kwargs: obsidian_actions.append(("check/close", paths)))
    monkeypatch.setattr(comsync_workflow, "assert_target_sessions_closed", lambda *_args, **_kwargs: None)

    def open_target(path, **_kwargs):
        assert (target / ".obsidian/app.json").read_text() == "new"
        assert (target / "File/Templater/template.md").read_text() == "template"
        obsidian_actions.append(("open", path))
        return True

    monkeypatch.setattr(comsync_workflow, "request_open_target", open_target)
    try:
        page.opened_vault_reader = lambda _: OpenedVaultCandidates()
        page.source_picker.set_value(str(source))
        page.root_picker.set_value(str(target.parent))
        page.component_boxes["file"].setChecked(True)
        window._show_page("comsync", persist=False)
        window.show()
        page.catalog_button.click()
        wait_until(application, lambda: not window.busy)
        assert page.target_model.checked_vaults() == ()
        page.select_all_targets_button.click()
        assert len(page.target_model.checked_vaults()) == 1
        assert page.plan is None and page.execute_button.isEnabled()
        page.execute_button.click()
        wait_until(application, lambda: window._worker_confirmation_dialog is not None)
        dialog = window._worker_confirmation_dialog
        details = dialog.findChild(QPlainTextEdit).toPlainText()
        assert str(target) in details and ".File" in details
        assert page.plan is not None and window.busy and not page.execute_button.isEnabled()
        assert not (target / ".obsidian/app.json").exists()
        dialog.accept()
        wait_until(application, lambda: not window.busy)
        assert obsidian_actions == [("check/close", (str(target),)), ("open", str(target))]
        assert page.has_pending_recovery()
        assert (target / ".obsidian/app.json").read_text() == "new"
        assert (target / "File/Templater/template.md").read_text() == "template"
        assert list((target / "File/Note").iterdir()) == []
        assert list((target / "File/Attachment").iterdir()) == []
        assert (source / "File/Note/private.md").read_text() == "private"
        window._show_page("transactions", persist=False)
        window.show()
        wait_until(application, lambda: not window.busy and page.recovery_preview is not None)
        confirmations = []
        monkeypatch.setattr(window.pages["transactions"], "_confirm",
                            lambda *args: confirmations.append(args) or True)
        page.rollback_button.click()
        wait_until(application, lambda: not window.busy)
        assert len(confirmations) == 1
        assert not page.has_pending_recovery()
        assert not (target / "File").exists()
        assert not (target / ".obsidian/app.json").exists()
        assert any(row.feature == "comsync" and row.level == "success" for row in window._log_entries)
    finally:
        dispose(application, window)


@pytest.mark.parametrize("action", ["reject", "navigate", "input", "close"])
def test_comsync_revokes_pending_confirmation_and_restores_session(
    application, tmp_path, monkeypatch, action,
):
    source, target = tmp_path / "source", tmp_path / "collection" / "target"
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/app.json").write_text("new")
    state = tmp_path / "state"
    window = MainWindow(state)
    page = window.pages["comsync"]
    actions = []

    def close(paths, *, on_closed, **_):
        assert paths == (str(target),)
        actions.append("close")
        on_closed(str(target))

    monkeypatch.setattr(comsync_workflow, "close_target_sessions", close)
    monkeypatch.setattr(comsync_workflow, "request_open_target",
                        lambda path, **_: actions.append(("open", path)) or True)
    monkeypatch.setattr(window, "_finish_exit", lambda: actions.append("exit"))
    try:
        window._show_page("comsync", persist=False)
        window.show()
        page.source_picker.set_value(str(source))
        page.root_picker.set_value(str(target.parent))
        page.catalog_button.click()
        wait_until(application, lambda: not window.busy)
        page.select_all_targets_button.click()
        page.execute_button.click()
        wait_until(application, lambda: window._worker_confirmation_dialog is not None)
        original_worker = window._feature_worker
        assert actions == ["close"]
        window.settings.schedule_enabled = True
        window.scheduler.configure(window.settings)
        window.scheduler.next_run = datetime.now() - timedelta(seconds=1)
        window._timer_tick()
        page.execute_button.click()
        assert window._feature_worker is original_worker
        assert window._thread is None
        assert window.scheduler.next_run > datetime.now()
        if action == "reject":
            window._worker_confirmation_dialog.reject()
        elif action == "navigate":
            window._show_page("mirror", persist=False)
        elif action == "input":
            page.source_picker.set_value(str(tmp_path / "different"))
        else:
            window.close()
        wait_until(application, lambda: not window.busy)
        assert window._worker_confirmation_dialog is None
        assert actions[:2] == ["close", ("open", str(target))]
        assert ("exit" in actions) == (action == "close")
        assert DeploymentEngine(state).list_batches() == ()
        assert not (target / ".obsidian/app.json").exists()
    finally:
        dispose(application, window)


def test_transactions_clear_through_worker_and_restart(application, tmp_path, monkeypatch):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian" / "config.json").write_text("new")
    (target / ".obsidian" / "config.json").write_text("old")
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
    assert engine.execute(plan).success
    assert engine.resolve(plan.batch_id, expected_revision=engine.get_batch(plan.batch_id).revision).success
    window = MainWindow(state)
    try:
        page = window.pages["transactions"]
        controller = window.pages["comsync"]
        assert page.isAncestorOf(controller.recovery_details)
        assert controller.recovery_frame.isHidden()
        window._show_page("transactions")
        window.show()
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert page.clear_button.isEnabled()
        assert controller.inspect_button.isHidden()
        assert controller.recovery_details.isHidden()
        window._show_page("archive")
        assert controller.recovery_preview is None
        assert not page.clear_button.isEnabled()
        window._show_page("transactions")
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert str(target) in confirmations[0][2]
        assert controller.batch_selector.count() == 0
        assert "已清除" in page.status_label.text()
        assert not tuple(target.glob(".obmanage-deploy-*.backup"))
        assert not tuple((state / "backups").glob("*.backup"))
        assert (target / ".obsidian/config.json").read_text() == "new"
        assert not window._recovery_page_keys()
    finally:
        dispose(application, window)
    fresh = MainWindow(state)
    try:
        assert fresh.pages["comsync"].batch_selector.count() == 0
        assert not fresh.pages["transactions"].clear_button.isEnabled()
    finally:
        dispose(application, fresh)


def test_clear_finalized_legacy_record(application, tmp_path, seed_legacy_quarantine, monkeypatch):
    state, vault = tmp_path / "state", tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir()
    (vault / ".trash/note.md").write_text("old")
    operation_id, _ = seed_legacy_quarantine(state, vault)
    engine = TrashCleanupEngine(state)
    import pytest
    with pytest.raises(Exception, match="先永久清理"):
        engine.clear_record(operation_id)
    assert engine.finalize(operation_id).status == "success"
    window = MainWindow(state)
    try:
        window._show_page("transactions")
        page = window.pages["transactions"]
        assert page.clear_button.isEnabled()
        assert window.pages["trash_cleanup"].finalize_button.isHidden()
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert not engine.list_operations()
        assert window.pages["trash_cleanup"].legacy_recovery_panel.isHidden()
        assert (vault / ".trash").exists()
    finally:
        dispose(application, window)


def test_all_completed_records_paths_and_ui_are_gone_after_clear_and_restart(
    application, tmp_path, seed_legacy_quarantine, monkeypatch
):
    state = tmp_path / "state"
    engine = TrashCleanupEngine(state)
    for index in range(3):
        vault = tmp_path / f"vault-{index}"
        (vault / ".obsidian").mkdir(parents=True)
        (vault / ".trash/empty-folder").mkdir(parents=True)
        identifier, _ = seed_legacy_quarantine(state, vault)
        assert engine.finalize(identifier).status == "success"
    before = {p.name: p.read_bytes() for p in (state / "trash_journal").iterdir()}
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        page = window.pages["transactions"]
        assert page.selector.count() == 3
        page.details_button.click()
        assert "副本：" in page.details.toPlainText()
        monkeypatch.setattr(page, "_confirm", lambda *_: False)
        page.clear_button.click()
        wait_clear(application, window)
        assert {p.name: p.read_bytes() for p in (state / "trash_journal").iterdir()} == before
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert "全部 3 条" in confirmations[0][1]
        assert page.selector.count() == 0
        assert page.details.toPlainText() == ""
        assert page.summary.text() == ""
        assert page.transaction_frame.isHidden()
        assert page.empty_label.isVisible()
        assert not tuple((state / "trash_journal").iterdir())
        assert not tuple((state / "trash_backups").iterdir())
    finally:
        dispose(application, window)
    fresh = MainWindow(state)
    try:
        page = fresh.pages["transactions"]
        assert page.selector.count() == 0
        assert page.details.toPlainText() == ""
        assert not engine.list_operations()
    finally:
        dispose(application, fresh)


@pytest.mark.parametrize("ended", [False, True])
def test_transaction_cancel_and_navigation_during_confirmation_do_not_write(
    application, tmp_path, monkeypatch, ended
):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/new.json").write_text("new")
    (target / ".obsidian/old.json").write_text("old")
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
    assert engine.execute(plan).success
    if ended:
        assert engine.resolve(plan.batch_id, expected_revision=engine.get_batch(plan.batch_id).revision).success
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        controller, page = window.pages["comsync"], window.pages["transactions"]
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        revision = engine.get_batch(plan.batch_id).revision
        button = page.clear_button
        calls = []
        monkeypatch.setattr(page, "_confirm", lambda *args: calls.append(args) or False)
        button.click()
        wait_clear(application, window)
        assert len(calls) == 1
        assert not window.busy
        assert engine.get_batch(plan.batch_id).revision == revision
        assert tuple((state / "backups").glob(".obmanage-deploy-*.backup"))
        assert (target / ".obsidian/new.json").read_text() == "new"

        def leave_page(*args):
            window._show_page("archive", persist=False)
            return True

        monkeypatch.setattr(page, "_confirm", leave_page)
        button.click()
        wait_clear(application, window)
        assert not window.busy
        assert controller.recovery_preview is None
        assert engine.get_batch(plan.batch_id).revision == revision
        assert tuple((state / "backups").glob(".obmanage-deploy-*.backup"))
    finally:
        dispose(application, window)


def test_transaction_stale_backup_keeps_record_and_allows_retry(
    application, tmp_path, monkeypatch
):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/new.json").write_text("new")
    (target / ".obsidian/old.json").write_text("old")
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
    assert engine.execute(plan).success
    assert engine.resolve(plan.batch_id, expected_revision=engine.get_batch(plan.batch_id).revision).success
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        controller, page = window.pages["comsync"], window.pages["transactions"]
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        backup = next((state / "backups").glob(".obmanage-deploy-*.backup"))
        (backup / "unknown.txt").write_text("keep unknown data")
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert len(confirmations) == 1
        assert "未删除的副本和记录保留供重试" in confirmations[0][1]
        assert engine.get_batch(plan.batch_id).status == "resolved"
        assert (backup / "unknown.txt").read_text() == "keep unknown data"
        assert (backup / "old.json").read_text() == "old"
        assert (target / ".obsidian/new.json").read_text() == "new"
        assert page.clear_button.isEnabled()
        assert not hasattr(page, "forget_button")
        assert "剩余记录保留供重试" in page.status_label.text()
        assert not window._recovery_page_keys()
    finally:
        dispose(application, window)


def test_pending_deployment_completion_releases_gate_when_copy_cleanup_is_unsafe(
    application, tmp_path, monkeypatch
):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/new.json").write_text("new")
    (target / ".obsidian/old.json").write_text("old")
    engine = DeploymentEngine(state)
    plan = engine.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
    assert engine.execute(plan).success
    backup = next((state / "backups").glob(".obmanage-deploy-*.backup"))
    (backup / "unknown.txt").write_text("preserve unknown data")
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        controller, page = window.pages["comsync"], window.pages["transactions"]
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert controller.recovery_preview.cleanup_error
        assert "副本数量未能完整核验" in page.summary.text()
        assert page.clear_button.isEnabled()
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert len(confirmations) == 1
        assert "未删除的副本和记录保留供重试" in confirmations[0][1]
        assert engine.get_batch(plan.batch_id).status == "resolved"
        assert (target / ".obsidian/new.json").read_text() == "new"
        assert (backup / "unknown.txt").read_text() == "preserve unknown data"
        assert page.selector.count() == 1
        assert page.clear_button.isEnabled()
        assert not window._recovery_page_keys()
    finally:
        dispose(application, window)


def test_old_unsafe_backup_does_not_block_new_pending_completion(
    application, tmp_path, monkeypatch
):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (target / ".obsidian/config.json").write_text("original")
    engine = DeploymentEngine(state)
    request = DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),))
    (source / ".obsidian/config.json").write_text("first")
    first = engine.analyze(request)
    assert engine.execute(first).success
    assert engine.resolve(first.batch_id, expected_revision=engine.get_batch(first.batch_id).revision).success
    old_backup = next((state / "backups").glob(".obmanage-deploy-*.backup"))
    (old_backup / "unknown.txt").write_text("preserve unknown data")
    (source / ".obsidian/config.json").write_text("second")
    second = engine.analyze(request)
    assert engine.execute(second).success
    (target / ".obsidian/later.json").write_text("keep later content")
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        controller, page = window.pages["comsync"], window.pages["transactions"]
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert controller.current_batch.batch_id == second.batch_id
        assert page.clear_button.isEnabled()
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        assert len(confirmations) == 1
        assert "全部 2 条" in confirmations[0][1]
        assert "未删除的副本和记录保留供重试" in confirmations[0][1]
        assert {batch.batch_id for batch in engine.list_batches()} == {first.batch_id}
        assert (old_backup / "unknown.txt").read_text() == "preserve unknown data"
        assert tuple((state / "backups").glob(".obmanage-deploy-*.backup")) == (old_backup,)
        assert (target / ".obsidian/config.json").read_text() == "second"
        assert (target / ".obsidian/later.json").read_text() == "keep later content"
        assert not window._recovery_page_keys()
        assert page.selector.count() == 1
        assert page.clear_button.isEnabled()
    finally:
        dispose(application, window)


@pytest.mark.parametrize("fail_cleanup", [False, True])
def test_legacy_clear_removes_record_once_and_retains_failed_batch(
    application, tmp_path, seed_legacy_quarantine, monkeypatch, fail_cleanup
):
    import obmanage.management.trash as trash_module
    state, vault = tmp_path / "state", tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir()
    (vault / ".trash/note.md").write_text("old")
    operation_id, backup = seed_legacy_quarantine(state, vault)
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        page, controller = window.pages["transactions"], window.pages["trash_cleanup"]
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        if fail_cleanup:
            monkeypatch.setattr(trash_module, "_remove_backup_tree", lambda *args, **kwargs:
                                (_ for _ in ()).throw(PermissionError("injected cleanup failure")))
        page.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert "1 个文件" in confirmations[0][1]
        assert str(backup) in confirmations[0][2]
        assert (vault / ".trash").is_dir()
        assert not tuple((vault / ".trash").iterdir())
        operations = TrashCleanupEngine(state).list_operations()
        if fail_cleanup:
            assert operations[0].operation_id == operation_id
            assert backup.exists()
            assert window._recovery_page_keys() == ("trash_cleanup",)
        else:
            assert operations == ()
            assert not backup.exists()
            assert not window._recovery_page_keys()
    finally:
        dispose(application, window)


def test_transaction_confirmation_has_one_action_and_cancel_default(application, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    window = MainWindow(tmp_path / "state")
    try:
        page = window.pages["transactions"]
        dialogs = []

        def inspect(dialog):
            dialogs.append(dialog)
            assert dialog.defaultButton() is dialog.button(QMessageBox.StandardButton.Cancel)
            assert dialog.button(QMessageBox.StandardButton.Ok).text() == "确认完成"
            assert "1 个文件" in dialog.text()
            assert dialog.detailedText() == "demo/backup"
            return QMessageBox.StandardButton.Cancel

        monkeypatch.setattr(QMessageBox, "exec", inspect)
        assert not page._confirm("确认完成", "1 个文件，删除后不可恢复", "demo/backup")
        assert len(dialogs) == 1
    finally:
        dispose(application, window)


def test_transaction_selection_automatically_inspects_selected_batch(application, tmp_path):
    source, target, state = (tmp_path / name for name in ("source", "target", "state"))
    (source / ".obsidian").mkdir(parents=True)
    (target / ".obsidian").mkdir(parents=True)
    (target / ".obsidian/config.json").write_text("original")
    engine = DeploymentEngine(state)
    ids = []
    for value in ("first", "second"):
        (source / ".obsidian/config.json").write_text(value)
        plan = engine.analyze(DeploymentRequest((DeploymentSelection(
            DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),)))
        assert engine.execute(plan).success
        assert engine.resolve(plan.batch_id, expected_revision=engine.get_batch(plan.batch_id).revision).success
        ids.append(plan.batch_id)
    revisions = {batch.batch_id: batch.revision for batch in engine.list_batches()}
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        controller, page = window.pages["comsync"], window.pages["transactions"]
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        for batch_id in ids:
            index = page.selector.findData(f"deploy:{batch_id}")
            page.selector.setCurrentIndex(index)
            wait_until(application, lambda: not window.busy and controller.recovery_preview is not None
                       and controller.recovery_preview.batch_id == batch_id)
            assert page.clear_button.isEnabled()
            assert not page.details_button.isChecked()
        assert {batch.batch_id: batch.revision for batch in engine.list_batches()} == revisions
        assert (target / ".obsidian/config.json").read_text() == "second"
        assert len(tuple((state / "backups").glob(".obmanage-deploy-*.backup"))) == 2
    finally:
        dispose(application, window)


@pytest.mark.parametrize(("finalized", "action"), [(False, "finish"), (True, "finish"), (False, "rollback")])
def test_legacy_confirmation_cancel_and_navigation_keep_selected_record(
    application, tmp_path, seed_legacy_quarantine, monkeypatch, finalized, action
):
    state, vault = tmp_path / "state", tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".trash").mkdir()
    (vault / ".trash/note.md").write_text("old")
    operation_id, backup = seed_legacy_quarantine(state, vault)
    engine = TrashCleanupEngine(state)
    if finalized:
        assert engine.finalize(operation_id).status == "success"
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        controller, page = window.pages["trash_cleanup"], window.pages["transactions"]
        button = page.clear_button if action == "finish" else controller.restore_button
        monkeypatch.setattr(page, "_confirm", lambda *args: False)
        button.click()
        wait_clear(application, window)
        assert not window.busy
        assert engine.list_operations()[0].operation_id == operation_id

        def leave_page(*args):
            window._show_page("archive", persist=False)
            return True

        monkeypatch.setattr(page, "_confirm", leave_page)
        button.click()
        wait_clear(application, window)
        assert not window.busy
        assert engine.list_operations()[0].operation_id == operation_id
        if not finalized:
            assert (backup / "note.md").read_text() == "old"
    finally:
        dispose(application, window)


def test_mixed_transactions_share_one_selector_and_clear_action(
    application, tmp_path, seed_legacy_quarantine, monkeypatch
):
    from PySide6.QtWidgets import QComboBox, QPushButton
    state, source, target = (tmp_path / name for name in ("state", "source", "target"))
    for vault in (source, target):
        (vault / ".obsidian").mkdir(parents=True)
    (source / ".obsidian/config.json").write_text("new")
    (target / ".obsidian/config.json").write_text("old")
    deployment = DeploymentEngine(state)
    plan = deployment.analyze(DeploymentRequest((DeploymentSelection(
        DeploymentComponent.obsidian(source), DeploymentTarget("target", str(target))),), label="historical"))
    assert deployment.execute(plan).success
    assert deployment.resolve(plan.batch_id, expected_revision=deployment.get_batch(plan.batch_id).revision).success
    trash = TrashCleanupEngine(state)
    operations = []
    for name in ("pending", "finished"):
        vault = tmp_path / name
        (vault / ".obsidian").mkdir(parents=True)
        (vault / ".trash").mkdir()
        (vault / ".trash/note.md").write_text(name)
        identifier, backup = seed_legacy_quarantine(state, vault)
        operations.append((identifier, backup, vault))
    assert trash.finalize(operations[1][0]).status == "success"
    window = MainWindow(state)
    try:
        window._show_page("transactions", persist=False)
        window.show()
        page, controller = window.pages["transactions"], window.pages["comsync"]
        assert page.selector.count() == 3
        assert page.selector.currentData() == f"trash:{operations[0][0]}"
        assert [widget for widget in page.findChildren(QComboBox) if widget.isVisible()] == [page.selector]
        assert all("旧版" not in page.selector.itemText(index) for index in range(page.selector.count()))
        assert not any(button.text() in {"仅删除记录", "删除旧版记录"}
                       for button in page.findChildren(QPushButton))
        page.selector.setCurrentIndex(page.selector.findData(f"deploy:{plan.batch_id}"))
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)

        def switch_transaction(*_):
            page.selector.setCurrentIndex(page.selector.findData(f"trash:{operations[1][0]}"))
            return True

        monkeypatch.setattr(page, "_confirm", switch_transaction)
        page.clear_button.click()
        wait_clear(application, window)
        assert not window.busy
        assert len(deployment.list_batches()) == 1
        assert len(trash.list_operations()) == 2
        assert tuple((state / "backups").glob(".obmanage-deploy-*.backup"))
        page.selector.setCurrentIndex(page.selector.findData(f"deploy:{plan.batch_id}"))
        wait_until(application, lambda: not window.busy and controller.recovery_preview is not None)
        page.selector.setCurrentIndex(page.selector.findData(f"trash:{operations[0][0]}"))
        page.details_button.click()
        assert str(operations[0][1]) in page.details.toPlainText()
        rollback_confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: rollback_confirmations.append(args) or True)
        window.pages["trash_cleanup"].restore_button.click()
        wait_until(application, lambda: not window.busy)
        assert len(rollback_confirmations) == 1
        assert rollback_confirmations[0][0] == "确认回退"
        assert (operations[0][2] / ".trash/note.md").read_text() == "pending"
        confirmations = []
        monkeypatch.setattr(page, "_confirm", lambda *args: confirmations.append(args) or True)
        page.clear_button.click()
        wait_clear(application, window)
        assert len(confirmations) == 1
        assert "全部 3 条" in confirmations[0][1]
        assert not deployment.list_batches()
        assert not tuple(target.glob(".obmanage-deploy-*.backup"))
        assert not tuple((state / "backups").glob("*.backup"))
        for identifier, backup, _ in operations:
            assert not backup.exists()
            assert identifier in confirmations[0][2]
        assert not trash.list_operations()
        assert page.selector.count() == 0
        assert page.details.toPlainText() == ""
        assert page.empty_label.isVisible()
        assert (target / ".obsidian/config.json").read_text() == "new"
        assert (operations[0][2] / ".trash/note.md").read_text() == "pending"
    finally:
        dispose(application, window)
