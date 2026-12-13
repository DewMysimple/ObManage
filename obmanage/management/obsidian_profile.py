"""Register a published vault in an offline Obsidian profile, or open it in the live client."""
from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager, ExitStack
from ctypes import wintypes as w
from pathlib import Path

from ..models import SyncError
from ..paths import assert_plain_chain, hold_windows_directory, identity, native, snapshot, validate_state_separation
from .catalog import _read_stable_file
from .obsidian_lifecycle import _open_uri, _registered_vault_id
from .running_vaults import obsidian_windows, path_key, vault_identity


class ProfileBusy(Exception):
    """The desktop client has the profile open."""


def profile_directory() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if not os.path.isabs(appdata):
        raise SyncError("无法定位 Obsidian 的本机登记目录。")
    return Path(appdata) / "obsidian"


def profile_process(profile):
    """Chromium's per-profile message window distinguishes simultaneous desktop profiles."""
    if os.name != "nt":
        return 0
    user = ctypes.WinDLL("user32", use_last_error=True)
    find = user.FindWindowExW
    find.argtypes = (w.HWND, w.HWND, w.LPCWSTR, w.LPCWSTR)
    find.restype = w.HWND
    window = find(-3, None, "Chrome_MessageWindow", str(profile))  # HWND_MESSAGE
    pid = w.DWORD()
    if window:
        user.GetWindowThreadProcessId.argtypes = (w.HWND, ctypes.POINTER(w.DWORD))
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return pid.value


def wait_for_profile_exit(profile):
    pid = profile_process(profile)
    if pid:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if handle:
            try:
                if profile_process(profile) == pid:
                    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
                    kernel.WaitForSingleObject(handle, 30_000)
                return
            finally:
                kernel.CloseHandle.argtypes = (w.HANDLE,)
                kernel.CloseHandle(handle)
    time.sleep(0.5)


@contextmanager
def offline_profile(profile):
    assert_plain_chain(profile)
    profile.mkdir(parents=True, exist_ok=True)
    if profile_process(profile):
        raise ProfileBusy
    with ExitStack() as pins:
        state = assert_plain_chain(profile)
        if os.name == "nt":
            pins.enter_context(hold_windows_directory(profile, identity(state)))
        deadline = time.monotonic() + 0.6
        while True:
            try:
                pins.enter_context(_profile_lock(profile))
                break
            except ProfileBusy:
                if profile_process(profile) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield


@contextmanager
def _profile_lock(profile):
    gate = profile / "lockfile"
    state = snapshot(gate)
    if state and state["kind"] != "file":
        raise SyncError("Obsidian 的配置锁不是普通文件。")
    if os.name != "nt":
        import fcntl
        with gate.open("a+b") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProfileBusy from exc
            yield
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    create.restype = w.HANDLE
    # Cooperate with Chromium's exclusive profile lock through reread and publication.
    invalid = ctypes.c_void_p(-1).value
    # Delete only a lock file created by this call. Preserve an existing stale file.
    handle = create(native(gate), 0x80010000, 0, None, 1, 0x04200000, None)
    if handle == invalid and ctypes.get_last_error() in (80, 183):
        handle = create(native(gate), 0x80000000, 0, None, 3, 0x00200000, None)
    if handle == invalid:
        error = ctypes.get_last_error()
        if error in (32, 33) or (error == 5 and profile_process(profile)):
            raise ProfileBusy
        raise ctypes.WinError(error)
    try:
        if profile_process(profile):
            raise ProfileBusy
        yield
    finally:
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        kernel.CloseHandle(handle)


@contextmanager
def published_folder(binding, profile):
    validate_state_separation(profile, (binding.path,))
    with ExitStack() as pins:
        if os.name == "nt":
            pins.enter_context(hold_windows_directory(binding.path, binding.identity))
        marker = assert_plain_chain(Path(binding.path) / ".obsidian")
        if not binding.matches() or not marker or marker["kind"] != "dir":
            raise SyncError("新仓库的目录、卷或 .obsidian 已改变，请核对仓库位置。")
        yield


def _unique_keys(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise SyncError("Obsidian 登记文件含有重复字段。")
        record[key] = value
    return record


def register_offline(profile, binding):
    """Caller holds the profile lock. Preserve existing vault IDs and all unrelated settings."""
    config = profile / "obsidian.json"
    assert_plain_chain(profile)
    before = snapshot(config)
    original = None
    if before is not None:
        if before["kind"] != "file":
            raise SyncError("Obsidian 登记文件必须是普通文件。")
        original = _read_stable_file(str(config), before)
    data = json.loads(original.decode("utf-8-sig"), object_pairs_hook=_unique_keys) if original is not None else {}
    if not isinstance(data, dict) or not isinstance(data.setdefault("vaults", {}), dict):
        raise SyncError("Obsidian 登记文件的 vaults 格式无效。")
    vaults = data["vaults"]
    used = set()
    already_registered = False
    for key, entry in vaults.items():
        location = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(location, str) or not os.path.isabs(location):
            raise SyncError("Obsidian 登记文件中存在无效的仓库路径。")
        used.update((key.casefold(), Path(location).name.casefold()))
        if path_key(location) == path_key(binding.path):
            already_registered = True
        else:
            try:
                if vault_identity(location) == binding.identity:
                    already_registered = True
            except (OSError, SyncError):
                continue
    if already_registered:
        return _registered_vault_id(binding.path, config, binding.identity)
    used.add(Path(binding.path).name.casefold())
    vault_id = secrets.token_hex(8)
    while vault_id in used:
        vault_id = secrets.token_hex(8)
    vaults[vault_id] = {"path": binding.path, "ts": time.time_ns() // 1_000_000}
    temp = tempfile.NamedTemporaryFile(dir=profile, prefix=".obmanage-", delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            temp.write(json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
        if snapshot(config) != before or (before and _read_stable_file(str(config), before) != original):
            raise SyncError("Obsidian 登记文件在写入前发生变化。")
        if before is None:
            if os.name == "nt":
                os.rename(staged, config)  # exclusive publication of the first registry
            else:
                os.link(staged, config)
        else:
            os.replace(staged, config)
    finally:
        staged.unlink(missing_ok=True)
    return _registered_vault_id(binding.path, config, binding.identity)


def open_registered(vault_id):
    _open_uri("obsidian://open?vault=" + vault_id)


def open_new_in_running_client(profile, binding):
    pid = profile_process(profile)
    windows = [window for window in obsidian_windows() if window.process_id == pid]
    if not windows:
        raise SyncError("无法识别当前 Obsidian 窗口。")
    if not any(window.visible and window.window_class == "Chrome_WidgetWin_1" and window.title == "Obsidian"
               for window in windows):
        # Older desktop releases show the manager on a second launch.
        if any(re.search(r" - Obsidian v?1\.10\.", window.title) for window in windows):
            subprocess.Popen([windows[0].executable, f"--user-data-dir={profile}"], close_fds=True)
        else:
            _open_uri("obsidian://choose-vault")
    # Windows PowerShell and Microsoft Active Accessibility ship with Windows.
    # Arguments containing file names stay in the environment, outside the command text.
    helper = Path(__file__).with_name("ObsidianFolderPicker.cs")
    command = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "Add-Type -ReferencedAssemblies Accessibility -TypeDefinition ([IO.File]::ReadAllText($env:OBM_PICKER)); "
        "[ObsidianFolderPicker]::Open([int]$env:OBM_CLIENT_PID,$env:OBM_VAULT)"
    )
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, OBM_PICKER=str(helper), OBM_CLIENT_PID=str(pid), OBM_VAULT=binding.path)
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
                            env=env, capture_output=True, timeout=23, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise SyncError("未能在 Obsidian 的仓库管理器中选中新仓库。")
    config = profile / "obsidian.json"
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            _registered_vault_id(binding.path, config, binding.identity)
            return
        except (OSError, SyncError):
            time.sleep(0.15)
    raise SyncError("Obsidian 尚未确认登记新仓库。")
