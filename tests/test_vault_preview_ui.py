"""Drive repository drill-down, checkboxes and the actual Qt execution buttons."""
import os
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
import pytest

from obmanage.settings import SettingsStore
from test_incremental import vault
from test_realtime_page import app, shell
from test_ui import pump_until, wait_for_confirmation


@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
def test_persistent_sync_diagnostics_contain_counts_without_paths(app, shell, key):
    window, local, disk, backup = shell
    window._show_page(key)
    page = window if key == "mirror" else window.pages[key]
    page.set_direction("to_portable")
    destination = disk if key == "mirror" else backup
    (destination / "private-name.md").write_bytes(b"old")
    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    (page.sync_button if key == "mirror" else page.execute_button).click()
    pump_until(app, lambda: not window.busy)
    assert not (destination / "private-name.md").exists()
    assert any("private-name.md" in entry.message for entry in window._log_entries)
    for name in ("ui.log", "operations.jsonl"):
        stored = (window.state_dir / name).read_text(encoding="utf-8")
        assert "private-name.md" not in stored and "note.md" not in stored
        assert str(local) not in stored and local.name + r"\\" not in stored
        assert "SHA-256" in stored and "回读" in stored


def test_retired_worker_cannot_deliver_progress_or_outcome_to_next_job(app, shell):
    from threading import Event
    from obmanage.models import Progress, SyncCounts, SyncStage
    from obmanage.sync_workflow import SyncIntent, SyncRequest
    from obmanage.ui import SyncWorker
    window, src, dst, _ = shell
    req = SyncRequest(str(src), str(dst), "本机", "硬盘", "mirror", SyncIntent.PREVIEW)
    a, b = (SyncWorker(window._mirror_engine, req, Event()) for _ in range(2))
    for worker in (a, b):
        worker.progress.connect(window._on_progress)
        worker.completed.connect(window._on_completed)
    try:
        window._worker = b
        b.progress.emit(Progress("activity", relative_path="current.md", stage=SyncStage.CONTENT, activity=SyncCounts()))
        a.progress.emit(Progress("activity", relative_path="old.md", stage=SyncStage.CONTENT, activity=SyncCounts()))
        a.completed.emit(("error", "old outcome"))
        assert "current.md" in window.current_file.text() and window._pending_outcome is None
    finally:
        window._worker = None
        a.deleteLater()
        b.deleteLater()


def test_exit_closes_both_pages_file_tracking_before_quitting(app, shell, monkeypatch):
    window, *_ = shell
    closed = []
    monkeypatch.setattr(window._mirror_engine.content_cache, "close", lambda: closed.append("mirror"))
    monkeypatch.setattr(window.pages["vault_backup"]._engine.content_cache, "close",
                        lambda: closed.append("vault_backup"))
    monkeypatch.setattr(app, "quit", lambda: closed.append("quit"))
    window.request_exit()
    assert closed == ["mirror", "vault_backup", "quit"]


@pytest.mark.skipif(os.name != "nt", reason="Windows portable tracking")
@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
def test_reopened_desktop_keeps_baseline_separate_from_verified_notes_in_tray(app, shell, monkeypatch, key):
    from PySide6.QtGui import QCloseEvent
    from obmanage import paths
    window, local, disk, backup = shell
    portable = disk if key == "mirror" else backup
    window._show_page(key)
    page = window if key == "mirror" else window.pages[key]
    engine = window._mirror_engine if key == "mirror" else page._engine
    page.set_direction("to_local")
    page.daily_sync.setChecked(True)
    assert window._persist()
    saved = SettingsStore(window.state_dir).load_document()
    assert (saved.mirror.reuse_attachments if key == "mirror" else saved.feature(key)["reuse_attachments"])
    (local / "note.md").unlink()  # This fixture starts with a local-only note.
    volume = paths.volume_identity
    monkeypatch.setattr(paths, "volume_identity", lambda path: volume(path).rsplit(":", 1)[0] + ":exfat"
                        if Path(path) == portable else volume(path))
    for root in local, portable:
        (root / "keep.bin").write_bytes(b"A" * 131072)
        (root / "keep.md").write_bytes(b"checked")
    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["skip"] == 2
    engine.content_cache.close()
    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["baseline"] == page.plan.counts["skip"] == 1
    assert "沿用记录" in page.status_label.text()
    tab = next(i for i in range(page.filter_tabs.count()) if page.filter_tabs.tabText(i).startswith("沿用记录"))
    page.filter_tabs.setCurrentIndex(tab)
    page.vault_preview.open_group("")
    detail = page.table_model if key == "mirror" else page.model
    assert detail.index(0, 0).data() == "沿用记录"
    (page.sync_button if key == "mirror" else page.execute_button).click()
    pump_until(app, lambda: not window.busy)
    assert not page.plan.counts["verify"] and page.plan.counts["baseline"] == page.plan.counts["skip"] == 1
    monkeypatch.setattr(window.tray, "isVisible", lambda: True)
    window._timer.stop()
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and not window._exit_requested and engine.content_cache.tracking_portable_files()
    window._show_window()
    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["baseline"] == page.plan.counts["skip"] == 1
    assert "读取来源 0 B、目标 0 B" in page.plan.analysis_summary
    page.daily_sync.setChecked(False)
    assert page.plan is None and page._reviewed_plan is None
    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["verify"] == 1 and not page.plan.counts["baseline"]
    (page.sync_button if key == "mirror" else page.execute_button).click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["skip"] == 2 and not page.plan.counts["verify"]


@pytest.mark.skipif(os.name != "nt", reason="Windows file tracking across actual desktop worker exits")
@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
@pytest.mark.parametrize("edited", [False, True])
def test_desktop_sync_keeps_preview_bytes_across_worker_exit(app, shell, monkeypatch, key, edited):
    from obmanage import engine, paths

    window, local, mirror, backup = shell
    portable = mirror if key == "mirror" else backup
    page = window if key == "mirror" else window.pages[key]
    window._show_page(key)
    page.set_direction("to_local")
    for root in (local, portable):
        (root / "quiet.md").write_bytes(b"quiet")
        (root / "edit.md").write_bytes(b"same")
    (portable / "new.md").write_bytes(b"from disk")
    volume = paths.volume_identity
    def weak_volume(path):
        value = volume(path)
        return value.rsplit(":", 1)[0] + ":exfat" if Path(path) == portable else value
    monkeypatch.setattr(paths, "volume_identity", weak_volume)
    hashed = []
    hash_file = engine._hash_file
    def record(path, *args, **kwargs):
        hashed.append(Path(paths.canonical(path)))
        return hash_file(path, *args, **kwargs)
    monkeypatch.setattr(engine, "_hash_file", record)

    page.analyze_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.can_execute and portable / "quiet.md" in hashed
    hashed.clear()
    if edited:
        path = portable / "edit.md"
        before = path.stat()
        path.write_bytes(b"edit")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    (page.sync_button if key == "mirror" else page.execute_button).click()
    pump_until(app, lambda: not window.busy)
    assert page.last_result.status == ("failed" if edited else "success")
    assert (local / "new.md").exists() == (not edited)
    assert (local / "edit.md").read_bytes() == b"same"
    assert portable / "quiet.md" not in hashed
    expected_bytes = "4 B" if edited else "0 B"
    assert f"正文读取来源 {expected_bytes}、目标 0 B" in page.last_result.timing_summary


def click_group(browser, key, *, checkbox=False):
    table = browser.table
    row = next(i for i, group in enumerate(browser.model.visible) if group.key == key)
    index = browser.model.index(row, 0 if checkbox else 1)
    table.scrollTo(index)
    rect = table.visualRect(index)
    pos = QPoint(rect.left() + 10, rect.center().y()) if checkbox else rect.center()
    QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=pos)


@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
@pytest.mark.parametrize("direction", ["to_local", "to_portable"])
@pytest.mark.parametrize("direct", [False, True])
def test_select_from_vault_overview_and_apply_only_checked(app, shell, key, direction, direct):
    window, local, mirror, backup = shell
    window._show_page(key)
    mirror_page = key == "mirror"
    page = window if mirror_page else window.pages[key]
    portable = mirror if mirror_page else backup
    src, dst = (local, portable) if direction == "to_portable" else (portable, local)
    for name in ("one", "two"):
        vault(src, name, {"note.md": b"selected"})
        vault(dst, name, {"old.md": b"target"})
    page.set_direction(direction)
    execute = page.sync_button if mirror_page else page.execute_button
    if direct:
        execute.click()
        dialog = wait_for_confirmation(app, window)
        browser = dialog.review
        button = dialog.approve
    else:
        page.deep_button.click()
        pump_until(app, lambda: not window.busy)
        browser = page.vault_preview
        button = execute
    assert browser.current_key is None and browser.table.isVisible()
    assert browser.selection == browser.model.groups.keys() and browser.model.rowCount() == 3
    click_group(browser, "two", checkbox=True)
    assert browser.current_key is None and "two" not in browser.selection
    click_group(browser, "one")
    assert browser.current_key == "one" and not browser.table.isVisible()
    model = browser.stack.currentWidget().model()
    assert model.rowCount() and all("one" in model.index(row, 1).data() for row in range(model.rowCount()))
    browser.back.click()
    if not direct:
        page.filter_tabs.setCurrentIndex(next(i for i in range(page.filter_tabs.count())
                                             if page.filter_tabs.tabText(i).startswith("删除")))
        assert "two" not in browser.selection
        page.filter_tabs.setCurrentIndex(0)
    for name in ("", "one"):
        click_group(browser, name, checkbox=True)
    assert not browser.selection and not button.isEnabled()
    click_group(browser, "one", checkbox=True)
    assert button.isEnabled()
    button.click()
    pump_until(app, lambda: not window.busy)
    assert page.last_result.status == "success", page.last_result.errors
    assert page.vault_preview.selection == {"one"} and page._reviewed_plan is None
    assert {x.relative_path for x in page.plan.items if x.action == "delete"} >= {"two/old.md"}
    assert all(x.action == "skip" for x in page.plan.items if x.relative_path.startswith("one/"))
    assert (dst / "one/note.md").read_bytes() == b"selected"
    assert not (dst / "one/old.md").exists()
    assert not (dst / "two/note.md").exists() and (dst / "two/old.md").read_bytes() == b"target"
    assert (local / "note.md").read_text() == "initial" and not (portable / "note.md").exists()


def test_checked_scope_is_frozen_when_enabling_timer(app, shell):
    window, local, target, _ = shell
    for name in ("one", "two"):
        vault(local, name, {"note": b"new"})
    window.set_direction("to_portable")
    window.analyze()
    pump_until(app, lambda: not window.busy)
    click_group(window.vault_preview, "two", checkbox=True)
    window.schedule_toggle.setChecked(True)
    saved = SettingsStore(window.state_dir).load()
    assert set(saved.bound_vault_scope["selected"]) == {"", "one"}
    window.analyze(scheduled=True)
    pump_until(app, lambda: not window.busy)
    assert window.last_result.status == "success" and (target / "one/note").exists()
    assert not (target / "two").exists()
    window.pause_schedule()
    assert SettingsStore(window.state_dir).load().bound_vault_scope is None


@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
def test_live_enrollment_keeps_reviewed_selection(app, shell, key):
    window, local, mirror, backup = shell
    target = mirror if key == "mirror" else backup
    window._show_page(key)
    page = window if key == "mirror" else window.pages[key]
    page.set_direction("to_portable")
    for name in ("one", "two"):
        vault(local, name, {"note": b"initial"})
    page.deep_button.click()
    pump_until(app, lambda: not window.busy)
    click_group(page.vault_preview, "two", checkbox=True)
    panel = window.live_panels[key]
    panel.toggle.click()
    dialog = wait_for_confirmation(app, window)
    assert dialog.review.selection == {"", "one"}
    dialog.approve.click()
    pump_until(app, lambda: not window.busy)
    assert panel.enabled and (target / "one/note").read_bytes() == b"initial"
    assert not (target / "two").exists()
    assert page._reviewed_plan is None and page.plan.context == {}
    assert page.vault_preview.selection == {"", "one"}
    assert {item.relative_path for item in page.plan.items if item.action == "add"} == {"two/note"}
    assert "实时同步后剩余" in page.preview_title.text()


@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
def test_live_receipt_replaces_preview_and_background_save_expires_old_counts(app, shell, key):
    window, local, mirror, backup = shell
    window._show_page(key)
    page = window if key == "mirror" else window.pages[key]
    target = mirror if key == "mirror" else backup
    page.set_direction("to_portable")
    (target / "obsolete.md").write_text("old")
    page.deep_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan.counts["delete"] == 1
    panel = window.live_panels[key]
    panel.toggle.click()
    wait_for_confirmation(app, window).approve.click()
    pump_until(app, lambda: not window.busy)
    assert panel.enabled and page.plan.counts["skip"] == 1 and not page.plan.has_changes
    assert page._reviewed_plan is None and page.plan.context == {}
    assert any("obsolete.md" in entry.message and "已从目标" in entry.message for entry in window._log_entries)
    (local / "note.md").write_text("saved later")
    panel.check_now()
    window._timer_tick()
    pump_until(app, lambda: not window.busy)
    assert (target / "note.md").read_text() == "saved later"
    assert page.plan is None and "尚未核实" in page.preview_title.text()


@pytest.mark.parametrize("key", ["mirror", "vault_backup"])
def test_unreadable_inventory_does_not_present_partial_counts_as_totals(app, shell, key, monkeypatch):
    import obmanage.engine as engine
    window, local, _, _ = shell
    window._show_page(key)
    page = window if key == "mirror" else window.pages[key]
    page.set_direction("to_portable")
    (local / "z.md").write_text("unreadable")
    original = engine._hash_file
    def fail_one(path, *args, **kwargs):
        if str(path).endswith("z.md"):
            raise OSError("read failed")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(engine, "_hash_file", fail_one)
    page.deep_button.click()
    pump_until(app, lambda: not window.busy)
    assert page.plan is not None and not page.plan.can_select_vaults and page._reviewed_plan is None
    assert page.plan.counts["add"] == 1 and page.plan.counts["error"] == 1
    assert page.filter_tabs.tabText(0) == "待执行" and "未完成" in page.preview_title.text()
    counters = page.stat_values if key == "mirror" else page.summary_values
    assert all(widget.text() == "—" for widget in counters.values())
