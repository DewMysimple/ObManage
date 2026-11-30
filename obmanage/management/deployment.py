"""Safe, Qt-free deployment of bounded configuration subtrees.

This module replaces the legacy "delete then copytree" scripts with a planned
multi-target transaction.  Every selected target is staged and SHA-256 checked
on its own volume before the first target is switched. Old trees are kept in
program-managed storage after the switch. The persistent journal binds both
the managed copies and any temporary same-volume directories.
"""
from __future__ import annotations

from ..scanning.io import scandir
from ..scanning.metrics import measured, scan_task

import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Iterable

from ..copying import copy_stream_and_hash
from ..reading import ReadScope, hash_stream
from ..models import Progress, SyncCancelled, SyncError
from ..paths import (assert_plain_chain, canonical, checked_child, identity, native, overlapping_roots,
                     snapshot, volume_identity)
from .journal import (DeploymentJournal, JournalBatch, JournalError, JournalTarget,
                      ManagedCopy, OwnedDirectory)


_DEPLOYMENT_TASK_LOCK = threading.Lock()
_OWNED_PREFIX = ".obmanage-deploy-"
_WINDOWS_ACCESS_DENIED = 5
_WINDOWS_READONLY = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
_WINDOWS_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_LOCAL_PROCESS_LOCK = threading.Lock()
_LOCAL_PROCESS_KEYS: set[str] = set()
TERMINAL_BATCH_STATUSES = frozenset({
    "cancelled", "prepare_failed", "rolled_back",
    "rolled_back_with_residuals", "finalized", "resolved", "discarded",
})
_ARCHIVABLE_BATCH_STATUSES = TERMINAL_BATCH_STATUSES | {"committed"}
MAX_BACKUP_RETENTION_DAYS = 36_500


def _deployment_mutex_name(key: str) -> str:
    """Return a Windows kernel mutex name shared by all login sessions."""
    return "Global\\ObManage.Deployment." + hashlib.sha256(key.encode("utf-8")).hexdigest()


class DeploymentError(SyncError):
    """A bounded deployment could not be completed safely."""


def _canonical_state_dir(path: str | Path) -> str:
    """Resolve existing ancestors before appending a possibly missing suffix."""
    requested = canonical(path)
    assert_plain_chain(requested)
    current = requested
    while snapshot(current) is None:
        parent = canonical(os.path.dirname(current))
        if parent == current:
            raise DeploymentError(f"事务状态目录所在磁盘不可用：{requested}")
        current = parent
    resolved_anchor = canonical(os.path.realpath(native(current)))
    relative = os.path.relpath(requested, current)
    resolved = (resolved_anchor if relative == "."
                else canonical(os.path.join(resolved_anchor, relative)))
    assert_plain_chain(resolved)
    return resolved


class _InterprocessLockSet:
    """Crash-released process locks for one state directory and target set."""

    def __init__(self, state_dir: str, target_roots: Iterable[str],
                 source_roots: Iterable[str] = ()):
        targets = tuple(target_roots)
        sources = tuple(source_roots)
        values = [f"state:{_path_key(state_dir)}"]
        values.extend(f"target:{_path_key(root)}" for root in targets)
        self.keys = tuple(sorted(set(values)))
        self.state_dir = state_dir
        self.target_roots = targets
        self.source_roots = sources
        self.handles: list[Any] = []
        self.local_keys: tuple[str, ...] = ()

    def acquire(self) -> None:
        with _LOCAL_PROCESS_LOCK:
            if any(key in _LOCAL_PROCESS_KEYS for key in self.keys):
                raise DeploymentError("另一个 ObManage 进程正在操作相同状态目录或目标仓库。")
            _LOCAL_PROCESS_KEYS.update(self.keys)
            self.local_keys = self.keys
        try:
            if os.name == "nt":
                self._acquire_windows()
            else:
                self._acquire_posix()
        except BaseException:
            self.release()
            raise

    def _acquire_windows(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel.CreateMutexW
        create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create_mutex.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        for key in self.keys:
            name = _deployment_mutex_name(key)
            handle = create_mutex(None, False, name)
            if not handle:
                raise DeploymentError(f"无法创建跨进程任务锁：{ctypes.WinError(ctypes.get_last_error())}")
            result = wait(handle, 0)
            if result not in (0x00000000, 0x00000080):  # WAIT_OBJECT_0 / WAIT_ABANDONED
                kernel.CloseHandle(handle)
                if result == 0x00000102:  # WAIT_TIMEOUT
                    raise DeploymentError("另一个 ObManage 进程正在操作相同状态目录或目标仓库。")
                raise DeploymentError("无法获取跨进程任务锁。")
            self.handles.append(("windows", handle))

    def _acquire_posix(self) -> None:
        import fcntl

        directory = canonical(os.path.join(tempfile.gettempdir(), "obmanage-deployment-locks"))
        protected_roots = (*self.source_roots, *self.target_roots)
        if any(_same_or_contains(root, directory) or _same_or_contains(directory, root)
               for root in protected_roots):
            directory = canonical(os.path.join(self.state_dir, "deployment-locks"))
        assert_plain_chain(directory)
        os.makedirs(native(directory), mode=0o700, exist_ok=True)
        for key in self.keys:
            path = canonical(os.path.join(directory,
                              hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"))
            descriptor = os.open(native(path), os.O_RDWR | os.O_CREAT,
                                 stat.S_IRUSR | stat.S_IWUSR)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(descriptor)
                raise DeploymentError(
                    "另一个 ObManage 进程正在操作相同状态目录或目标仓库。"
                ) from exc
            self.handles.append(("posix", descriptor))

    def release(self) -> None:
        for kind, handle in reversed(self.handles):
            try:
                if kind == "windows":
                    import ctypes
                    from ctypes import wintypes
                    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                    release_mutex = kernel.ReleaseMutex
                    release_mutex.argtypes = [wintypes.HANDLE]
                    release_mutex.restype = wintypes.BOOL
                    close_handle = kernel.CloseHandle
                    close_handle.argtypes = [wintypes.HANDLE]
                    close_handle.restype = wintypes.BOOL
                    release_mutex(handle)
                    close_handle(handle)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_UN)
                    os.close(handle)
            except OSError:
                pass
        self.handles.clear()
        with _LOCAL_PROCESS_LOCK:
            for key in self.local_keys:
                _LOCAL_PROCESS_KEYS.discard(key)
        self.local_keys = ()


@dataclass(frozen=True)
class DeploymentComponent:
    """A source component and its bounded destination inside a selected vault.

    ``source_subtree`` lets a page accept either a component directory itself or
    a containing vault/suite.  The convenience constructors encode the legacy
    ``.obsidian`` and ``File/Templater`` resolution rules.
    """

    component_id: str
    source: str
    destination: str
    source_subtree: str = ""
    ensure_directory: bool = False

    @classmethod
    def directory(cls, component_id: str, source: str | Path,
                  destination: str) -> "DeploymentComponent":
        """Ensure a directory exists without reading or replacing its contents."""
        return cls(component_id, os.fspath(source), destination, ensure_directory=True)

    @classmethod
    def direct(cls, component_id: str, source: str | Path,
               destination: str) -> "DeploymentComponent":
        return cls(component_id, os.fspath(source), destination)

    @classmethod
    def subtree(cls, component_id: str, source: str | Path, source_subtree: str,
                destination: str | None = None) -> "DeploymentComponent":
        return cls(component_id, os.fspath(source), destination or source_subtree, source_subtree)

    @classmethod
    def obsidian(cls, source: str | Path, component_id: str = "obsidian") -> "DeploymentComponent":
        return cls(component_id, os.fspath(source), ".obsidian", ".obsidian")

    @classmethod
    def templater(cls, source: str | Path, component_id: str = "templater") -> "DeploymentComponent":
        return cls(component_id, os.fspath(source), "File/Templater", "File/Templater")


@dataclass(frozen=True)
class DeploymentTarget:
    """One explicitly selected repository root."""

    target_id: str
    root: str


@dataclass(frozen=True)
class DeploymentSelection:
    """An explicit component-to-target pairing."""

    component: DeploymentComponent
    target: DeploymentTarget


@dataclass(frozen=True)
class DeploymentRequest:
    selections: tuple[DeploymentSelection, ...]
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "selections", tuple(self.selections))


@dataclass(frozen=True)
class FileChange:
    action: str
    relative_path: str
    size: int = 0
    reason: str = ""
    kind: str = "file"
    will_replace_entity: bool = False


@dataclass(frozen=True)
class DeploymentProgress:
    phase: str
    message: str = ""
    batch_id: str = ""
    selection_id: str = ""
    component_id: str = ""
    target_id: str = ""
    relative_path: str = ""
    completed_files: int = 0
    total_files: int = 0
    completed_bytes: int = 0
    total_bytes: int = 0


@dataclass(frozen=True)
class EntrySnapshot:
    kind: str
    size: int
    mtime_ns: int
    ctime_ns: int
    inode: int
    device: int
    sha256: str | None = None

    @classmethod
    def from_state(cls, state: dict[str, Any], digest: str | None = None) -> "EntrySnapshot":
        return cls(
            kind=str(state["kind"]), size=int(state["size"]),
            mtime_ns=int(state["mtime_ns"]), ctime_ns=int(state["ctime_ns"]),
            inode=int(state["inode"]), device=int(state["device"]), sha256=digest,
        )

    @property
    def identity(self) -> tuple[str, int, int]:
        return self.kind, self.device, self.inode


@dataclass(frozen=True)
class TreeEntry:
    relative_path: str
    snapshot: EntrySnapshot


@dataclass(frozen=True)
class FrozenTree:
    root: str
    volume: str
    root_snapshot: EntrySnapshot
    entries: tuple[TreeEntry, ...]

    @cached_property
    def files(self) -> tuple[TreeEntry, ...]:
        return tuple(item for item in self.entries if item.snapshot.kind == "file")

    @cached_property
    def total_bytes(self) -> int:
        return sum(item.snapshot.size for item in self.files)

    def manifest(self) -> dict[str, dict[str, Any]]:
        value: dict[str, dict[str, Any]] = {"": {"kind": "dir"}}
        for item in self.entries:
            state = item.snapshot
            if state.kind == "dir":
                value[item.relative_path] = {"kind": "dir"}
            else:
                value[item.relative_path] = {
                    "kind": "file", "size": state.size, "sha256": state.sha256,
                }
        return value


@dataclass(frozen=True)
class ParentGuard:
    desired_path: str
    actual_path: str | None
    snapshot: EntrySnapshot | None


@dataclass(frozen=True)
class RecoveryPreview:
    """Read-only, revision-bound consent for preserving current target trees."""

    batch_id: str
    revision: int
    current_trees: tuple[tuple[str, FrozenTree | None], ...]
    details: tuple[str, ...]
    rollback_error: str = ""
    cleanup_trees: tuple[FrozenTree, ...] = ()
    cleanup_error: str = ""

    @property
    def can_rollback(self) -> bool:
        return not self.rollback_error


@dataclass(frozen=True)
class DeploymentTargetPlan:
    selection_id: str
    component_id: str
    target_id: str
    source_path: str
    source_authorization_root: str
    target_root: str
    target_path: str
    existing_target_path: str | None
    changes: tuple[FileChange, ...]
    needs_deploy: bool
    source_tree: FrozenTree = field(repr=False)
    target_tree: FrozenTree | None = field(repr=False)
    target_volume: str = field(repr=False)
    target_root_snapshot: EntrySnapshot = field(repr=False)
    parent_guards: tuple[ParentGuard, ...] = field(repr=False)
    ensure_directory: bool = False

    @property
    def counts(self) -> dict[str, int]:
        return {name: sum(change.action == name for change in self.changes)
                for name in ("add", "update", "delete", "skip")}

    @property
    def file_counts(self) -> dict[str, int]:
        return {name: sum(change.action == name and change.kind == "file"
                          for change in self.changes)
                for name in ("add", "update", "delete", "skip")}

    @property
    def directory_counts(self) -> dict[str, int]:
        return {name: sum(change.action == name and change.kind == "dir"
                          for change in self.changes)
                for name in ("add", "update", "delete", "skip")}

    @property
    def replaces_tree(self) -> bool:
        """Whether commit will replace the target root and all child entities."""
        return self.needs_deploy


@dataclass(frozen=True)
class DeploymentPlan:
    batch_id: str
    label: str
    targets: tuple[DeploymentTargetPlan, ...]
    created_at: float
    seal: str = field(repr=False)

    @property
    def changes(self) -> tuple[FileChange, ...]:
        return tuple(change for target in self.targets for change in target.changes)

    @property
    def needs_deploy(self) -> bool:
        return any(target.needs_deploy for target in self.targets)


@dataclass(frozen=True)
class DeploymentResult:
    batch_id: str
    status: str
    journal_status: str = ""
    prepared_targets: int = 0
    committed_targets: int = 0
    rolled_back_targets: int = 0
    errors: tuple[str, ...] = ()
    duration_seconds: float = 0.0

    @property
    def success(self) -> bool:
        return self.status == "success"


ProgressCallback = Callable[[DeploymentProgress], None] | None


def _cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise SyncCancelled("已取消限定子树分发。")


def _emit(callback: ProgressCallback, phase: str, **values: Any) -> None:
    if callback is not None:
        callback(DeploymentProgress(phase=phase, **values))


def _case_key(value: str) -> str:
    return value.replace("\\", "/").casefold()


def _path_key(value: str) -> str:
    return os.path.normcase(os.path.normpath(canonical(value))).casefold()


def _relative_parts(value: str, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.strip():
        raise DeploymentError(f"{field_name}不能为空。")
    normalized = value.replace("\\", "/")
    parts = tuple(normalized.split("/"))
    if (any(part in ("", ".", "..") for part in parts)
            or os.path.isabs(value)
            or any(":" in part for part in parts)):
        raise DeploymentError(f"{field_name}必须是限定子树内的相对路径：{value}")
    if _case_key(parts[0]).startswith(_OWNED_PREFIX.casefold()):
        raise DeploymentError(f"{field_name}使用了 ObManage 保留名称。")
    return parts


def _entry_state(path: str) -> EntrySnapshot | None:
    state = snapshot(path)
    return EntrySnapshot.from_state(state) if state is not None else None


def _entry_matches(actual: EntrySnapshot | None, expected: EntrySnapshot | None,
                   *, digest: bool = False) -> bool:
    """Compare stable file identity without treating read-triggered ctime as a write.

    On Windows an immediately reopened newly-created file can receive a deferred
    ctime update even though its content, name and mtime are unchanged.  Content
    deployments therefore bind files by kind, volume/file ID, size, mtime and
    SHA-256; ctime remains recorded for diagnostics but is not sole authority.
    """
    if actual is None or expected is None:
        return actual is expected
    base = (actual.kind, actual.size, actual.mtime_ns, actual.inode, actual.device)
    wanted = (expected.kind, expected.size, expected.mtime_ns, expected.inode, expected.device)
    return base == wanted and (not digest or actual.sha256 == expected.sha256)


def _directory_guard_matches(actual: EntrySnapshot | None,
                             expected: EntrySnapshot | None) -> bool:
    if actual is None or expected is None:
        return actual is expected
    return (
        actual.kind, actual.size, actual.mtime_ns, actual.ctime_ns,
        actual.inode, actual.device,
    ) == (
        expected.kind, expected.size, expected.mtime_ns, expected.ctime_ns,
        expected.inode, expected.device,
    )


def _tree_matches(actual: FrozenTree, expected: FrozenTree) -> bool:
    if (canonical(actual.root) != canonical(expected.root)
            or actual.volume != expected.volume
            or actual.root_snapshot.identity != expected.root_snapshot.identity):
        return False
    if len(actual.entries) != len(expected.entries):
        return False
    return all(
        first.relative_path == second.relative_path
        and _entry_matches(first.snapshot, second.snapshot, digest=True)
        for first, second in zip(actual.entries, expected.entries)
    )


def _same_or_contains(first: str, second: str) -> bool:
    first_key, second_key = _path_key(first), _path_key(second)
    try:
        return _path_key(os.path.commonpath((first_key, second_key))) == first_key
    except ValueError:
        return False


def _path_keys_overlap(first_key: str, second_key: str) -> bool:
    """Compare already normalized paths without repeating canonicalization."""
    try:
        return os.path.commonpath((first_key, second_key)) in (first_key, second_key)
    except ValueError:
        return False


def _find_case_child(parent: str, name: str) -> str | None:
    """Find one Windows-equivalent child and reject ambiguous case aliases."""
    try:
        with scandir(native(parent)) as iterator:
            matches = [entry.name for entry in iterator if entry.name.casefold() == name.casefold()]
    except OSError as exc:
        raise DeploymentError(f"无法检查目录路径：{parent}（{exc}）") from exc
    if len(matches) > 1:
        raise DeploymentError(f"存在 Windows 无法区分的大小写重名路径：{parent} / {name}")
    return canonical(os.path.join(parent, matches[0])) if matches else None


def _resolve_relative_existing(root: str, parts: tuple[str, ...]) -> tuple[str, tuple[ParentGuard, ...]]:
    """Resolve existing casing; return the desired final path and parent guards."""
    current_actual = root
    desired = root
    guards: list[ParentGuard] = []
    missing = False
    for index, part in enumerate(parts):
        desired = canonical(os.path.join(desired, part))
        is_final = index == len(parts) - 1
        if missing:
            actual = None
        else:
            actual = _find_case_child(current_actual, part)
            if actual is None:
                missing = True
            else:
                current_actual = actual
        if not is_final:
            state = _entry_state(actual) if actual else None
            if state is not None and state.kind != "dir":
                raise DeploymentError(f"目标父路径不是普通目录：{actual}")
            guards.append(ParentGuard(desired, actual, state))
    return (current_actual if not missing else ""), tuple(guards)


def _ascend(path: str, count: int) -> str:
    value = path
    for _ in range(count):
        value = canonical(os.path.dirname(value))
    return value


def resolve_component_source(component: DeploymentComponent) -> tuple[str, str]:
    if not component.component_id.strip():
        raise DeploymentError("组件编号不能为空。")
    if not component.source.strip():
        raise DeploymentError(f"组件 {component.component_id} 的来源不能为空。")
    start = canonical(component.source)
    assert_plain_chain(start)
    start = canonical(os.path.realpath(native(start)))
    assert_plain_chain(start)
    authorization_root = start
    if not component.source_subtree:
        candidate = start
        destination_parts = _relative_parts(component.destination, field_name="目标子目录")
        start_parts = tuple(Path(start).parts)
        if (len(start_parts) >= len(destination_parts)
                and tuple(part.casefold() for part in start_parts[-len(destination_parts):])
                == tuple(part.casefold() for part in destination_parts)):
            authorization_root = _ascend(start, len(destination_parts))
    else:
        parts = _relative_parts(component.source_subtree, field_name="来源子目录")
        start_parts = tuple(Path(start).parts)
        folded_start = tuple(part.casefold() for part in start_parts)
        folded_subtree = tuple(part.casefold() for part in parts)
        candidate: str | None = None
        # Direct component path (including File/Templater itself).
        if len(folded_start) >= len(folded_subtree) and folded_start[-len(parts):] == folded_subtree:
            candidate = start
            authorization_root = _ascend(start, len(parts))
        elif start_parts and start_parts[-1].casefold() == parts[-1].casefold():
            candidate = start
            authorization_root = _ascend(start, 1)
        else:
            # A containing File directory is also valid for File/Templater.
            suffix_length = 0
            for length in range(min(len(parts), len(start_parts)), 0, -1):
                if folded_start[-length:] == folded_subtree[:length]:
                    suffix_length = length
                    break
            if suffix_length:
                authorization_root = _ascend(start, suffix_length)
            current = start
            for part in parts[suffix_length:]:
                found = _find_case_child(current, part)
                current = found or canonical(os.path.join(current, part))
            candidate = current
    assert_plain_chain(candidate)
    candidate = canonical(os.path.realpath(native(candidate)))
    state = snapshot(candidate)
    if state is None or state["kind"] != "dir":
        raise DeploymentError(f"组件来源子目录不存在：{candidate}")
    authorization_root = canonical(os.path.realpath(native(authorization_root)))
    assert_plain_chain(authorization_root)
    if not _same_or_contains(authorization_root, candidate):
        raise DeploymentError("组件来源超出用户选定的来源范围。")
    return candidate, authorization_root


def _hash_file(path: str, expected: EntrySnapshot,
               cancel: threading.Event | None) -> str:
    actual = _entry_state(path)
    if not _entry_matches(actual, expected):
        raise DeploymentError(f"文件在读取前发生变化：{path}")
    try:
        with open(native(path), "rb") as stream:
            opened = os.fstat(stream.fileno())
            opened_tuple = (
                opened.st_size, opened.st_mtime_ns, opened.st_ino, opened.st_dev,
            )
            expected_tuple = (
                expected.size, expected.mtime_ns, expected.inode, expected.device,
            )
            if opened_tuple != expected_tuple or not stat.S_ISREG(opened.st_mode):
                raise DeploymentError(f"打开文件时内容身份已改变：{path}")
            read_bytes, digest = hash_stream(stream, expected.size,
                                            check_cancel=lambda: _cancelled(cancel))
            finished = os.fstat(stream.fileno())
            if (finished.st_size, finished.st_mtime_ns,
                    finished.st_ino, finished.st_dev) != opened_tuple or read_bytes != expected.size:
                raise DeploymentError(f"文件在读取期间发生变化：{path}")
    except OSError as exc:
        raise DeploymentError(f"无法读取文件：{path}（{exc}）") from exc
    if not _entry_matches(_entry_state(path), expected):
        raise DeploymentError(f"文件在读取后发生变化：{path}")
    return digest


@measured("deployment_tree")
def _scan_tree(root: str, cancel: threading.Event | None,
               progress: ProgressCallback = None, *, hash_files: bool = True,
               progress_values: dict[str, Any] | None = None) -> FrozenTree:
    _cancelled(cancel)
    assert_plain_chain(root)
    root_state = _entry_state(root)
    if root_state is None or root_state.kind != "dir":
        raise DeploymentError(f"目录不存在或不是普通目录：{root}")
    volume = volume_identity(root)
    raw: list[tuple[str, EntrySnapshot]] = []
    seen: dict[str, str] = {}
    stack = [(root, "")]
    directory_guards: list[
        tuple[str, EntrySnapshot, tuple[tuple[str, EntrySnapshot], ...]]
    ] = []
    while stack:
        _cancelled(cancel)
        folder, prefix = stack.pop()
        assert_plain_chain(folder)
        folder_before = _entry_state(folder)
        if folder_before is None or folder_before.kind != "dir":
            raise DeploymentError(f"扫描期间目录被移除或替换：{folder}")
        try:
            with scandir(native(folder)) as iterator:
                entries = sorted(tuple(iterator), key=lambda item: (item.name.casefold(), item.name))
        except OSError as exc:
            raise DeploymentError(f"无法完整扫描目录：{folder}（{exc}）") from exc
        direct_children: list[tuple[str, EntrySnapshot]] = []
        for entry in entries:
            _cancelled(cancel)
            relative = prefix + entry.name
            state = _entry_state(canonical(entry.path))
            if state is None:
                raise DeploymentError(f"扫描期间项目消失：{relative}")
            if state.kind not in ("file", "dir"):
                raise DeploymentError(f"不支持链接、重解析点或特殊项目：{relative}")
            key = _case_key(relative)
            if key in seen:
                raise DeploymentError(
                    f"存在 Windows 无法区分的大小写重名路径：{seen[key]} / {relative}"
                )
            seen[key] = relative
            raw.append((relative, state))
            direct_children.append((entry.name, state))
            if state.kind == "dir":
                stack.append((canonical(entry.path), relative + "/"))
        folder_after = _entry_state(folder)
        if not _directory_guard_matches(folder_after, folder_before):
            raise DeploymentError(f"枚举期间目录发生变化：{folder}")
        directory_guards.append((folder, folder_after, tuple(direct_children)))
    items: list[TreeEntry] = []
    progress_values = progress_values or {}
    total_files = sum(state.kind == "file" for _, state in raw)
    completed = 0
    reads = ReadScope(root)
    for relative, state in sorted(raw, key=lambda item: (_case_key(item[0]), item[0])):
        digest = None
        if state.kind == "file" and hash_files:
            digest = _hash_file(reads.child(relative), state, cancel)
            completed += 1
            _emit(progress, "analyze", relative_path=relative, completed_files=completed,
                  total_files=total_files, message="正在生成完整内容摘要", **progress_values)
        items.append(TreeEntry(relative, replace(state, sha256=digest)))
    # A second stable name/identity enumeration closes the window between the
    # first directory listing and later file hashing.  In particular, an entry
    # created while a previously listed file is being read cannot be omitted
    # from a supposedly current plan.
    for folder, expected_folder, expected_children in directory_guards:
        _cancelled(cancel)
        assert_plain_chain(folder)
        final_before = _entry_state(folder)
        if not _directory_guard_matches(final_before, expected_folder):
            raise DeploymentError(f"扫描期间目录发生变化：{folder}")
        try:
            with scandir(native(folder)) as iterator:
                final_entries = sorted(
                    tuple(iterator), key=lambda item: (item.name.casefold(), item.name)
                )
        except OSError as exc:
            raise DeploymentError(f"无法复核目录枚举：{folder}（{exc}）") from exc
        final_children: list[tuple[str, EntrySnapshot]] = []
        for entry in final_entries:
            state = _entry_state(canonical(entry.path))
            if state is None or state.kind not in ("file", "dir"):
                raise DeploymentError(f"复核期间项目消失或变成特殊项：{entry.name}")
            final_children.append((entry.name, state))
        final_after = _entry_state(folder)
        if (not _directory_guard_matches(final_after, final_before)
                or len(final_children) != len(expected_children)
                or any(
                    actual_name != expected_name
                    or not _entry_matches(actual_state, expected_state)
                    for (actual_name, actual_state), (expected_name, expected_state)
                    in zip(final_children, expected_children)
                )):
            raise DeploymentError(f"扫描期间目录枚举发生变化：{folder}")
    if not _directory_guard_matches(_entry_state(root), root_state):
        raise DeploymentError(f"扫描期间目录发生变化：{root}")
    return FrozenTree(root, volume, root_state, tuple(items))


def _directory_tree(root: str) -> FrozenTree:
    """Observe only the directory identity; its contents are outside this scope."""
    assert_plain_chain(root)
    state = _entry_state(root)
    if state is None or state.kind != "dir":
        raise DeploymentError(f"目录不存在或不是普通目录：{root}")
    return FrozenTree(root, volume_identity(root), state, ())


def _compare_entries(source: FrozenTree, target: FrozenTree | None) -> tuple[tuple[FileChange, ...], bool]:
    source_entries = {_case_key(item.relative_path): item for item in source.entries}
    target_entries = ({_case_key(item.relative_path): item for item in target.entries}
                      if target is not None else {})
    changes: list[FileChange] = []
    if target is None:
        changes.append(FileChange("add", "", 0, "限定目标根目录不存在", kind="dir"))
    for key in sorted(source_entries.keys() | target_entries.keys()):
        source_item, target_item = source_entries.get(key), target_entries.get(key)
        if source_item is None:
            changes.append(FileChange("delete", target_item.relative_path, target_item.snapshot.size,
                                      "目标中存在、来源中不存在", kind=target_item.snapshot.kind))
        elif target_item is None:
            changes.append(FileChange("add", source_item.relative_path, source_item.snapshot.size,
                                      "来源中的新项目", kind=source_item.snapshot.kind))
        elif source_item.snapshot.kind != target_item.snapshot.kind:
            changes.append(FileChange(
                "update", source_item.relative_path, source_item.snapshot.size,
                f"项目类型由 {target_item.snapshot.kind} 变为 {source_item.snapshot.kind}",
                kind=source_item.snapshot.kind,
            ))
        elif source_item.snapshot.kind == "file" and (
                source_item.relative_path != target_item.relative_path
                or source_item.snapshot.size != target_item.snapshot.size
                or source_item.snapshot.sha256 != target_item.snapshot.sha256):
            reason = ("文件名大小写不同" if source_item.snapshot.size == target_item.snapshot.size
                      and source_item.snapshot.sha256 == target_item.snapshot.sha256
                      else "完整内容不同")
            changes.append(FileChange("update", source_item.relative_path,
                                      source_item.snapshot.size, reason, kind="file"))
        elif source_item.snapshot.kind == "dir" and source_item.relative_path != target_item.relative_path:
            changes.append(FileChange("update", source_item.relative_path, 0,
                                      "目录名大小写不同", kind="dir"))
        else:
            changes.append(FileChange("skip", source_item.relative_path,
                                      source_item.snapshot.size,
                                      "完整内容相同" if source_item.snapshot.kind == "file" else "目录已存在",
                                      kind=source_item.snapshot.kind))
    needs_deploy = any(change.action != "skip" for change in changes)
    if needs_deploy:
        changes = [replace(
            change,
            reason=(change.reason + "；整棵限定子树提交时会替换此项目实体"
                    if change.action == "skip" else change.reason),
            will_replace_entity=True,
        ) for change in changes]
    return tuple(changes), needs_deploy


def _tree_payload(tree: FrozenTree | None) -> Any:
    if tree is None:
        return None
    return {
        "root": tree.root, "volume": tree.volume,
        "root_snapshot": tree.root_snapshot.__dict__,
        "entries": [(item.relative_path, item.snapshot.__dict__) for item in tree.entries],
    }


def _plan_payload(batch_id: str, label: str,
                  targets: Iterable[DeploymentTargetPlan], created_at: float) -> dict[str, Any]:
    return {
        "batch_id": batch_id, "label": label, "created_at": created_at,
        "targets": [{
            "selection_id": item.selection_id,
            "component_id": item.component_id,
            "target_id": item.target_id,
            "source_path": item.source_path,
            "source_authorization_root": item.source_authorization_root,
            "target_root": item.target_root,
            "target_path": item.target_path,
            "existing_target_path": item.existing_target_path,
            "changes": [change.__dict__ for change in item.changes],
            "needs_deploy": item.needs_deploy,
            "ensure_directory": item.ensure_directory,
            "source_tree": _tree_payload(item.source_tree),
            "target_tree": _tree_payload(item.target_tree),
            "target_volume": item.target_volume,
            "target_root_snapshot": item.target_root_snapshot.__dict__,
            "parent_guards": [{
                "desired_path": guard.desired_path,
                "actual_path": guard.actual_path,
                "snapshot": guard.snapshot.__dict__ if guard.snapshot else None,
            } for guard in item.parent_guards],
        } for item in targets],
    }


def _seal_plan(batch_id: str, label: str, targets: tuple[DeploymentTargetPlan, ...],
               created_at: float) -> str:
    encoded = json.dumps(_plan_payload(batch_id, label, targets, created_at),
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _identity_tuple(state: EntrySnapshot | None) -> tuple[str, int, int] | None:
    return state.identity if state is not None else None


def _journal_target(plan: DeploymentTargetPlan) -> JournalTarget:
    relative = os.path.relpath(plan.target_path, plan.target_root).replace("\\", "/")
    return JournalTarget(
        selection_id=plan.selection_id,
        component_id=plan.component_id,
        source_path=plan.source_path,
        source_authorization_root=plan.source_authorization_root,
        source_volume=plan.source_tree.volume,
        target_root=plan.target_root,
        target_relative=relative,
        target_path=plan.target_path,
        target_volume=plan.target_volume,
        target_root_identity=plan.target_root_snapshot.identity,
        phase="planned" if plan.needs_deploy else "unchanged",
        original_identity=_identity_tuple(plan.target_tree.root_snapshot if plan.target_tree else None),
        source_manifest=plan.source_tree.manifest(),
        original_manifest=plan.target_tree.manifest() if plan.target_tree else None,
        deployed_manifest=plan.source_tree.manifest(),
    )


def _assert_identity(path: str, expected: tuple[str, int, int] | None,
                     description: str) -> None:
    actual = identity(snapshot(path))
    if actual != expected:
        raise DeploymentError(f"{description}身份已改变：{path}")


def _manifest_tree(root: str, cancel: threading.Event | None = None) -> tuple[
        dict[str, dict[str, Any]], tuple[str, int, int]]:
    tree = _scan_tree(root, cancel, None, hash_files=True)
    return tree.manifest(), tree.root_snapshot.identity


def _assert_no_named_streams(tree: FrozenTree) -> None:
    """Portable manifests cover the unnamed data stream only."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first, next_stream, close = kernel.FindFirstStreamW, kernel.FindNextStreamW, kernel.FindClose
    first.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(StreamData), wintypes.DWORD]
    first.restype = wintypes.HANDLE
    next_stream.argtypes = [wintypes.HANDLE, ctypes.POINTER(StreamData)]
    next_stream.restype = wintypes.BOOL
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    invalid_handle = ctypes.c_void_p(-1).value
    for relative_path in ("", *(entry.relative_path for entry in tree.entries)):
        path = checked_child(tree.root, relative_path) if relative_path else tree.root
        stream = StreamData()
        handle = first(native(path), 0, ctypes.byref(stream), 0)
        if handle == invalid_handle:
            error = ctypes.get_last_error()
            if error in (38, 87):  # No streams, or filesystem does not support them.
                continue
            raise ctypes.WinError(error)
        try:
            if stream.name != "::$DATA" or next_stream(handle, ctypes.byref(stream)):
                raise DeploymentError(f"副本包含清单无法核验的备用数据流，已保留：{path}")
            error = ctypes.get_last_error()
            if error != 38:
                raise ctypes.WinError(error)
        finally:
            close(handle)


def _assert_portable_copy(tree: FrozenTree) -> None:
    _assert_no_named_streams(tree)
    for entry in tree.files:
        path = checked_child(tree.root, entry.relative_path)
        if not _owned_file_stat_matches(os.lstat(native(path)), entry.snapshot):
            raise DeploymentError(f"副本文件已改变或含多重硬链接，无法安全跨卷保留：{path}")


def _assert_manifest(root: str, expected: dict[str, dict[str, Any]],
                     expected_identity: tuple[str, int, int] | None,
                     description: str, *, allow_subset: bool = False,
                     allow_incomplete_files: bool = False) -> FrozenTree:
    actual_tree = _scan_tree(root, None, None, hash_files=True)
    actual = actual_tree.manifest()
    root_identity = actual_tree.root_snapshot.identity
    if expected_identity is not None and root_identity != expected_identity:
        raise DeploymentError(f"{description}目录身份已改变：{root}")
    if allow_subset:
        # An interrupted write can leave a shorter file with a different hash.
        # The UUID path and root identity establish ownership; path and kind
        # membership ensure cleanup never expands beyond the planned stage.
        if any(
            relative not in expected
            or expected[relative]["kind"] != item["kind"]
            or (item["kind"] == "file" and not allow_incomplete_files
                and expected[relative] != item)
            for relative, item in actual.items()
        ):
            raise DeploymentError(f"{description}包含未登记或已改变的内容：{root}")
    elif actual != expected:
        raise DeploymentError(f"{description}内容已改变：{root}")
    return actual_tree


def _remove_owned_tree(root: str, expected: dict[str, dict[str, Any]],
                       expected_identity: tuple[str, int, int] | None,
                       description: str, *, allow_subset: bool = False,
                       allow_incomplete_files: bool = False,
                       observed: FrozenTree | None = None) -> None:
    """Delete a verified owned tree without recursive traversal during deletion."""
    # Use the exact tree returned by the authenticated manifest validation.
    # A later unknown entry is never added to the deletion set; at worst it
    # prevents the final rmdir and leaves the transaction safely retryable.
    actual_tree = _assert_manifest(
        root, expected, expected_identity, description,
        allow_subset=allow_subset,
        allow_incomplete_files=allow_incomplete_files,
    )
    if observed is not None and not _tree_matches(actual_tree, observed):
        raise DeploymentError(f"清理预览后副本已变化，请重新检查：{root}")
    deletion_guard = _scan_tree(root, None, None, hash_files=False)
    if (deletion_guard.root_snapshot.identity != actual_tree.root_snapshot.identity
            or len(deletion_guard.entries) != len(actual_tree.entries)
            or any(
                current.relative_path != authorized.relative_path
                or not _entry_matches(current.snapshot, authorized.snapshot)
                for current, authorized
                in zip(deletion_guard.entries, actual_tree.entries)
            )):
        raise DeploymentError(f"{description}在清理前出现未登记或变化的内容：{root}")
    files = [entry for entry in actual_tree.entries if entry.snapshot.kind == "file"]
    directories = [entry for entry in actual_tree.entries if entry.snapshot.kind == "dir"]
    for entry in sorted(files, key=lambda item: (-item.relative_path.count("/"),
                                                  _case_key(item.relative_path))):
        relative = entry.relative_path
        path = checked_child(root, relative)
        state = _entry_state(path)
        if not _entry_matches(state, entry.snapshot):
            raise DeploymentError(f"清理前文件已改变：{path}")
        _unlink_owned_file(path, entry.snapshot)
    for entry in sorted(directories, key=lambda item: (-item.relative_path.count("/"),
                                                        _case_key(item.relative_path))):
        relative = entry.relative_path
        path = checked_child(root, relative)
        state = _entry_state(path)
        if state is None or state.identity != entry.snapshot.identity:
            raise DeploymentError(f"清理前目录已改变：{path}")
        _rmdir_owned(path, entry.snapshot.identity)
    _assert_identity(root, expected_identity, description)
    _rmdir_owned(root, expected_identity)


def _owned_file_stat_matches(value: os.stat_result, expected: EntrySnapshot) -> bool:
    return (stat.S_ISREG(value.st_mode)
            and not getattr(value, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
            and value.st_nlink == 1
            and (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns) == (
                expected.device, expected.inode, expected.size, expected.mtime_ns
            ))


def _unlink_owned_file(path: str, expected: EntrySnapshot) -> None:
    """Remove one owned file, narrowly retrying a verified DOS read-only file."""
    try:
        os.unlink(native(path))
        return
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) != _WINDOWS_ACCESS_DENIED:
            raise
    current = os.lstat(native(path))
    if (not _owned_file_stat_matches(current, expected)
            or not getattr(current, "st_file_attributes", 0) & _WINDOWS_READONLY):
        raise DeploymentError(f"只读清理前文件身份已改变：{path}")
    # Re-read content immediately before changing the DOS bit.  The containing
    # tree was already validated, but this closes the per-file mutation window.
    if _hash_file(path, expected, None) != expected.sha256:
        raise DeploymentError(f"只读清理前文件内容已改变：{path}")
    os.chmod(native(path), stat.S_IWRITE)
    writable = _entry_state(path)
    if not _entry_matches(writable, expected):
        if writable is not None and writable.identity == expected.identity:
            try:
                os.chmod(native(path), stat.S_IREAD)
            except OSError:
                pass
        raise DeploymentError(f"解除只读属性后文件身份已改变：{path}")
    try:
        os.unlink(native(path))
    except BaseException:
        if _entry_matches(_entry_state(path), writable):
            try:
                os.chmod(native(path), stat.S_IREAD)
            except OSError:
                pass
        raise


def _rmdir_owned(path: str, expected_identity: tuple[str, int, int] | None) -> None:
    """Remove one verified empty owned directory, including a DOS read-only one."""
    try:
        os.rmdir(native(path))
        return
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) != _WINDOWS_ACCESS_DENIED:
            raise
    current = os.lstat(native(path))
    current_identity = ("dir", current.st_dev, current.st_ino)
    if (not stat.S_ISDIR(current.st_mode)
            or getattr(current, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
            or current_identity != expected_identity
            or not getattr(current, "st_file_attributes", 0) & _WINDOWS_READONLY):
        raise DeploymentError(f"只读清理前目录身份已改变：{path}")
    os.chmod(native(path), stat.S_IWRITE)
    if identity(snapshot(path)) != expected_identity:
        try:
            os.chmod(native(path), stat.S_IREAD)
        except OSError:
            pass
        raise DeploymentError(f"解除只读属性后目录身份已改变：{path}")
    try:
        os.rmdir(native(path))
    except BaseException:
        if identity(snapshot(path)) == expected_identity:
            try:
                os.chmod(native(path), stat.S_IREAD)
            except OSError:
                pass
        raise


def _rename_directory(source: str, target: str) -> None:
    os.rename(native(source), native(target))


def managed_backup_dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / "backups"


@dataclass(frozen=True)
class BackupMaintenanceResult:
    moved: int = 0
    removed: int = 0
    errors: tuple[str, ...] = ()


class DeploymentEngine:
    """Plan, stage, atomically switch, undo, and finalize subtree deployments."""

    def __init__(self, state_dir: str | Path):
        self.state_dir = _canonical_state_dir(state_dir)
        self.journal = DeploymentJournal(self.state_dir)
        self._lock = _DEPLOYMENT_TASK_LOCK

    def _check_state_location(self, sources: Iterable[str], target_roots: Iterable[str]) -> None:
        assert_plain_chain(self.state_dir)
        for root in (*tuple(sources), *tuple(target_roots)):
            if _same_or_contains(root, self.state_dir) or _same_or_contains(self.state_dir, root):
                raise DeploymentError("部署事务状态目录必须与来源和目标仓库分离。")

    @scan_task("deployment")
    def analyze(self, request: DeploymentRequest, cancel: threading.Event | None = None,
                progress: ProgressCallback = None, *,
                before_close: DeploymentPlan | None = None) -> DeploymentPlan:
        """When refreshing after window close, seal only actual writes in the frozen scope."""
        if not self._lock.acquire(blocking=False):
            raise DeploymentError("已有仓库管理任务正在运行。")
        try:
            _cancelled(cancel)
            if not isinstance(request, DeploymentRequest) or not request.selections:
                raise DeploymentError("请明确选择至少一个组件和目标仓库。")
            baseline = {}
            if before_close is not None:
                self._validate_plan(before_close)
                baseline = {(item.component_id, item.target_id): item for item in before_close.targets}
            batch_id = str(uuid.uuid4())
            resolved: list[
                tuple[DeploymentSelection, str, str, str, str, tuple[ParentGuard, ...]]
            ] = []
            source_paths: list[str] = []
            source_authorization_roots: list[str] = []
            target_roots: list[str] = []
            logical_targets: list[str] = []
            target_ids: set[tuple[str, str]] = set()
            for selection in request.selections:
                _cancelled(cancel)
                if not selection.target.target_id.strip():
                    raise DeploymentError("目标编号不能为空。")
                source_path, source_authorization_root = resolve_component_source(
                    selection.component
                )
                destination_parts = _relative_parts(selection.component.destination, field_name="目标子目录")
                target_root_input = canonical(selection.target.root)
                if not selection.target.root.strip():
                    raise DeploymentError("目标仓库路径不能为空。")
                assert_plain_chain(target_root_input)
                target_root = canonical(os.path.realpath(native(target_root_input)))
                root_state = _entry_state(target_root)
                if root_state is None or root_state.kind != "dir":
                    raise DeploymentError(f"目标仓库不存在或不是普通目录：{target_root}")
                if Path(target_root).parent == Path(target_root):
                    raise DeploymentError("目标仓库不能是磁盘根目录。")
                desired_target = canonical(os.path.join(target_root, *destination_parts))
                existing, parent_guards = _resolve_relative_existing(target_root, destination_parts)
                if existing:
                    existing_state = _entry_state(existing)
                    if existing_state is None or existing_state.kind != "dir":
                        raise DeploymentError(f"限定目标已存在但不是普通目录：{existing}")
                pair_key = (selection.component.component_id.casefold(), selection.target.target_id.casefold())
                if pair_key in target_ids:
                    raise DeploymentError("同一组件和目标仓库被重复选择。")
                target_ids.add(pair_key)
                resolved.append((
                    selection, source_path, source_authorization_root,
                    target_root, existing, parent_guards,
                ))
                source_paths.append(source_path)
                source_authorization_roots.append(source_authorization_root)
                target_roots.append(target_root)
                logical_targets.append(desired_target)
            # Each source appears once per selected target/component. Keep the
            # same bidirectional boundary checks, but normalize it only once
            # instead of repeating filesystem-independent work for every pair.
            source_roots = tuple(dict.fromkeys((*source_paths, *source_authorization_roots)))
            self._check_state_location(source_roots, dict.fromkeys(target_roots))
            source_keys = {_path_key(root) for root in source_roots}
            target_keys = tuple(_path_key(path) for path in logical_targets)
            for target_key in target_keys:
                _cancelled(cancel)
                for source_key in source_keys:
                    if _path_keys_overlap(source_key, target_key):
                        raise DeploymentError("组件来源与任一限定目标不能相同或互相包含。")
            if overlapping_roots(target_keys) is not None:
                raise DeploymentError("多个限定目标不能相同或互相包含。")
            source_cache: dict[str, FrozenTree] = {}
            target_plans: list[DeploymentTargetPlan] = []
            for index, (
                    selection, source_path, source_authorization_root,
                    target_root, existing, parent_guards) in enumerate(resolved):
                _cancelled(cancel)
                directory_only = selection.component.ensure_directory
                source_key = ("directory:" if directory_only else "tree:") + _case_key(source_path)
                if source_key not in source_cache:
                    source_cache[source_key] = _directory_tree(source_path) if directory_only else _scan_tree(
                        source_path, cancel, progress,
                        progress_values={"batch_id": batch_id,
                                         "component_id": selection.component.component_id,
                                         "target_id": selection.target.target_id},
                    )
                source_tree = source_cache[source_key]
                target_tree = (_directory_tree(existing) if existing and directory_only else
                              _scan_tree(existing, cancel, progress,
                                          progress_values={"batch_id": batch_id,
                                                           "component_id": selection.component.component_id,
                                                           "target_id": selection.target.target_id})
                               if existing else None)
                target_root_state = _entry_state(target_root)
                if target_root_state is None or target_root_state.kind != "dir":
                    raise DeploymentError(f"目标仓库在分析期间发生变化：{target_root}")
                selection_id = str(uuid.uuid5(uuid.UUID(batch_id), f"{index}:{selection.component.component_id}:"
                                                                   f"{selection.target.target_id}"))
                desired_target = logical_targets[index]
                if directory_only:
                    needs_deploy = not existing
                    changes = (FileChange(
                        "skip" if existing else "add", "", 0,
                        "目录已存在，保留其全部内容" if existing else "仅创建空目录，不复制来源内容",
                        kind="dir",
                    ),)
                else:
                    changes, needs_deploy = _compare_entries(source_tree, target_tree)
                item = DeploymentTargetPlan(
                    selection_id=selection_id,
                    component_id=selection.component.component_id,
                    target_id=selection.target.target_id,
                    source_path=source_path,
                    source_authorization_root=source_authorization_root,
                    target_root=target_root,
                    target_path=desired_target,
                    existing_target_path=existing or None,
                    changes=changes,
                    needs_deploy=needs_deploy,
                    source_tree=source_tree,
                    target_tree=target_tree,
                    target_volume=volume_identity(target_root),
                    target_root_snapshot=target_root_state,
                    parent_guards=parent_guards,
                    ensure_directory=directory_only,
                )
                if before_close is not None:
                    self._check_after_close(baseline.get((item.component_id, item.target_id)), item)
                if before_close is None or item.needs_deploy:
                    target_plans.append(item)
                _emit(progress, "analyzed-target", batch_id=batch_id,
                      selection_id=selection_id, component_id=selection.component.component_id,
                      target_id=selection.target.target_id, message="目标文件与目录预览已完成")
            created_at = time.time()
            targets = tuple(target_plans)
            return DeploymentPlan(batch_id, request.label, targets, created_at,
                                  _seal_plan(batch_id, request.label, targets, created_at))
        finally:
            self._lock.release()

    @staticmethod
    def _check_after_close(original: DeploymentTargetPlan | None, current: DeploymentTargetPlan) -> None:
        if original is None or (
            original.target_root != current.target_root
            or original.target_path != current.target_path
            or original.target_volume != current.target_volume
            or original.target_root_snapshot.identity != current.target_root_snapshot.identity
            or original.source_authorization_root != current.source_authorization_root
            or original.ensure_directory != current.ensure_directory
        ):
            raise DeploymentError(f"关闭窗口期间，来源或目标授权范围已改变：{current.target_root}")
        if not _tree_matches(current.source_tree, original.source_tree):
            raise DeploymentError(f"关闭窗口期间，组件来源已改变：{current.source_path}")
        before = tuple((guard.desired_path, guard.actual_path, _identity_tuple(guard.snapshot))
                       for guard in original.parent_guards)
        after = tuple((guard.desired_path, guard.actual_path, _identity_tuple(guard.snapshot))
                      for guard in current.parent_guards)
        original_tree = original.target_tree
        current_tree = current.target_tree
        if (before != after or original.existing_target_path != current.existing_target_path
                or (original_tree is not None and current_tree is not None
                    and original_tree.root_snapshot.identity != current_tree.root_snapshot.identity)):
            raise DeploymentError(f"关闭窗口期间，限定目标目录身份已改变：{current.target_path}")

    def writes_only(self, plan: DeploymentPlan, *, paths: frozenset[str] | None = None) -> DeploymentPlan:
        """Keep the original batch and seal only the components that need a write."""
        targets = tuple(item for item in plan.targets if item.needs_deploy
                        and (paths is None or item.target_root in paths))
        if len(targets) == len(plan.targets):
            return plan
        self._validate_plan(plan)
        return replace(plan, targets=targets, seal=_seal_plan(plan.batch_id, plan.label, targets, plan.created_at))

    def _validate_plan(self, plan: DeploymentPlan) -> None:
        try:
            if str(uuid.UUID(plan.batch_id)) != plan.batch_id:
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise DeploymentError("部署计划批次编号无效。") from exc
        if not plan.targets:
            raise DeploymentError("部署计划没有目标。")
        if plan.seal != _seal_plan(plan.batch_id, plan.label, plan.targets, plan.created_at):
            raise DeploymentError("部署计划已被修改，请重新分析。")
        self._check_state_location(
            (root for item in plan.targets
             for root in (item.source_path, item.source_authorization_root)),
            (item.target_root for item in plan.targets),
        )

    @staticmethod
    def revalidate_source(tree: FrozenTree, cancel: threading.Event | None) -> None:
        if volume_identity(tree.root) != tree.volume:
            raise DeploymentError(f"来源磁盘身份已改变：{tree.root}")
        current = _scan_tree(tree.root, cancel, None)
        if not _tree_matches(current, tree):
            raise DeploymentError(f"组件来源在预览后发生变化：{tree.root}")

    def _revalidate_component_source(self, item: DeploymentTargetPlan,
                                     cancel: threading.Event | None) -> None:
        if not item.ensure_directory:
            self.revalidate_source(item.source_tree, cancel)
            return
        _cancelled(cancel)
        current = _directory_tree(item.source_path)
        if (current.volume != item.source_tree.volume
                or current.root_snapshot.identity != item.source_tree.root_snapshot.identity):
            raise DeploymentError(f"来源目录身份在预览后发生变化：{item.source_path}")

    def _current_target_path(self, item: DeploymentTargetPlan,
                             created: dict[str, OwnedDirectory] | None = None) -> str | None:
        parts = tuple(os.path.relpath(item.target_path, item.target_root).replace("\\", "/").split("/"))
        current = item.target_root
        for index, part in enumerate(parts):
            found = _find_case_child(current, part)
            if found is None:
                return None
            if index < len(parts) - 1:
                state = _entry_state(found)
                if state is None or state.kind != "dir":
                    raise DeploymentError(f"目标父路径已变成非目录：{found}")
                guard = item.parent_guards[index]
                key = _case_key(guard.desired_path)
                owned = (created or {}).get(key)
                expected = owned.identity if owned else _identity_tuple(guard.snapshot)
                if identity(snapshot(found)) != expected:
                    raise DeploymentError(f"目标父目录身份已改变：{found}")
            current = found
        return current

    def _revalidate_target(self, item: DeploymentTargetPlan,
                           created: dict[str, OwnedDirectory] | None = None) -> None:
        assert_plain_chain(item.target_root)
        if volume_identity(item.target_root) != item.target_volume:
            raise DeploymentError(f"目标磁盘身份已改变：{item.target_root}")
        if identity(snapshot(item.target_root)) != item.target_root_snapshot.identity:
            raise DeploymentError(f"目标仓库目录已被替换：{item.target_root}")
        current_path = self._current_target_path(item, created)
        if item.target_tree is None:
            if current_path is not None:
                raise DeploymentError(f"目标子树在预览后已出现：{current_path}")
        else:
            if current_path is None:
                raise DeploymentError(f"目标子树在预览后消失：{item.target_path}")
            if item.ensure_directory:
                current = _directory_tree(current_path)
                if current.root_snapshot.identity != item.target_tree.root_snapshot.identity:
                    raise DeploymentError(f"目标目录身份在预览后发生变化：{current_path}")
                return
            current = _scan_tree(current_path, None, None)
            if not _tree_matches(current, replace(item.target_tree, root=current_path)):
                raise DeploymentError(f"目标子树在预览后发生变化：{current_path}")

    def _stage_name(self, plan: DeploymentPlan, item: DeploymentTargetPlan, suffix: str) -> str:
        return self._copy_path(item.target_root, plan.batch_id, item.selection_id, suffix)

    @staticmethod
    def _copy_path(root: str | Path, batch_id: str, selection_id: str, suffix: str) -> str:
        name = f"{_OWNED_PREFIX}{batch_id.replace('-', '')}-{selection_id.replace('-', '')}.{suffix}"
        return canonical(os.path.join(root, name))

    def _managed_path(self, batch: JournalBatch, target: JournalTarget, suffix: str) -> str:
        return self._copy_path(managed_backup_dir(self.state_dir), batch.batch_id, target.selection_id, suffix)

    def _restore_path(self, batch: JournalBatch, target: JournalTarget) -> str:
        return self._copy_path(target.target_root, batch.batch_id, target.selection_id, "restore")

    def _copy_to_stage(self, plan: DeploymentPlan, item: DeploymentTargetPlan, stage: str,
                       cancel: threading.Event | None, progress: ProgressCallback) -> None:
        total_bytes, total_files = item.source_tree.total_bytes, len(item.source_tree.files)

        def notify(relative: str, number: int, completed_bytes: int) -> None:
            _emit(progress, "stage", batch_id=plan.batch_id,
                  selection_id=item.selection_id, component_id=item.component_id,
                  target_id=item.target_id, relative_path=relative,
                  completed_files=number, total_files=total_files,
                  completed_bytes=completed_bytes, total_bytes=total_bytes,
                  message="已暂存，正在准备整体验证")

        self._copy_frozen_tree(item.source_tree, stage, cancel, notify if progress else None)
        _emit(progress, "stage", batch_id=plan.batch_id,
              selection_id=item.selection_id, component_id=item.component_id,
              target_id=item.target_id, completed_files=total_files, total_files=total_files,
              completed_bytes=total_bytes, total_bytes=total_bytes,
              message="暂存目录已完成 SHA-256 整体验证")

    def _copy_frozen_tree(self, tree: FrozenTree, stage: str, cancel: threading.Event | None,
                          notify: Callable[[str, int, int], None] | None = None, *,
                          durable: bool = False) -> None:
        self.copy_tree_files(tree, stage, cancel, notify, durable=durable)
        manifest, _ = _manifest_tree(stage, cancel)
        if manifest != tree.manifest():
            raise DeploymentError(f"暂存目录校验不一致：{stage}")

    @staticmethod
    def copy_tree_files(tree: FrozenTree, stage: str, cancel: threading.Event | None,
                        notify: Callable[[str, int, int], None] | None = None, *,
                        durable: bool = False) -> None:
        """Copy from a frozen source. The caller verifies its complete staged tree before publication."""
        directories = [entry for entry in tree.entries if entry.snapshot.kind == "dir"]
        for entry in sorted(directories, key=lambda value: (value.relative_path.count("/"),
                                                             _case_key(value.relative_path))):
            _cancelled(cancel)
            destination = checked_child(stage, entry.relative_path)
            if snapshot(destination) is not None:
                raise DeploymentError(f"暂存目录出现意外项目：{destination}")
            os.mkdir(native(destination))
        completed_bytes = 0
        for number, entry in enumerate(tree.files, 1):
            _cancelled(cancel)
            source = checked_child(tree.root, entry.relative_path)
            destination = checked_child(stage, entry.relative_path)
            if not _entry_matches(_entry_state(source), entry.snapshot):
                raise DeploymentError(f"暂存前来源文件已改变：{entry.relative_path}")
            try:
                with open(native(source), "rb") as input_stream:
                    opened = os.fstat(input_stream.fileno())
                    expected_tuple = (entry.snapshot.size, entry.snapshot.mtime_ns,
                                      entry.snapshot.inode, entry.snapshot.device)
                    if (opened.st_size, opened.st_mtime_ns,
                            opened.st_ino, opened.st_dev) != expected_tuple:
                        raise DeploymentError(f"打开来源文件时内容身份已改变：{entry.relative_path}")
                    with open(native(destination), "xb") as output_stream:
                        copied, digest = copy_stream_and_hash(
                            input_stream,
                            output_stream,
                            entry.snapshot.size,
                            check_cancel=lambda: _cancelled(cancel),
                        )
                        if durable:
                            output_stream.flush()
                            os.fsync(output_stream.fileno())
                    finished = os.fstat(input_stream.fileno())
                    if (finished.st_size, finished.st_mtime_ns,
                            finished.st_ino, finished.st_dev) != expected_tuple:
                        raise DeploymentError(f"复制期间来源文件已改变：{entry.relative_path}")
            except OSError as exc:
                raise DeploymentError(f"暂存文件失败：{entry.relative_path}（{exc}）") from exc
            if copied != entry.snapshot.size or digest != entry.snapshot.sha256:
                raise DeploymentError(f"暂存期间来源内容已改变：{entry.relative_path}")
            staged_state = _entry_state(destination)
            if staged_state is None or staged_state.kind != "file" or staged_state.size != copied:
                raise DeploymentError(f"暂存文件不完整：{entry.relative_path}")
            # The path was just created by this transaction and revalidated as
            # a regular file.  Windows does not implement follow_symlinks=False
            # for os.utime, so use the already-checked extended path directly.
            os.utime(native(destination), ns=(entry.snapshot.mtime_ns, entry.snapshot.mtime_ns))
            if not _entry_matches(_entry_state(source), entry.snapshot):
                raise DeploymentError(f"暂存后来源文件已改变：{entry.relative_path}")
            completed_bytes += copied
            if notify:
                notify(entry.relative_path, number, completed_bytes)

    def _cleanup_stage(self, batch_id: str, record: JournalTarget) -> None:
        if not record.stage_path or snapshot(record.stage_path) is None:
            return
        self._assert_owned_path(batch_id, record, record.stage_path, "stage")
        _remove_owned_tree(record.stage_path, record.deployed_manifest,
                           record.stage_identity, "暂存目录", allow_subset=True,
                           allow_incomplete_files=True)

    def _archive_copy(self, batch: JournalBatch, target: JournalTarget, suffix: str,
                      cancel: threading.Event | None) -> bool:
        if suffix == "backup":
            local, local_id, manifest = target.backup_path, target.backup_identity, target.original_manifest
        else:
            local, local_id, manifest = target.rollback_path, target.rollback_identity, target.preserved_manifest
        if not local or not manifest or local_id is None:
            return False
        field = f"managed_{suffix}"
        copy = getattr(target, field)
        path = self._managed_path(batch, target, suffix)
        self._assert_owned_path(batch.batch_id, target, local, suffix)
        self._validate_target_disk(target)
        local_exists = snapshot(local) is not None
        if not local_exists and (copy is None or copy.ready):
            return False
        root = os.path.dirname(path)
        assert_plain_chain(root)
        root_state = snapshot(root)
        if root_state is None:
            os.mkdir(native(root))
            root_state = snapshot(root)
        assert_plain_chain(root)
        if root_state is None or root_state["kind"] != "dir" or not root_state["inode"]:
            raise DeploymentError("程序备份位置必须是普通目录。")
        root_id = identity(root_state)
        _cancelled(cancel)
        if copy is None:
            if snapshot(path) is not None:
                raise DeploymentError(f"程序备份位置已被未登记内容占用：{path}")
            tree = _assert_manifest(local, manifest, local_id, "待迁移副本")
            same_volume = tree.volume == volume_identity(root)
            if same_volume:
                destination_id = local_id
            else:
                _assert_portable_copy(tree)
                os.mkdir(native(path))
                destination = _entry_state(path)
                if destination is None or destination.kind != "dir":
                    raise DeploymentError(f"无法核验新建的备份目录：{path}")
                destination_id = destination.identity
            copy = ManagedCopy(destination_id, False, batch.updated_at)
            try:
                self.journal.set_target(batch.batch_id, target.selection_id, **{field: copy})
            except JournalError:
                if not same_volume:
                    _remove_owned_tree(path, {"": {"kind": "dir"}}, destination_id, "未登记的备份目录")
                raise
        if not copy.ready:
            if local_exists and copy.identity == local_id:
                if snapshot(path) is not None:
                    raise DeploymentError(f"程序备份位置已被占用：{path}")
                self._validate_target_disk(target)
                _assert_manifest(local, manifest, local_id, "待迁移副本")
                _cancelled(cancel)
                _assert_identity(root, root_id, "程序备份目录")
                _rename_directory(local, path)
            elif local_exists:
                # Retry a registered cross-volume copy. The source remains
                # authoritative until the complete destination is verified.
                tree = _assert_manifest(local, manifest, local_id, "待迁移副本")
                _assert_portable_copy(tree)
                staged = self._read_copy_stage(path, manifest, copy.identity, "未完成的程序备份")
                if staged.manifest() != manifest:
                    if staged.entries:
                        self._reset_copy_stage(staged, manifest, "未完成的程序备份")
                    self._copy_frozen_tree(tree, path, cancel, durable=True)
                _assert_portable_copy(_assert_manifest(local, manifest, local_id, "迁移后原副本"))
            _assert_manifest(path, manifest, copy.identity, "程序备份")
            _assert_identity(root, root_id, "程序备份目录")
            copy = replace(copy, ready=True)
            self.journal.set_target(batch.batch_id, target.selection_id, **{field: copy})
        if snapshot(local) is not None:
            _cancelled(cancel)
            _assert_manifest(path, manifest, copy.identity, "程序备份")
            self._validate_target_disk(target)
            _assert_identity(root, root_id, "程序备份目录")
            observed = _assert_manifest(local, manifest, local_id, "原位置副本", allow_subset=True)
            _assert_portable_copy(observed)
            _remove_owned_tree(local, manifest, local_id, "原位置副本", allow_subset=True, observed=observed)
        return True

    @staticmethod
    def _read_copy_stage(path: str, manifest: dict[str, dict[str, Any]], root_id: tuple,
                         description: str) -> FrozenTree:
        tree = _assert_manifest(path, manifest, root_id, description,
                                allow_subset=True, allow_incomplete_files=True)
        for entry in tree.files:
            expected = manifest[entry.relative_path]
            if (entry.snapshot.size >= expected["size"]
                    and (entry.snapshot.size, entry.snapshot.sha256) != (expected["size"], expected["sha256"])):
                raise DeploymentError(f"{description}包含改变的文件：{entry.relative_path}")
        return tree

    @classmethod
    def _reset_copy_stage(cls, tree: FrozenTree, manifest: dict[str, dict[str, Any]], description: str) -> None:
        # Keep the registered root identity stable over retries. Drop only
        # entries seen under that root and authorized by the stage manifest.
        actual = cls._read_copy_stage(tree.root, manifest, tree.root_snapshot.identity, description)
        if not _tree_matches(actual, tree):
            raise DeploymentError(f"{description}在重试前改变：{tree.root}")
        for entry in actual.files:
            path = checked_child(tree.root, entry.relative_path)
            if not _entry_matches(_entry_state(path), entry.snapshot):
                raise DeploymentError(f"{description}的文件在清理前改变：{path}")
            _unlink_owned_file(path, entry.snapshot)
        for entry in sorted(actual.entries, key=lambda item: -item.relative_path.count("/")):
            if entry.snapshot.kind == "dir":
                path = checked_child(tree.root, entry.relative_path)
                _assert_identity(path, entry.snapshot.identity, description)
                _rmdir_owned(path, entry.snapshot.identity)

    def _archive_batch_locked(self, batch: JournalBatch, cancel: threading.Event | None
                              ) -> BackupMaintenanceResult:
        if batch.status not in _ARCHIVABLE_BATCH_STATUSES:
            return BackupMaintenanceResult()
        self._validate_record(batch, check_disk=False)
        moved, errors = 0, []
        for target in batch.targets:
            for suffix in ("backup", "rollback"):
                _cancelled(cancel)
                try:
                    moved += self._archive_copy(batch, target, suffix, cancel)
                except SyncCancelled:
                    raise
                except (OSError, ValueError, SyncError) as exc:
                    errors.append(f"备份迁移未完成（{batch.batch_id[:8]}）：{exc}")
        return BackupMaintenanceResult(moved, errors=tuple(errors))

    def _expire_backups_locked(self, batch: JournalBatch, cutoff: float,
                               cancel: threading.Event) -> bool:
        if batch.status not in _ARCHIVABLE_BATCH_STATUSES:
            return False
        copies = tuple(copy for target in batch.targets
                       for copy in (target.managed_backup, target.managed_rollback) if copy is not None)
        if not copies or any(not copy.ready or copy.retained_since > cutoff for copy in copies):
            return False
        self._validate_record(batch)
        committed = batch.status == "committed"
        candidates = []
        for target in batch.targets:
            _cancelled(cancel)
            local_paths = [target.backup_path, target.stage_path, target.rollback_path]
            if target.restore_identity:
                local_paths.append(self._restore_path(batch, target))
            # Retention only authorizes removal of the managed copies. A
            # remaining repository artifact must go through migration or recovery.
            if any(path and snapshot(path) is not None for path in local_paths):
                return False
            if committed and target.phase == "committed":
                if target.original_manifest is not None and target.managed_backup is None:
                    raise DeploymentError(f"到期事务缺少已登记的程序备份：{target.target_path}")
            for label, path, manifest, root_id, _ in self._managed_copies(batch, target):
                assert_plain_chain(os.path.dirname(path))
                if snapshot(path) is None:
                    if committed:
                        raise DeploymentError(f"到期事务的程序备份已丢失：{path}")
                    continue
                tree = _assert_manifest(path, manifest, root_id, label, allow_subset=not committed)
                _assert_no_named_streams(tree)
                candidates.append((path, manifest, root_id, tree))
        _cancelled(cancel)
        if committed:
            for target in batch.targets:
                if target.phase == "committed":
                    self._validate_target_disk(target)
                    assert_plain_chain(target.target_path)
                    deployed_id = target.deployed_identity or target.stage_identity
                    if deployed_id is None:
                        raise DeploymentError(f"无法核验到期事务的目标目录身份：{target.target_path}")
                    _assert_identity(target.target_path, deployed_id, "到期事务的部署目录")
            # Expiry opts in to ending verified, successfully installed
            # batches. Record the end before removing the first undo copy.
            self.journal.set_batch(batch.batch_id, status="resolved",
                                   error="已达到用户设置的备份保留期限，结束本次已完成的部署。")
        for path, manifest, root_id, tree in candidates:
            _cancelled(cancel)
            _remove_owned_tree(path, manifest, root_id, "已到期的程序备份", allow_subset=True,
                               observed=tree)
        for target in batch.targets:
            for _, path, _, _, _ in self._managed_copies(batch, target):
                if snapshot(path) is not None:
                    raise DeploymentError(f"仍有事务副本，保留记录：{path}")
        self.journal.discard(batch.batch_id)
        return True

    def maintain_backups(self, retention_days: int | None, cancel: threading.Event,
                         progress: Callable[[Progress], None] | None = None) -> BackupMaintenanceResult:
        if retention_days is not None and (type(retention_days) is not int
                                           or not 1 <= retention_days <= MAX_BACKUP_RETENTION_DAYS):
            raise ValueError("自动清理的保留天数无效。")
        if not self._lock.acquire(blocking=False):
            raise DeploymentError("已有仓库管理任务正在运行。")
        moved, removed, errors = 0, 0, []
        cutoff = time.time() - retention_days * 86_400 if retention_days is not None else None
        try:
            for batch in self.journal.list():
                _cancelled(cancel)
                if batch.status not in _ARCHIVABLE_BATCH_STATUSES:
                    continue
                locks = _InterprocessLockSet(self.state_dir, (t.target_root for t in batch.targets),
                                             (root for t in batch.targets
                                              for root in (t.source_path, t.source_authorization_root)))
                try:
                    locks.acquire()
                    current = self.journal.get(batch.batch_id)
                    archive = self._archive_batch_locked(current, cancel)
                    moved += archive.moved
                    errors.extend(archive.errors)
                    if cutoff is not None and not archive.errors:
                        removed += self._expire_backups_locked(self.journal.get(batch.batch_id), cutoff, cancel)
                except SyncCancelled:
                    raise
                except (OSError, ValueError, SyncError) as exc:
                    errors.append(f"备份维护未完成（{batch.batch_id[:8]}）：{exc}")
                finally:
                    locks.release()
            if progress and (moved or removed):
                progress(Progress("backup_maintenance", f"已集中保存 {moved} 份副本，清除 {removed} 条到期事务。"))
            return BackupMaintenanceResult(moved, removed, tuple(errors))
        finally:
            self._lock.release()

    def _prepare(self, plan: DeploymentPlan, cancel: threading.Event | None,
                 progress: ProgressCallback) -> int:
        changed = [item for item in plan.targets if item.needs_deploy]
        bytes_by_volume: dict[str, int] = {}
        root_by_volume: dict[str, str] = {}
        for item in changed:
            bytes_by_volume[item.target_volume] = bytes_by_volume.get(item.target_volume, 0) + item.source_tree.total_bytes
            root_by_volume[item.target_volume] = item.target_root
        for volume, required in bytes_by_volume.items():
            free = shutil.disk_usage(native(root_by_volume[volume])).free
            if free < required:
                raise DeploymentError(f"目标磁盘暂存空间不足：需要 {required:,} 字节，可用 {free:,} 字节。")
        prepared = 0
        for item in changed:
            _cancelled(cancel)
            self._revalidate_component_source(item, cancel)
            self._revalidate_target(item)
            stage = self._stage_name(plan, item, "stage")
            if snapshot(stage) is not None:
                raise DeploymentError(f"事务暂存路径已存在：{stage}")
            os.mkdir(native(stage))
            stage_state = _entry_state(stage)
            if stage_state is None or stage_state.kind != "dir":
                raise DeploymentError(f"无法建立事务暂存目录：{stage}")
            if volume_identity(stage) != item.target_volume:
                raise DeploymentError(f"事务暂存目录不在目标磁盘上：{stage}")
            try:
                self.journal.set_target(plan.batch_id, item.selection_id,
                                        phase="staging", stage_path=stage,
                                        stage_identity=stage_state.identity)
            except JournalError:
                # The path is not recoverable until path and identity are
                # durably registered together.  This live process may clean
                # its known-empty directory; a crash instead leaves it inert.
                _remove_owned_tree(stage, {"": {"kind": "dir"}},
                                   stage_state.identity, "未登记的暂存目录")
                raise
            self._copy_to_stage(plan, item, stage, cancel, progress)
            self._revalidate_component_source(item, cancel)
            self._revalidate_target(item)
            self.journal.set_target(plan.batch_id, item.selection_id, phase="prepared")
            prepared += 1
        # A single final barrier ensures every source and target still matches
        # the one preview shared by all staged copies before any commit starts.
        seen_sources: set[tuple[bool, str]] = set()
        for item in plan.targets:
            source_key = (item.ensure_directory, _case_key(item.source_path))
            if source_key not in seen_sources:
                self._revalidate_component_source(item, cancel)
                seen_sources.add(source_key)
            self._revalidate_target(item)
        return prepared

    def _append_created_parent(self, batch_id: str, selection_id: str,
                               owned: OwnedDirectory) -> None:
        current = self.journal.get(batch_id)
        target = next(item for item in current.targets if item.selection_id == selection_id)
        values = tuple(item for item in target.created_parents if _case_key(item.path) != _case_key(owned.path))
        self.journal.set_target(batch_id, selection_id, created_parents=values + (owned,))

    def _ensure_parents(self, plan: DeploymentPlan, item: DeploymentTargetPlan,
                        created: dict[str, OwnedDirectory]) -> None:
        for guard in item.parent_guards:
            key = _case_key(guard.desired_path)
            if guard.snapshot is not None:
                _assert_identity(guard.actual_path or guard.desired_path,
                                 guard.snapshot.identity, "目标父目录")
                continue
            owned = created.get(key)
            if owned is not None:
                _assert_identity(owned.path, owned.identity, "本批次创建的父目录")
                continue
            parent = canonical(os.path.dirname(guard.desired_path))
            name = os.path.basename(guard.desired_path)
            if _find_case_child(parent, name) is not None:
                raise DeploymentError(f"目标父目录在预览后已出现：{guard.desired_path}")
            os.mkdir(native(guard.desired_path))
            state = _entry_state(guard.desired_path)
            if state is None or state.kind != "dir":
                raise DeploymentError(f"无法创建目标父目录：{guard.desired_path}")
            owned = OwnedDirectory(guard.desired_path, state.identity)
            created[key] = owned
            try:
                self._append_created_parent(plan.batch_id, item.selection_id, owned)
            except JournalError:
                # Never authorize an identity-less parent.  Remove only this
                # live process's still-empty, identity-checked directory.
                _rmdir_owned(owned.path, owned.identity)
                created.pop(key, None)
                raise

    def _commit_one(self, plan: DeploymentPlan, item: DeploymentTargetPlan,
                    created: dict[str, OwnedDirectory], progress: ProgressCallback,
                    cancel: threading.Event | None, safety_check: Callable[[], None] | None) -> None:
        def check_write() -> None:
            _cancelled(cancel)
            if safety_check is not None:
                safety_check()
            _cancelled(cancel)

        self._revalidate_component_source(item, cancel)
        self._revalidate_target(item, created)
        record = next(target for target in self.journal.get(plan.batch_id).targets
                      if target.selection_id == item.selection_id)
        if not record.stage_path or record.stage_identity is None:
            raise DeploymentError("事务暂存记录不完整。")
        self._assert_owned_path(plan.batch_id, record, record.stage_path, "stage")
        _assert_manifest(record.stage_path, record.deployed_manifest,
                         record.stage_identity, "暂存目录")
        if any(guard.snapshot is None for guard in item.parent_guards):
            check_write()
        self._ensure_parents(plan, item, created)
        current = self._current_target_path(item, created)
        backup: str | None = None
        if item.target_tree is not None:
            if current is None:
                raise DeploymentError(f"提交前目标子树已消失：{item.target_path}")
            target_manifest, target_identity = _manifest_tree(current)
            if (target_manifest != item.target_tree.manifest()
                    or target_identity != item.target_tree.root_snapshot.identity):
                raise DeploymentError(f"提交前目标子树已改变：{current}")
            backup = self._stage_name(plan, item, "backup")
            if snapshot(backup) is not None:
                raise DeploymentError(f"事务备份路径已存在：{backup}")
            self.journal.set_target(plan.batch_id, item.selection_id,
                                    phase="backing_up", backup_path=backup,
                                    backup_identity=item.target_tree.root_snapshot.identity)
            check_write()
            _rename_directory(current, backup)
            backup_manifest, backup_identity = _manifest_tree(backup)
            if (backup_manifest != item.target_tree.manifest()
                    or backup_identity != item.target_tree.root_snapshot.identity):
                raise DeploymentError(f"目标备份切换后校验失败：{backup}")
            self.journal.set_target(plan.batch_id, item.selection_id,
                                    phase="backed_up", backup_identity=backup_identity)
        else:
            if current is not None:
                raise DeploymentError(f"提交前目标子树已出现：{current}")
        self.journal.set_target(plan.batch_id, item.selection_id, phase="installing")
        check_write()
        _rename_directory(record.stage_path, item.target_path)
        deployed_manifest, deployed_identity = _manifest_tree(item.target_path)
        if (deployed_manifest != item.source_tree.manifest()
                or deployed_identity != record.stage_identity):
            raise DeploymentError(f"新部署目录切换后校验失败：{item.target_path}")
        self.journal.set_target(plan.batch_id, item.selection_id,
                                phase="committed", deployed_identity=record.stage_identity)
        _emit(progress, "committed", batch_id=plan.batch_id,
              selection_id=item.selection_id, component_id=item.component_id,
              target_id=item.target_id, message="限定子树已原子切换，旧版本仍保留为事务备份")

    def execute(self, plan: DeploymentPlan, cancel: threading.Event | None = None,
                progress: ProgressCallback = None, *,
                safety_check: Callable[[], None] | None = None,
                rollback_safety_check: Callable[[tuple[str, ...]], None] | None = None) -> DeploymentResult:
        started = time.monotonic()
        if not self._lock.acquire(blocking=False):
            return DeploymentResult(plan.batch_id, "failed", errors=("已有仓库管理任务正在运行。",))
        prepared = committed = rolled_back = 0
        status = "failed"
        errors: list[str] = []
        record_created = False
        process_locks: _InterprocessLockSet | None = None
        try:
            _cancelled(cancel)
            if safety_check is not None:
                safety_check()
            self._validate_plan(plan)
            process_locks = _InterprocessLockSet(
                self.state_dir, (item.target_root for item in plan.targets),
                (root for item in plan.targets
                 for root in (item.source_path, item.source_authorization_root)),
            )
            process_locks.acquire()
            for item in plan.targets:
                self._revalidate_component_source(item, cancel)
                self._revalidate_target(item)
            # Establish/repair a key only under the strict journal rule that no
            # existing authority may depend on invalid bytes, then use the
            # authenticated history as the new-operation gate.
            self.journal.prepare_new_batch()
            pending = tuple(
                batch for batch in self.journal.list()
                if batch.status not in TERMINAL_BATCH_STATUSES
            )
            if pending:
                identifiers = "、".join(batch.batch_id[:8] for batch in pending[:3])
                raise DeploymentError(
                    f"已有待恢复部署批次（{identifiers}），请先撤销或确认保留。"
                )
            record = JournalBatch(
                batch_id=plan.batch_id, label=plan.label, status="preparing",
                # Existing directory-only targets are outside our write/recovery
                # authority. Do not give a synthetic empty manifest to recovery.
                targets=tuple(_journal_target(item) for item in plan.targets
                              if not item.ensure_directory or item.needs_deploy),
                created_at=plan.created_at, updated_at=time.time(),
            )
            self.journal.create(record)
            record_created = True
            prepared = self._prepare(plan, cancel, progress)
            self.journal.set_batch(plan.batch_id, status="prepared")
            _cancelled(cancel)
            if safety_check is not None:
                safety_check()
            self.journal.set_batch(plan.batch_id, status="committing")
            created: dict[str, OwnedDirectory] = {}
            for item in plan.targets:
                if not item.needs_deploy:
                    continue
                _cancelled(cancel)
                self._commit_one(plan, item, created, progress, cancel, safety_check)
                committed += 1
            self.journal.set_batch(plan.batch_id, status="committed")
            status = "success"
            try:
                # Publication of the deployed tree is already complete. A disk
                # or storage fault here leaves an authenticated backup for retry.
                migration = self._archive_batch_locked(self.journal.get(plan.batch_id), cancel)
                errors.extend(migration.errors)
            except SyncCancelled:
                errors.append("备份迁移已暂停，已登记的副本将由下次维护继续处理。")
            except (OSError, ValueError, SyncError) as exc:
                errors.append(f"原副本保留，备份迁移将在下次维护重试：{exc}")
            _emit(progress, "done", batch_id=plan.batch_id,
                  completed_files=committed, total_files=prepared,
                  message="全部限定子树已部署；可确认保留或撤销本批次")
        except SyncCancelled as exc:
            status = "cancelled"
            errors.append(str(exc))
            if record_created:
                _emit(progress, "recovering-deployment", message="正在回滚或安全清理已准备的部署事务。")
                rolled_back, recovery_errors = self._recover_failed_execution(
                    plan.batch_id, str(exc), cancelled=True, safety_check=rollback_safety_check
                )
                errors.extend(recovery_errors)
        except (OSError, ValueError, SyncError) as exc:
            errors.append(str(exc))
            if record_created:
                _emit(progress, "recovering-deployment", message="正在回滚或安全清理已准备的部署事务。")
                rolled_back, recovery_errors = self._recover_failed_execution(
                    plan.batch_id, str(exc), cancelled=False, safety_check=rollback_safety_check
                )
                errors.extend(recovery_errors)
        finally:
            journal_status = ""
            if record_created:
                try:
                    journal_status = self.journal.get(plan.batch_id).status
                except JournalError as exc:
                    errors.append(str(exc))
            if process_locks is not None:
                process_locks.release()
            self._lock.release()
        return DeploymentResult(
            batch_id=plan.batch_id, status=status, journal_status=journal_status,
            prepared_targets=prepared, committed_targets=committed,
            rolled_back_targets=rolled_back, errors=tuple(errors),
            duration_seconds=time.monotonic() - started,
        )

    def _recover_failed_execution(self, batch_id: str, error: str,
                                  *, cancelled: bool,
                                  safety_check: Callable[[tuple[str, ...]], None] | None = None
                                  ) -> tuple[int, list[str]]:
        recovery_errors: list[str] = []
        try:
            record = self.journal.get(batch_id)
            commit_started = record.status in ("committing", "commit_failed") or any(
                target.phase in ("backing_up", "backed_up", "installing", "committed")
                for target in record.targets
            )
            if commit_started:
                # Persist a recovery-required state before attempting rollback.
                # A crash between this write and rollback must never make a
                # partially switched transaction look terminal.
                self.journal.set_batch(
                    batch_id, status="rollback_required", error=error
                )
                result = self._rollback_locked(batch_id, automatic=True, safety_check=safety_check)
                recovery_errors.extend(result.errors)
                return result.rolled_back_targets, recovery_errors
            record = self.journal.set_batch(
                batch_id, status="recovery_required", error=error
            )
            cleaned = 0
            for target in reversed(record.targets):
                if target.stage_path and snapshot(target.stage_path) is not None:
                    self._cleanup_stage(batch_id, target)
                    cleaned += 1
                self.journal.set_target(batch_id, target.selection_id, phase="cancelled" if cancelled else "prepare_failed")
            self.journal.set_batch(
                batch_id, status="cancelled" if cancelled else "prepare_failed"
            )
            return 0, recovery_errors
        except (OSError, SyncError) as exc:
            recovery_errors.append(f"事务恢复未完成：{exc}")
            try:
                self.journal.set_batch(batch_id, status="recovery_required", error=str(exc))
            except JournalError:
                pass
            return 0, recovery_errors

    def get_batch(self, batch_id: str) -> JournalBatch:
        return self.journal.get(batch_id)

    def list_batches(self) -> tuple[JournalBatch, ...]:
        return self.journal.list()

    def _assert_owned_path(self, batch_id: str, target: JournalTarget,
                           path: str, suffix: str) -> None:
        canonical_path = canonical(path)
        try:
            relative = os.path.relpath(canonical_path, target.target_root).replace("\\", "/")
        except ValueError as exc:
            raise DeploymentError("事务日志中的暂存或备份路径越出目标仓库。") from exc
        parts = tuple(relative.split("/"))
        if (len(parts) != 1 or parts[0] in ("", ".", "..") or ":" in parts[0]
                or _path_key(os.path.dirname(canonical_path)) != _path_key(target.target_root)):
            raise DeploymentError("事务日志中的暂存或备份路径越出目标仓库。")
        expected_path = self._copy_path(target.target_root, batch_id, target.selection_id, suffix)
        if _path_key(canonical_path) != _path_key(expected_path):
            raise DeploymentError("事务日志中的暂存或备份路径名称无效。")

    @staticmethod
    def _validate_target_disk(target: JournalTarget) -> None:
        assert_plain_chain(target.target_root)
        if volume_identity(target.target_root) != target.target_volume:
            raise DeploymentError(f"目标磁盘身份已改变：{target.target_root}")
        _assert_identity(target.target_root, target.target_root_identity, "目标仓库")

    def _validate_record(self, batch: JournalBatch, *, check_disk: bool = True) -> None:
        sources = tuple(
            root for target in batch.targets
            for root in (target.source_path, target.source_authorization_root)
        )
        target_roots = tuple(target.target_root for target in batch.targets)
        target_paths = tuple(target.target_path for target in batch.targets)
        self._check_state_location(sources, target_roots)
        for index, target_path in enumerate(target_paths):
            for source_path in sources:
                if (_same_or_contains(source_path, target_path)
                        or _same_or_contains(target_path, source_path)):
                    raise DeploymentError("事务授权中的来源与目标相同或互相包含。")
            for other in target_paths[index + 1:]:
                if (_same_or_contains(target_path, other) or _same_or_contains(other, target_path)):
                    raise DeploymentError("事务授权中的多个目标相同或互相包含。")
        for target in batch.targets:
            try:
                if str(uuid.UUID(target.selection_id)) != target.selection_id:
                    raise ValueError
            except (ValueError, AttributeError) as exc:
                raise DeploymentError("事务日志中的目标编号无效。") from exc
            target_parts = _relative_parts(target.target_relative, field_name="日志目标子目录")
            rebuilt_target = canonical(os.path.join(target.target_root, *target_parts))
            if (_path_key(rebuilt_target) != _path_key(target.target_path)
                    or _path_key(target.target_path) == _path_key(target.target_root)
                    or not _same_or_contains(target.target_root, target.target_path)):
                raise DeploymentError("事务日志中的限定目标越出目标仓库。")
            if Path(target.target_root).parent == Path(target.target_root):
                raise DeploymentError("事务日志中的目标仓库不能是磁盘根目录。")
            allowed_parents = {
                _path_key(canonical(os.path.join(target.target_root, *target_parts[:index])))
                for index in range(1, len(target_parts))
            }
            previous_depth = 0
            seen_parents: set[str] = set()
            for parent in target.created_parents:
                parent_key = _path_key(parent.path)
                try:
                    relative_parent = os.path.relpath(parent.path, target.target_root).replace("\\", "/")
                except ValueError as exc:
                    raise DeploymentError("事务日志中的父目录路径越出目标仓库。") from exc
                parent_parts = tuple(relative_parent.split("/"))
                if (parent_key not in allowed_parents or parent_key in seen_parents
                        or any(part in ("", ".", "..") or ":" in part for part in parent_parts)
                        or len(parent_parts) <= previous_depth
                        or (parent.identity is not None and parent.identity[0] != "dir")):
                    raise DeploymentError("事务日志中的父目录与限定目标不一致。")
                seen_parents.add(parent_key)
                previous_depth = len(parent_parts)
            if check_disk:
                self._validate_target_disk(target)
            for path, suffix in ((target.stage_path, "stage"),
                                 (target.backup_path, "backup"),
                                 (target.rollback_path, "rollback")):
                if path:
                    self._assert_owned_path(batch.batch_id, target, path, suffix)

    def _read_current(self, target: JournalTarget) -> FrozenTree | None:
        parts = _relative_parts(target.target_relative, field_name="日志目标子目录")
        current = target.target_root
        for index, part in enumerate(parts):
            found = _find_case_child(current, part)
            if found is None:
                return None
            if index < len(parts) - 1:
                state = _entry_state(found)
                if state is None or state.kind != "dir":
                    raise DeploymentError(f"事务日志中的目标父级不是普通目录：{found}")
            current = found
        return _scan_tree(current, None, None, hash_files=True)

    @staticmethod
    def _classify_tree(target: JournalTarget, tree: FrozenTree | None) -> str:
        if tree is None:
            return "missing"
        manifest, root_identity = tree.manifest(), tree.root_snapshot.identity
        if (target.original_manifest is not None and manifest == target.original_manifest
                and root_identity in (target.original_identity, target.restore_identity)):
            return "original"
        expected_deployed_identity = target.deployed_identity or target.stage_identity
        if (manifest == target.deployed_manifest and
                (expected_deployed_identity is None or root_identity == expected_deployed_identity)):
            return "deployed"
        return "changed"

    def _classify_current(self, target: JournalTarget) -> tuple[str, str | None]:
        tree = self._read_current(target)
        state = self._classify_tree(target, tree)
        if state == "changed":
            raise DeploymentError(
                f"当前部署目录不再匹配事务快照：{target.target_path}；"
                "请检查恢复方案后选择保全当前内容再回退，或保留现状结束事务。"
            )
        return state, tree.root if tree else None

    def inspect_recovery(self, batch_id: str) -> RecoveryPreview:
        batch = self.journal.get(batch_id)
        details: list[str] = []
        trees: list[tuple[str, FrozenTree | None]] = []
        error = ""
        disk_safe = False
        cleanup_trees: list[FrozenTree] = []
        cleanup_errors: list[str] = []
        try:
            self._validate_record(batch)
            disk_safe = True
            for target in batch.targets:
                tree = self._read_current(target)
                state = self._classify_tree(target, tree)
                label = {"missing": "当前目录缺失", "original": "已是同步前内容",
                         "deployed": "仍是同步结果", "changed": "同步后已有变化"}[state]
                trees.append((target.selection_id, tree))
                details.append(f"{target.target_path}\n  {label}；阶段：{target.phase}")
                if tree and state in {"changed", "deployed"} and batch.status not in TERMINAL_BATCH_STATUSES:
                    details.append(f"  回退将保全当前 {len(tree.files)} 个文件、{tree.total_bytes} 字节至："
                                   f"{self._managed_path(batch, target, 'rollback')}")
            self._preflight_rollback(batch, preserve=dict(trees))
            if batch.status in TERMINAL_BATCH_STATUSES:
                error = "事务已结束；保留的副本可供手动取回，不能覆盖后续任务。"
        except (OSError, ValueError, SyncError) as exc:
            error = str(exc)
        for target in batch.targets:
            for label, path, manifest, root_identity, incomplete in self._transaction_copies(batch, target):
                if path:
                    details.append(f"{label}：{path}")
                    if target.preserved_manifest is not None and label in ("同卷回退保全/隔离", "程序保全副本"):
                        details.append("  可手动清理，集中副本也适用已启用的保留期限。")
                    if disk_safe:
                        try:
                            if snapshot(path) is None:
                                details.append("  该记录位置现已不存在。")
                                continue
                            tree = _assert_manifest(path, manifest, root_identity, label,
                                                    allow_subset=True, allow_incomplete_files=incomplete)
                            cleanup_trees.append(tree)
                            details.append(f"  单独清理将删除 {len(tree.files)} 个文件、"
                                           f"{len(tree.entries) - len(tree.files) + 1} 个目录、"
                                           f"{tree.total_bytes} 字节。")
                        except (OSError, ValueError, SyncError) as exc:
                            cleanup_errors.append(str(exc))
                            details.append(f"  不能自动清理：{exc}")
                    else:
                        cleanup_errors.append("目标磁盘或目录无法验证。")
        if error:
            details.append(f"当前不能自动回退：{error}")
        details.append("保留现状并结束事务：所有仓库目录与副本保持原样，解除本批次阻塞；"
                       "不代表同步成功或已恢复缺失的目录。")
        return RecoveryPreview(batch_id, batch.revision, tuple(trees), tuple(details), error,
                               tuple(cleanup_trees), "\n".join(cleanup_errors))

    def _rollback_path(self, batch: JournalBatch, target: JournalTarget) -> str:
        return target.rollback_path or self._copy_path(target.target_root, batch.batch_id,
                                                       target.selection_id, "rollback")

    def _transaction_copies(self, batch: JournalBatch, target: JournalTarget):
        yield "同卷旧版本", target.backup_path, target.original_manifest or {}, target.backup_identity, False
        yield "暂存", target.stage_path, target.deployed_manifest, target.stage_identity, True
        yield ("同卷回退保全/隔离", target.rollback_path,
               target.preserved_manifest or target.deployed_manifest, target.rollback_identity, False)
        if target.restore_identity is not None:
            yield ("恢复暂存", self._restore_path(batch, target), target.original_manifest or {},
                   target.restore_identity, True)
        yield from self._managed_copies(batch, target)

    def _managed_copies(self, batch: JournalBatch, target: JournalTarget):
        if target.managed_backup is not None:
            yield ("程序备份", self._managed_path(batch, target, "backup"),
                   target.original_manifest, target.managed_backup.identity, False)
        if target.managed_rollback is not None:
            yield ("程序保全副本", self._managed_path(batch, target, "rollback"),
                   target.preserved_manifest, target.managed_rollback.identity, False)

    def _backup_for_restore(self, batch: JournalBatch, target: JournalTarget) -> tuple[str, tuple] | None:
        managed = target.managed_backup
        if managed is not None:
            path = self._managed_path(batch, target, "backup")
            assert_plain_chain(os.path.dirname(path))
            if snapshot(path) is not None and (managed.ready or not target.backup_path
                                               or snapshot(target.backup_path) is None):
                return path, managed.identity
        if target.backup_path and snapshot(target.backup_path) is not None:
            return target.backup_path, target.backup_identity or target.original_identity
        return None

    def _prepare_restore(self, batch: JournalBatch, target: JournalTarget,
                         backup: tuple[str, tuple]) -> tuple[str, tuple]:
        path, backup_id = backup
        manifest = target.original_manifest or {}
        tree = _assert_manifest(path, manifest, backup_id, "恢复前原目标备份")
        if tree.volume == target.target_volume:
            return backup
        _assert_portable_copy(tree)
        stage = self._restore_path(batch, target)
        stage_id = target.restore_identity
        self._validate_target_disk(target)
        if stage_id is None:
            if snapshot(stage) is not None:
                raise DeploymentError(f"恢复暂存位置已被未登记内容占用：{stage}")
            os.mkdir(native(stage))
            stage_id = identity(snapshot(stage))
            if stage_id is None or stage_id[0] != "dir":
                raise DeploymentError(f"恢复暂存目录不安全：{stage}")
            try:
                self.journal.set_target(batch.batch_id, target.selection_id, restore_identity=stage_id)
            except JournalError:
                _remove_owned_tree(stage, {"": {"kind": "dir"}}, stage_id, "未登记的恢复暂存目录")
                raise
        staged = self._read_copy_stage(stage, manifest, stage_id, "恢复暂存目录")
        if staged.manifest() != manifest:
            if staged.entries:
                self._reset_copy_stage(staged, manifest, "恢复暂存目录")
            self._copy_frozen_tree(tree, stage, None, durable=True)
            _assert_manifest(path, manifest, backup_id, "恢复复制后的原目标备份")
        _assert_manifest(stage, manifest, stage_id, "完整恢复暂存目录")
        return stage, stage_id

    def _preflight_rollback(self, batch: JournalBatch, *,
                            preserve: dict[str, FrozenTree | None] | None = None
                            ) -> dict[str, tuple[str, str | None]]:
        self._validate_record(batch)
        states: dict[str, tuple[str, str | None]] = {}
        for target in batch.targets:
            if target.phase in ("unchanged", "rolled_back"):
                states[target.selection_id] = ("original" if target.original_manifest else "missing", None)
                continue
            if target.stage_path and snapshot(target.stage_path) is not None:
                self._assert_owned_path(batch.batch_id, target, target.stage_path, "stage")
                _assert_manifest(target.stage_path, target.deployed_manifest,
                                 target.stage_identity, "事务暂存目录", allow_subset=True,
                                 allow_incomplete_files=True)
            backup = self._backup_for_restore(batch, target)
            if backup:
                _assert_manifest(backup[0], target.original_manifest or {}, backup[1], "事务备份目录")
            rollback_exists = bool(target.rollback_path and snapshot(target.rollback_path) is not None)
            if rollback_exists:
                self._assert_owned_path(batch.batch_id, target, target.rollback_path or "", "rollback")
                _assert_manifest(target.rollback_path or "", target.preserved_manifest or target.deployed_manifest,
                                 target.rollback_identity or target.deployed_identity,
                                 "回滚隔离目录", allow_subset=target.preserved_manifest is None)
            if preserve is not None:
                if target.selection_id not in preserve:
                    raise DeploymentError("恢复预览不完整，请重新检查。")
                expected = preserve[target.selection_id]
                actual = self._read_current(target)
                if ((expected is None) != (actual is None) or
                        (expected is not None and actual is not None and
                         not _tree_matches(actual, expected))):
                    raise DeploymentError(f"恢复预览后目录已变化，请重新检查：{target.target_path}")
                state = self._classify_tree(target, actual)
                current = actual.root if actual else None
                if state == "changed" and actual is not None:
                    if actual.root_snapshot.identity != (target.deployed_identity or target.stage_identity):
                        raise DeploymentError(f"当前目录身份已改变，不能自动回退：{target.target_path}")
                    state = "deployed"
                if state == "deployed" and snapshot(self._rollback_path(batch, target)) is not None:
                    raise DeploymentError(f"回退保全位置已占用：{self._rollback_path(batch, target)}")
            else:
                state, current = self._classify_current(target)
            if target.original_manifest is not None:
                if backup and state not in ("deployed", "missing", "original"):
                    raise DeploymentError(f"无法判断目标恢复状态：{target.target_path}")
                if not backup and state != "original":
                    raise DeploymentError(f"原目标备份不可用，已拒绝删除当前部署：{target.target_path}")
            elif backup:
                raise DeploymentError(f"新增目标不应存在旧目录备份：{target.target_path}")
            elif state not in ("deployed", "missing"):
                raise DeploymentError(f"新增目标已被其他内容替换：{target.target_path}")
            states[target.selection_id] = (state, current)
        return states

    def _remove_created_parents(self, target: JournalTarget) -> tuple[str, ...]:
        residuals: list[str] = []
        for owned in reversed(target.created_parents):
            state = snapshot(owned.path)
            if state is None:
                continue
            if identity(state) != owned.identity or state["kind"] != "dir":
                residuals.append(f"本批次创建的父目录已改变，已保留：{owned.path}")
                continue
            try:
                _rmdir_owned(owned.path, owned.identity)
            except (OSError, SyncError) as exc:
                # Parent cleanup is best-effort after the bounded target has
                # already been restored.  An unregistered child can originate
                # from a crash between mkdir and journal registration; never
                # recurse into it and never keep recovery globally blocked.
                residuals.append(
                    f"本批次创建的父目录不为空或无法证明可删，已保留："
                    f"{owned.path}（{exc}）"
                )
        return tuple(residuals)

    def _rollback_locked(self, batch_id: str, *, automatic: bool = False,
                         preview: RecoveryPreview | None = None,
                         safety_check: Callable[[tuple[str, ...]], None] | None = None) -> DeploymentResult:
        started = time.monotonic()
        batch = self.journal.get(batch_id)
        if batch.status in ("rolled_back", "rolled_back_with_residuals"):
            return DeploymentResult(batch_id, "success", batch.status, rolled_back_targets=0,
                                    errors=batch.errors if batch.status.endswith("residuals") else ())
        if batch.status in {"finalized", "resolved"}:
            return DeploymentResult(batch_id, "failed", batch.status,
                                    errors=("该批次已结束，不能覆盖后续任务；保留的副本可供手动取回。",))
        if preview is not None and (preview.batch_id != batch_id or preview.revision != batch.revision
                                    or not preview.can_rollback):
            return DeploymentResult(batch_id, "failed", batch.status,
                                    errors=("恢复检查已失效，请重新检查所选事务。",))
        preserve = dict(preview.current_trees) if preview is not None else None
        try:
            states = self._preflight_rollback(batch, preserve=preserve)
            if safety_check is not None:
                affected = tuple(dict.fromkeys(
                    target.target_root for target in batch.targets
                    if states[target.selection_id][0] == "deployed"
                    or self._backup_for_restore(batch, target) is not None
                    or target.created_parents
                ))
                safety_check(affected)
        except (OSError, SyncError) as exc:
            try:
                self.journal.set_batch(batch_id, status="rollback_blocked", error=str(exc))
            except JournalError:
                pass
            return DeploymentResult(batch_id, "failed", "rollback_blocked", errors=(str(exc),),
                                    duration_seconds=time.monotonic() - started)
        self.journal.set_batch(batch_id, status="rolling_back")
        restored = 0
        errors: list[str] = []
        try:
            for target in reversed(batch.targets):
                state, current = states[target.selection_id]
                if target.phase in ("unchanged", "rolled_back"):
                    self.journal.set_target(batch_id, target.selection_id, phase="rolled_back")
                    continue
                backup = self._backup_for_restore(batch, target)
                restore = None
                if target.original_manifest is not None and state != "original":
                    if backup is None:
                        raise DeploymentError(f"回退前原备份已消失：{target.target_path}")
                    if safety_check is not None:
                        safety_check((target.target_root,))
                    restore = self._prepare_restore(batch, target, backup)
                rollback_path = self._rollback_path(batch, target)
                if snapshot(rollback_path) is not None:
                    self._assert_owned_path(batch.batch_id, target, rollback_path, "rollback")
                moved_current = snapshot(rollback_path) is not None
                authorized_rollback_identity = (
                    target.rollback_identity
                    or target.deployed_identity
                    or target.stage_identity
                )
                preserved_manifest = target.preserved_manifest
                if state == "deployed" and current is not None:
                    if moved_current:
                        raise DeploymentError(f"回滚隔离路径已存在：{rollback_path}")
                    if authorized_rollback_identity is None:
                        raise DeploymentError("回滚隔离目录缺少已认证身份。")
                    # Repeat the observed tree check immediately before moving
                    # it. Newly changed content never becomes deletion authority.
                    self._validate_record(batch)
                    if preserve is not None:
                        observed = preserve[target.selection_id]
                        if observed is None:
                            raise DeploymentError("恢复预览缺少当前目录。")
                        current_tree = self._read_current(target)
                        if current_tree is None or not _tree_matches(current_tree, observed):
                            raise DeploymentError(f"回退前目录又有变化，请重新检查：{current}")
                        preserved_manifest = observed.manifest()
                        authorized_rollback_identity = observed.root_snapshot.identity
                    else:
                        _assert_manifest(current, target.deployed_manifest,
                                         authorized_rollback_identity, "回退前当前目录")
                    self.journal.set_target(batch_id, target.selection_id,
                                            phase="rollback_moving_deployed",
                                            rollback_path=rollback_path,
                                            rollback_identity=authorized_rollback_identity,
                                            preserved_manifest=preserved_manifest)
                    if safety_check is not None:
                        safety_check((target.target_root,))
                    _rename_directory(current, rollback_path)
                    moved_current = True
                    _assert_identity(
                        rollback_path, authorized_rollback_identity, "回滚隔离目录"
                    )
                if restore is not None:
                    restore_path, restore_id = restore
                    self._validate_record(batch)
                    if snapshot(target.target_path) is not None:
                        raise DeploymentError(f"恢复位置已经出现内容，已保留两份副本：{target.target_path}")
                    _assert_manifest(restore_path, target.original_manifest,
                                     restore_id,
                                     "恢复前原目标备份")
                    if safety_check is not None:
                        safety_check((target.target_root,))
                    try:
                        _rename_directory(restore_path, target.target_path)
                    except OSError:
                        if moved_current and snapshot(target.target_path) is None:
                            _rename_directory(rollback_path, target.target_path)
                        raise
                    _assert_manifest(target.target_path, target.original_manifest,
                                     restore_id, "已恢复的原目标")
                if moved_current and snapshot(rollback_path) is not None and preserved_manifest is None:
                    if authorized_rollback_identity is None:
                        raise DeploymentError("回滚隔离目录缺少已认证身份。")
                    _remove_owned_tree(rollback_path, target.deployed_manifest,
                                       authorized_rollback_identity, "回滚隔离目录",
                                       allow_subset=True)
                if target.stage_path and snapshot(target.stage_path) is not None:
                    self._cleanup_stage(batch.batch_id, target)
                if safety_check is not None and target.created_parents:
                    safety_check((target.target_root,))
                target_residuals = self._remove_created_parents(target)
                if preserved_manifest is not None:
                    target_residuals += ("回退前的当前内容已完整保全，副本位置见事务详情。",)
                self.journal.set_target(batch_id, target.selection_id,
                                        phase="rolled_back", rollback_path=rollback_path if preserved_manifest is not None else None,
                                        rollback_identity=authorized_rollback_identity if preserved_manifest is not None else None,
                                        residuals=target.residuals + target_residuals)
                restored += 1
            completed = self.journal.get(batch_id)
            residuals = tuple(
                warning for target in completed.targets for warning in target.residuals
            )
            terminal_status = (
                "rolled_back_with_residuals" if residuals else "rolled_back"
            )
            self.journal.set_batch(
                batch_id, status=terminal_status,
                error="\n".join(residuals) if residuals else None,
            )
            try:
                migration = self._archive_batch_locked(self.journal.get(batch_id), None)
                residuals += migration.errors
            except (OSError, ValueError, SyncError) as exc:
                residuals += (f"回退副本迁移将在下次维护重试：{exc}",)
            return DeploymentResult(batch_id, "success", terminal_status,
                                    rolled_back_targets=restored,
                                    errors=tuple(residuals),
                                    duration_seconds=time.monotonic() - started)
        except (OSError, SyncError) as exc:
            errors.append(f"回滚未完成：{exc}")
            try:
                self.journal.set_batch(batch_id, status="rollback_required", error=str(exc))
            except JournalError:
                pass
            return DeploymentResult(batch_id, "failed", "rollback_required",
                                    rolled_back_targets=restored, errors=tuple(errors),
                                    duration_seconds=time.monotonic() - started)

    def rollback(self, batch_id: str, *, preview: RecoveryPreview | None = None,
                 safety_check: Callable[[tuple[str, ...]], None] | None = None) -> DeploymentResult:
        if not self._lock.acquire(blocking=False):
            return DeploymentResult(batch_id, "failed", errors=("已有仓库管理任务正在运行。",))
        process_locks: _InterprocessLockSet | None = None
        try:
            try:
                batch = self.journal.get(batch_id)
                process_locks = _InterprocessLockSet(
                    self.state_dir, (target.target_root for target in batch.targets),
                    (root for target in batch.targets
                     for root in (target.source_path, target.source_authorization_root)),
                )
                process_locks.acquire()
                return self._rollback_locked(batch_id, preview=preview, safety_check=safety_check)
            except (OSError, ValueError, SyncError) as exc:
                return DeploymentResult(batch_id, "failed", errors=(str(exc),))
        finally:
            if process_locks is not None:
                process_locks.release()
            self._lock.release()

    def resolve(self, batch_id: str, *, expected_revision: int) -> DeploymentResult:
        """Accept the present situation without touching any repository bytes.

        This is an explicit end to automatic recovery, not proof of successful
        deployment. Authenticated history and all copies remain available.
        """
        if not self._lock.acquire(blocking=False):
            return DeploymentResult(batch_id, "failed", errors=("已有仓库管理任务正在运行。",))
        locks: _InterprocessLockSet | None = None
        try:
            batch = self.journal.get(batch_id)
            locks = _InterprocessLockSet(self.state_dir, (), ())
            locks.acquire()
            batch = self.journal.get(batch_id)
            self._validate_record(batch, check_disk=False)
            if batch.status in TERMINAL_BATCH_STATUSES:
                return DeploymentResult(batch_id, "success", batch.status)
            if batch.revision != expected_revision:
                raise DeploymentError("事务在检查后已改变，请重新检查并确认。")
            self.journal.set_batch(batch_id, status="resolved", error=(
                "用户已选择保留现状并结束事务：未更改仓库或删除副本；"
                "未完成的同步/回退不再自动继续，保留副本供手动取回。"
            ))
            return DeploymentResult(batch_id, "success", "resolved")
        except (OSError, ValueError, SyncError) as exc:
            return DeploymentResult(batch_id, "failed", errors=(str(exc),))
        finally:
            if locks is not None:
                locks.release()
            self._lock.release()

    def _cleanup_resolved(self, batch: JournalBatch,
                          preview: RecoveryPreview | None = None) -> DeploymentResult:
        """Delete only authenticated old copies; a failure never reopens recovery."""
        self._validate_record(batch)
        if preview is not None and (preview.batch_id != batch.batch_id or
                                    preview.revision != batch.revision or preview.cleanup_error):
            raise DeploymentError("备份清理检查已失效，请重新检查所选事务。")
        candidates = []
        observed = {tree.root: tree for tree in preview.cleanup_trees} if preview is not None else {}
        for target in batch.targets:
            for label, path, manifest, root_identity, incomplete in self._transaction_copies(batch, target):
                if target.preserved_manifest is not None and label in ("同卷回退保全/隔离", "程序保全副本"):
                    continue
                if path and snapshot(path) is not None:
                    tree = _assert_manifest(path, manifest, root_identity, "待清理事务副本",
                                            allow_subset=True, allow_incomplete_files=incomplete)
                    if preview is not None and (path not in observed or not _tree_matches(tree, observed[path])):
                        raise DeploymentError(f"清理预览后副本已变化，请重新检查：{path}")
                    candidates.append((path, manifest, root_identity, incomplete))
        # Full preflight first, then per-tree checks again at deletion time.
        for path, manifest, root_identity, incomplete in candidates:
            self._validate_record(batch)
            _remove_owned_tree(path, manifest, root_identity, "待清理事务副本",
                               allow_subset=True, allow_incomplete_files=incomplete,
                               observed=observed.get(path))
        self.journal.set_batch(batch.batch_id, error=(
            "已清理可认证的事务备份；仓库现状和回退时保全的内容保持不变。"
        ))
        return DeploymentResult(batch.batch_id, "success", "resolved",
                                committed_targets=len(candidates))

    def finalize(self, batch_id: str, *, preview: RecoveryPreview | None = None) -> DeploymentResult:
        started = time.monotonic()
        if not self._lock.acquire(blocking=False):
            return DeploymentResult(batch_id, "failed", errors=("已有仓库管理任务正在运行。",))
        cleaned = 0
        batch: JournalBatch | None = None
        locked = False
        process_locks: _InterprocessLockSet | None = None
        try:
            batch = self.journal.get(batch_id)
            process_locks = _InterprocessLockSet(
                self.state_dir, (target.target_root for target in batch.targets),
                (root for target in batch.targets
                 for root in (target.source_path, target.source_authorization_root)),
            )
            process_locks.acquire()
            locked = True
            batch = self.journal.get(batch_id)
            if batch.status == "finalized":
                return DeploymentResult(batch_id, "success", "finalized")
            if batch.status == "resolved":
                return self._cleanup_resolved(batch, preview)
            if batch.status not in ("committed", "finalizing", "finalize_required"):
                raise DeploymentError("只有完整提交的批次才能确认保留。")
            self._validate_record(batch)
            # A backup may only be discarded while its live target is still
            # the authenticated deployment installed by this batch.  Keep the
            # same requirement for retries from ``finalizing``: partial backup
            # cleanup does not authorize finalizing a missing/replaced target.
            for target in batch.targets:
                if target.phase == "finalized":
                    continue
                if target.phase not in ("unchanged", "committed", "finalizing"):
                    raise DeploymentError(
                        f"目标尚未完整提交，无法确认保留：{target.target_path}"
                    )
                current_state, _ = self._classify_current(target)
                expected_state = "original" if target.phase == "unchanged" else "deployed"
                if current_state != expected_state:
                    raise DeploymentError(
                        "当前目标不是本批次已认证的部署快照，拒绝清理备份："
                        f"{target.target_path}"
                    )
            # Validate every cleanup candidate before removing the first one.
            candidates = {}
            for target in batch.targets:
                if target.phase == "finalized":
                    continue
                backup = self._backup_for_restore(batch, target)
                if target.original_manifest is not None and target.phase == "committed":
                    if backup is None:
                        raise DeploymentError(f"事务备份已丢失，无法安全确认：{target.target_path}")
                    _assert_manifest(backup[0], target.original_manifest, backup[1], "事务备份目录")
                copies = []
                for label, path, manifest, root_identity, _ in self._transaction_copies(batch, target):
                    if label in ("同卷旧版本", "程序备份", "暂存") and path and snapshot(path) is not None:
                        _assert_manifest(path, manifest, root_identity, label,
                                         allow_subset=target.phase == "finalizing" or
                                         (label == "同卷旧版本" and bool(target.managed_backup and target.managed_backup.ready)))
                        copies.append((path, manifest, root_identity))
                candidates[target.selection_id] = copies
            self.journal.set_batch(batch_id, status="finalizing")
            for target in batch.targets:
                if target.phase == "finalized":
                    continue
                self.journal.set_target(batch_id, target.selection_id, phase="finalizing")
                for path, manifest, root_identity in candidates[target.selection_id]:
                    _remove_owned_tree(path, manifest, root_identity, "事务副本", allow_subset=True)
                    cleaned += 1
                self.journal.set_target(batch_id, target.selection_id, phase="finalized")
            self.journal.set_batch(batch_id, status="finalized")
            return DeploymentResult(batch_id, "success", "finalized",
                                    committed_targets=cleaned,
                                    duration_seconds=time.monotonic() - started)
        except (OSError, ValueError, SyncError) as exc:
            # Invalid actions and failed optional cleanup cannot convert an
            # already terminal transaction back into a global write blocker.
            failed_status = (batch.status if batch is not None and
                             batch.status in TERMINAL_BATCH_STATUSES else "finalize_required")
            try:
                if locked:
                    self.journal.set_batch(batch_id, status=failed_status, error=str(exc))
            except JournalError:
                pass
            return DeploymentResult(batch_id, "failed", failed_status,
                                    committed_targets=cleaned, errors=(str(exc),),
                                    duration_seconds=time.monotonic() - started)
        finally:
            if process_locks is not None:
                process_locks.release()
            self._lock.release()

    def clear_transaction(self, batch_id: str, *, preview: RecoveryPreview) -> DeploymentResult:
        """Explicitly delete all authenticated copies and then the ended record."""
        if not self._lock.acquire(blocking=False):
            return DeploymentResult(batch_id, "failed", errors=("已有仓库管理任务正在运行。",))
        locks = None
        try:
            batch = self.journal.get(batch_id)
            locks = _InterprocessLockSet(self.state_dir, (t.target_root for t in batch.targets), ())
            locks.acquire()
            batch = self.journal.get(batch_id)
            if batch.status not in TERMINAL_BATCH_STATUSES:
                raise DeploymentError("请先保留现状结束事务或完成回退，再清除。")
            if preview.batch_id != batch_id or preview.revision != batch.revision or preview.cleanup_error:
                raise DeploymentError("清除预览已失效，请重新检查。")
            self._validate_record(batch)
            observed = {tree.root: tree for tree in preview.cleanup_trees}
            candidates = []
            for target in batch.targets:
                for _, path, manifest, root_identity, incomplete in self._transaction_copies(batch, target):
                    if path and snapshot(path) is not None:
                        tree = _assert_manifest(path, manifest, root_identity, "待清除事务副本",
                                                allow_subset=True, allow_incomplete_files=incomplete)
                        if path not in observed or not _tree_matches(tree, observed[path]):
                            raise DeploymentError(f"检查后副本发生变化，请重新检查：{path}")
                        candidates.append((path, manifest, root_identity, incomplete))
            for path, manifest, root_identity, incomplete in candidates:
                self._validate_record(batch)
                _remove_owned_tree(path, manifest, root_identity, "待清除事务副本",
                                   allow_subset=True, allow_incomplete_files=incomplete,
                                   observed=observed[path])
            # Never forget an unexpected/reappearing copy; retain the record for retry.
            for target in batch.targets:
                for _, path, _, _, _ in self._transaction_copies(batch, target):
                    if path and snapshot(path) is not None:
                        raise DeploymentError(f"仍有事务副本，保留记录：{path}")
            self.journal.discard(batch_id)
            return DeploymentResult(batch_id, "success", "discarded")
        except (OSError, ValueError, SyncError) as exc:
            return DeploymentResult(batch_id, "failed", errors=(str(exc),))
        finally:
            if locks is not None:
                locks.release()
            self._lock.release()
