"""Build a new vault from the .comSync preset and publish it in one rename."""
from __future__ import annotations

import ctypes
import hashlib
import ntpath
import os
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..models import Progress, SyncCancelled, SyncError
from ..paths import (canonical, checked_child, existing_anchor, hold_windows_directory,
                     identity, native, overlapping_roots, snapshot, validate_state_separation)
from .comsync import components, source_root
from .comsync_targets import DirectoryBinding
from .deployment import (DeploymentEngine, _find_case_child, _remove_owned_tree, _scan_tree,
                         resolve_component_source)
from .recovery import require_recovery_clear


_BASIC_DIRECTORIES = (".obsidian", "File/Note", "File/Attachment", "File/Templater")
_BASIC_FILES = {
    ".obsidian/app.json": b'{\n  "newFileLocation": "folder",\n  "newFileFolderPath": "File/Note",\n'
                          b'  "attachmentFolderPath": "File/Attachment"\n}\n',
    ".obsidian/templates.json": b'{\n  "folder": "File/Templater"\n}\n',
}


def _valid_part(value: str) -> None:
    if (not value or value in (".", "..") or "/" in value or "\\" in value or ":" in value
            or ntpath.isreserved(value) or len(value.encode("utf-16-le")) > 510):
        raise SyncError(f"请输入有效的 Windows 文件夹名称：{value!r}")
    if value.casefold() in {".obsidian", ".trash"} or value.casefold().startswith(".obmanage-deploy-"):
        raise SyncError(f"不能在配置、回收站或程序暂存目录内新建仓库：{value}")


@dataclass(frozen=True)
class NewVaultRequest:
    root: str
    subfolder: str
    name: str
    source: str = ""
    selected: tuple[str, ...] = ()

    def destination(self) -> Path:
        if not self.root or not Path(self.root).is_absolute():
            raise SyncError("请选择总仓库位置。")
        root = Path(self.root)
        for part in root.parts[1:]:
            _valid_part(part)
        if not self.name:
            raise SyncError("请输入新仓库名称。")
        _valid_part(self.name)
        folders = self.subfolder.replace("\\", "/").split("/") if self.subfolder else []
        for part in folders:
            _valid_part(part)
        return Path(canonical(root)).joinpath(*folders, self.name)


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise SyncCancelled("已取消新建仓库。")


def _publish(stage: str, target: str) -> None:
    """An existing directory, even an empty one created concurrently, must win."""
    try:
        if os.name == "nt":
            os.rename(native(stage), native(target))
        else:
            # Ordinary POSIX rename would silently replace an empty directory.
            libc = ctypes.CDLL(None, use_errno=True)
            if hasattr(libc, "renameat2"):
                result = libc.renameat2(-100, os.fsencode(stage), -100, os.fsencode(target), 1)
            elif hasattr(libc, "renamex_np"):
                result = libc.renamex_np(os.fsencode(stage), os.fsencode(target), 4)
            else:
                raise SyncError("当前文件系统不支持独占发布新目录。")
            if result:
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code), target)
    except FileExistsError as exc:
        raise SyncError(f"同名文件夹或文件已存在：{target}") from exc


def create_vault(request: NewVaultRequest, state_dir: str | Path, cancel=None, progress=None) -> str:
    return publish_vault(request, state_dir, cancel, progress).path


def publish_vault(request: NewVaultRequest, state_dir: str | Path, cancel=None, progress=None) -> DirectoryBinding:
    destination = request.destination()
    source = str(source_root(request.source)) if request.source else ""
    if source and not Path(source).is_absolute():
        raise SyncError("组件来源必须是完整的目录路径。")
    validate_state_separation(state_dir, [request.root, source])
    require_recovery_clear(state_dir)
    _cancelled(cancel)
    anchor = DirectoryBinding.capture(existing_anchor(str(destination.parent)))
    bindings = [anchor]
    collection = canonical(request.root)
    if collection != anchor.path and snapshot(collection) is not None:
        bindings.append(DirectoryBinding.capture(collection))
    # The first missing folder is the publication point. Missing subfolders and
    # the vault become visible together and disappear together on cancellation.
    tail = destination.relative_to(anchor.path).parts
    publish_to = str(Path(anchor.physical, tail[0]))
    vault_path = str(Path(anchor.physical, *tail))
    if _find_case_child(anchor.physical, tail[0]) is not None:
        raise SyncError(f"同名文件夹或文件已存在：{publish_to}")
    preset = DirectoryBinding.capture(source) if source else None
    if preset and overlapping_roots((os.path.normcase(preset.physical), os.path.normcase(vault_path))):
        raise SyncError("新仓库和配置来源不能相同或互相包含。")
    if preset:
        bindings.append(preset)

    def report(phase, message):
        if progress:
            progress(Progress(phase, message=message))

    report("prepare", "正在核对初始组件…")
    directories = set(_BASIC_DIRECTORIES if not preset else (".obsidian",))
    files = {} if preset else _BASIC_FILES
    trees = {}
    if preset:
        for component in components(request.source, request.selected):
            _cancelled(cancel)
            directories.add(component.destination)
            if not component.ensure_directory:
                origin, _ = resolve_component_source(component)
                trees[component.destination] = _scan_tree(origin, cancel, progress)

    # All names eligible for creation or cleanup come from the frozen preset.
    prefix = "/".join(tail[1:])
    def inside(name):
        return "/".join(part for part in (prefix, name) if part)

    parents = {""}
    for directory in directories:
        parts = inside(directory).split("/")
        parents.update("/".join(parts[:end]) for end in range(1, len(parts) + 1))
    manifest = {name: {"kind": "dir"} for name in parents}
    for name, contents in files.items():
        manifest[inside(name)] = {"kind": "file", "size": len(contents),
                                  "sha256": hashlib.sha256(contents).hexdigest()}
    for directory, tree in trees.items():
        for name, entry in tree.manifest().items():
            if name:
                manifest[inside(directory + "/" + name)] = entry

    stage = str(Path(anchor.physical, ".obmanage-deploy-create-" + uuid.uuid4().hex))
    stage_id = None
    copies_complete = False
    with ExitStack() as pins:
        if os.name == "nt" and anchor.identity[2]:
            pins.enter_context(hold_windows_directory(anchor.physical, anchor.identity))
        try:
            if not all(binding.matches() for binding in bindings):
                raise SyncError("总仓库位置或组件来源已改变，请重新新建。")
            with ExitStack() as stage_pin:
                if os.name == "nt":
                    stage_id = stage_pin.enter_context(hold_windows_directory(stage, create=True))
                else:
                    os.mkdir(native(stage))
                    stage_id = identity(snapshot(stage))
                for parent in sorted(parents - {""}, key=lambda p: (p.count("/"), p)):
                    _cancelled(cancel)
                    os.mkdir(native(checked_child(stage, parent)))
                for name, contents in files.items():
                    with open(native(checked_child(stage, inside(name))), "xb") as stream:
                        stream.write(contents)
                for directory, tree in trees.items():
                    report("stage", f"正在配置 {directory}…")
                    DeploymentEngine.copy_tree_files(tree, checked_child(stage, inside(directory)), cancel)
                copies_complete = True
                report("verify", "正在校验新仓库…")
                for tree in trees.values():
                    DeploymentEngine.revalidate_source(tree, cancel)
                verified = _scan_tree(stage, cancel)
                if verified.root_snapshot.identity != stage_id or verified.manifest() != manifest:
                    raise SyncError("新仓库暂存内容与初始配置不一致。")
                vault_id = (next(item.snapshot.identity for item in verified.entries if item.relative_path == prefix)
                            if prefix else stage_id)
                require_recovery_clear(state_dir)
            if not all(binding.matches() for binding in bindings) or identity(snapshot(stage)) != stage_id:
                raise SyncError("目录或磁盘在新建期间已改变。")
            if _find_case_child(anchor.physical, tail[0]) is not None:
                raise SyncError(f"新建期间出现同名项目：{publish_to}")
            _cancelled(cancel)
            _publish(stage, publish_to)
            stage_id = None
        finally:
            if stage_id is not None:
                if not anchor.matches():
                    raise SyncError(f"暂存位置已改变，保留本轮暂存目录：{stage}")
                _remove_owned_tree(stage, manifest, stage_id, "新仓库暂存目录",
                                   allow_subset=True, allow_incomplete_files=not copies_complete)
    published = canonical(vault_path)
    return DirectoryBinding(published, published, vault_id, anchor.volume)
