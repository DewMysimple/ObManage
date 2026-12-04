"""Content evidence for Obsidian settings that can be saved while a mirror runs."""
from __future__ import annotations

import ctypes
import errno
import os

from .models import SyncError
from .scanning.metrics import count
from .paths import checked_child, checked_child_snapshot, identity, native
from .vault_scope import path_key


class FileChanged(SyncError):
    """An observed file changed during a checked read or before publication."""

    def __init__(self, path, message):
        super().__init__(message)
        self.path = path


_VAULT_SETTINGS = {
    "app.json", "appearance.json", "community-plugins.json", "core-plugins.json",
    "workspace.json", "workspace-mobile.json", "workspaces.json",
}


def is_live_setting(relative, vaults):
    if not relative.casefold().endswith(".json"):
        return False
    parts = relative.split("/")
    leaf = parts[-1].casefold()
    if len(parts) >= 2 and parts[-2].casefold() == ".obsidian" and leaf in _VAULT_SETTINGS:
        return path_key("/".join(parts[:-2])) in vaults.names
    return (len(parts) >= 4 and parts[-4].casefold() == ".obsidian"
            and parts[-3].casefold() == "plugins" and leaf == "data.json"
            and path_key("/".join(parts[:-4])) in vaults.names)


def same_object(before, current):
    return (before is not None and current is not None and before["inode"] != 0
            and identity(before) == identity(current)
            and (os.name != "nt" or before["ctime_ns"] == current["ctime_ns"]))


def replaced_setting(before, current):
    return (before is not None and current is not None and before["kind"] == current["kind"] == "file"
            and before["inode"] != 0 and current["inode"] != 0 and before["device"] == current["device"])


def sharing_violation(exc, paths, *, delete_target=None):
    code = getattr(exc, "winerror", None)
    if os.name != "nt" or (code not in (5, 32, 33) and not (code is None and exc.errno == errno.EACCES)):
        return False
    names = {os.path.normcase(native(p)) for p in paths}
    if code in (32, 33):
        return any(p and os.path.normcase(native(p)) in names for p in (exc.filename, exc.filename2))
    failed_path = exc.filename2 or exc.filename
    if not failed_path or os.path.normcase(native(failed_path)) not in names:
        return False
    # CRT reads can lose the Win32 error. MoveFileEx can report ACCESS_DENIED
    # for a destination opened without FILE_SHARE_DELETE. Probe the requested
    # access with all sharing allowed, without issuing a write or disposition.
    deleting = delete_target and os.path.normcase(native(failed_path)) == os.path.normcase(native(delete_target))
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    create.restype = w.HANDLE
    handle = create(native(failed_path), 0x10000 if deleting else 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        return ctypes.get_last_error() in (32, 33)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.CloseHandle(handle)
    return False


class SettingsRecheck:
    def __init__(self, plan, *, allow_pending=False):
        self.roots = {"source": plan.source, "target": plan.target}
        self.scope = plan.context.get("vault_scope")
        self.allow_pending = allow_pending
        self.digests = dict(plan.context["settings_digests"])
        self.directories = set(plan.vaults.roots)
        for relative in self.digests:
            parent = relative.rpartition("/")[0]
            while parent and parent not in self.directories:
                self.directories.add(parent)
                parent = parent.rpartition("/")[0]
        self.pending = {item.relative_path: item.reason for item in plan.items if item.action == "defer"}

    def accepts(self, side, relative, before, current, cancel, hash_file):
        """A changed file can only be rebound for writing after a stable content proof."""
        endpoint = "来源" if side == "source" else "目标"
        if not same_object(before, current):
            # An atomic save can install a different ordinary file under the same
            # name. Never use the old review to write or delete the new object.
            if not (self.allow_pending and relative in self.digests and replaced_setting(before, current)):
                return False
            if self.scope is None or self.scope.owns(relative):
                self.pending.setdefault(relative, f"{endpoint}文件已被替换")
            return True
        if current["kind"] == "dir":
            # Both inventories still check every member, its spelling, type and identity.
            return relative in self.directories
        if relative not in self.digests:
            return False
        if self.scope is not None and not self.scope.owns(relative):
            return True  # No operation, including an ancestor rename, can write this file.
        if relative in self.pending:
            return True
        reason = f"{endpoint}内容与预览不同"
        if before["size"] == current["size"]:
            path = checked_child(self.roots[side], relative)
            expected = self.digests[relative][0 if side == "source" else 1]
            try:
                if hash_file(path, current, cancel, None, relative) == expected:
                    count("digest_matches")
                    return True
            except (FileChanged, OSError) as exc:
                if isinstance(exc, OSError) and not sharing_violation(exc, [path]):
                    raise
                if not self.allow_pending:
                    raise
                # Only an ordinary file at this path may be set aside for later.
                latest = checked_child_snapshot(self.roots[side], relative)[1]
                if not same_object(current, latest) and not replaced_setting(current, latest):
                    return False
                reason = f"{endpoint}文件被占用" if isinstance(exc, OSError) else f"{endpoint}文件在校验时又被保存"
        if self.allow_pending:
            self.pending[relative] = reason
            return True
        raise SyncError(f"Obsidian 配置在核对期间发生变化，请重新预览此文件：{relative}")

    def published(self, relative, digest):
        if relative in self.digests:
            self.digests[relative] = (self.digests[relative][0], digest)

    def verify_target_content(self, name, path, current, cancel, hash_file):
        # An open writer need not have published a new timestamp yet. Check
        # reviewed target bytes immediately before overwriting or deleting them.
        if current is not None and name in self.digests:
            reason = "目标内容与预览不同"
            try:
                if hash_file(path, current, cancel, None, name) == self.digests[name][1]:
                    count("digest_matches")
                    return
            except OSError as exc:
                if not sharing_violation(exc, [path]):
                    raise
                reason = "目标文件被占用"
            self.pending[name] = reason
            raise FileChanged(path, f"{reason}：{name}")
