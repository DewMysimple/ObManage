from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import QLockFile

from obmanage.management import obsidian_profile as profile_io, vault_registration as registration
from obmanage.management.comsync_targets import DirectoryBinding
from obmanage.management.create_vault import NewVaultRequest
from obmanage.models import SyncCancelled, SyncError


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    profile = profile_io.profile_directory()
    profile.mkdir(parents=True)
    request = NewVaultRequest(str(tmp_path / "collection"), "组 # %", "同名 & 笔记")
    return request, tmp_path / "state", profile / "obsidian.json"


@pytest.mark.parametrize("opening", [False, True])
def test_published_vault_is_registered_by_exact_path_and_open_is_optional(desktop, monkeypatch, opening):
    request, state, config = desktop
    other = config.parents[2] / "other" / request.name
    (other / ".obsidian").mkdir(parents=True)
    previous = {"path": str(other), "ts": 123, "open": True, "unknown": [1, 2]}
    config.write_text(json.dumps({"vaults": {"aaaaaaaaaaaaaaaa": previous}, "language": "zh"}), encoding="utf-8")
    uris = []
    def receive(uri):
        assert (request.destination() / ".obsidian/app.json").is_file()
        uris.append(uri)
    monkeypatch.setattr(profile_io, "_open_uri", receive)
    result = registration.create_and_register(request, state, open_after=opening)
    assert not result.warning and not result.pending
    document = json.loads(config.read_bytes())
    assert document["language"] == "zh"
    vaults = document["vaults"]
    assert vaults.pop("aaaaaaaaaaaaaaaa") == previous
    (key, new), = vaults.items()
    assert len(key) == 16 and int(key, 16) >= 0
    assert new["path"] == result.path == str(request.destination()) and "open" not in new
    assert uris == (["obsidian://open?vault=" + key] if opening else [])
    before = config.read_bytes()
    with profile_io.offline_profile(config.parent):
        assert profile_io.register_offline(config.parent, DirectoryBinding.capture(result.path)) == key
    assert config.read_bytes() == before and not registration.pending_entries(state)


def test_cancelled_or_conflicting_creation_never_registers_or_opens(desktop, monkeypatch):
    request, state, config = desktop
    monkeypatch.setattr(profile_io, "_open_uri", lambda _: pytest.fail("opened"))
    cancel = Event()
    cancel.set()
    with pytest.raises(SyncCancelled):
        registration.create_and_register(request, state, cancel, open_after=True)
    request.destination().mkdir(parents=True)
    with pytest.raises(SyncError, match="同名"):
        registration.create_and_register(request, state, open_after=True)
    assert not config.exists() and not registration.pending_entries(state)


def test_protocol_failure_preserves_registered_vault(desktop, monkeypatch):
    request, state, config = desktop
    def unavailable(_uri):
        raise OSError("无协议处理程序")
    monkeypatch.setattr(profile_io, "_open_uri", unavailable)
    result = registration.create_and_register(request, state, open_after=True)
    assert result.warning and "已登记" in result.registration and "失败" in result.registration
    assert json.loads(config.read_bytes())["vaults"].popitem()[1]["path"] == result.path
    assert (Path(result.path) / ".obsidian").is_dir() and not registration.pending_entries(state)


@pytest.mark.parametrize("bad", [b"invalid", b'{"vaults":[]}', b'{"vaults":{},"vaults":{}}'])
def test_invalid_registry_is_preserved_and_repair_can_be_retried(desktop, bad):
    request, state, config = desktop
    config.write_bytes(bad)
    outcome = registration.create_and_register(request, state)
    assert outcome.warning and outcome.pending and config.read_bytes() == bad
    assert registration.pending_entries(state)[outcome.path]
    config.write_text('{"preserved":true}', encoding="utf-8")
    registration.finish_pending(state, QLockFile(str(state / "test-worker.lock")))
    assert json.loads(config.read_bytes())["preserved"] is True
    assert not registration.pending_entries(state)


def test_registration_uses_published_identity_if_vault_is_replaced(desktop, monkeypatch):
    request, state, config = desktop
    original = registration.publish_vault
    def swapped(*args):
        published = original(*args)
        path = Path(published.path)
        path.rename(path.with_name("original"))
        (path / ".obsidian").mkdir(parents=True)
        return published
    monkeypatch.setattr(registration, "publish_vault", swapped)
    result = registration.create_and_register(request, state, open_after=True)
    assert result.warning and not config.exists()


def test_linked_registry_is_not_replaced(desktop):
    request, state, config = desktop
    other = config.parents[2] / "other.json"
    other.write_bytes(b'{"vaults":{}}')
    try:
        config.symlink_to(other)
    except OSError as exc:
        pytest.skip(str(exc))
    result = registration.create_and_register(request, state)
    assert result.warning and result.pending and config.is_symlink()
    assert other.read_bytes() == b'{"vaults":{}}'


def test_overlapping_offline_registrations_keep_both_new_vaults(desktop):
    request, state, config = desktop
    request.destination().parent.mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(registration.create_and_register, replace(request, name=name), state)
                 for name in ("甲", "乙")]
        results = [future.result(timeout=10) for future in tasks]
    assert all(not result.warning and not result.pending for result in results)
    assert {row["path"] for row in json.loads(config.read_bytes())["vaults"].values()} == {r.path for r in results}


def test_closed_client_queue_drains_verified_vaults_preserving_last_desktop_write(desktop, monkeypatch):
    request, state, config = desktop
    launches = []
    monkeypatch.setattr(registration, "_launch_waiter", lambda folder: launches.append(folder))
    monkeypatch.setattr(registration, "open_new_in_running_client", lambda *_: pytest.fail("opened"))
    with profile_io.offline_profile(config.parent):
        first = registration.create_and_register(request, state)
        second = registration.create_and_register(replace(request, name="第二个"), state)
        assert first.pending and second.pending and not config.exists()
        registration.resume_pending(state)
        assert launches == [state, state, state]
        config.write_text('{"beforeQuit":75,"vaults":{}}', encoding="utf-8")
    Path(second.path).rename(Path(second.path).with_name("moved"))
    (Path(second.path) / ".obsidian").mkdir(parents=True)
    lock = QLockFile(str(state / "test-worker.lock"))
    registration.finish_pending(state, lock)
    result = json.loads(config.read_bytes())
    assert result["beforeQuit"] == 75 and [v["path"] for v in result["vaults"].values()] == [first.path]
    assert registration.pending_entries(state)[second.path]


@pytest.mark.parametrize("native_accepts", [False, True])
def test_running_client_open_uses_its_own_registration_or_keeps_pending(desktop, monkeypatch, native_accepts):
    request, state, config = desktop
    calls = []
    @contextmanager
    def busy(_profile):
        raise profile_io.ProfileBusy
        yield
    def open_folder(profile, published):
        assert published.matches() and profile == config.parent
        calls.append(published.path)
        if not native_accepts:
            raise SyncError("仓库管理器不可用")
        config.write_text(json.dumps({"vaults": {"1234567890abcdef": {"path": published.path}}}), encoding="utf-8")
    monkeypatch.setattr(registration, "offline_profile", busy)
    monkeypatch.setattr(registration, "open_new_in_running_client", open_folder)
    monkeypatch.setattr(registration, "_launch_waiter", lambda _: calls.append("wait"))
    result = registration.create_and_register(request, state, open_after=True)
    assert result.pending == result.warning == (not native_accepts)
    assert calls == ([result.path] if native_accepts else [result.path, "wait"])
    assert bool(registration.pending_entries(state)) == (not native_accepts)
