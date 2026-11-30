from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from threading import Barrier, Event

import pytest

from obmanage.management import create_vault as creation
from obmanage.management.catalog import discover_vaults
from obmanage.management.create_vault import NewVaultRequest, create_vault
from obmanage.models import SyncCancelled, SyncError


def put(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.fixture
def request_args(tmp_path):
    base = tmp_path.resolve()
    collection = base / "collection"
    collection.mkdir()
    return NewVaultRequest(str(collection), "", "新笔记"), base / "state"


@pytest.fixture
def preset(tmp_path):
    root = tmp_path.resolve() / "preset"
    for name in (".claude/rules.md", ".claudian/app.json", ".obsidian/plugins/demo/data.json",
                 "File/Templater/欢迎.md", "File/Note/old.md", "File/Attachment/old.jpg",
                 "File/Other/test", "欢迎.md", "账本.md"):
        put(root, name, name.encode())
    (root / ".obsidian" / "empty").mkdir()
    return root


@pytest.mark.parametrize(("group", "existing"), [("", True), ("工作/项目", True), ("新建/多级", False)])
def test_create_basic_vault_at_each_location(request_args, group, existing):
    request, state = request_args
    collection = Path(request.root)
    if existing:
        (collection / group).mkdir(parents=True, exist_ok=True)
    vault = Path(create_vault(replace(request, subfolder=group), state))
    assert vault == collection / group / request.name
    assert set(vault.iterdir()) == {vault / ".obsidian", vault / "File"}
    cfg = json.loads((vault / ".obsidian/app.json").read_text())
    assert (vault / cfg["newFileFolderPath"]).is_dir()
    assert (vault / cfg["attachmentFolderPath"]).is_dir()
    templates = json.loads((vault / ".obsidian/templates.json").read_text())
    assert (vault / templates["folder"]).is_dir()
    assert [row.path for row in discover_vaults(collection).vaults] == [str(vault)]
    assert not list(collection.rglob(".obmanage-deploy-*"))


def test_new_collection_and_long_nested_path_are_published_together(request_args):
    request, state = request_args
    root = Path(request.root) / "尚未存在"
    group = "/".join("月度笔记" * 8 + str(i) for i in range(8))
    vault = Path(create_vault(replace(request, root=str(root), subfolder=group), state))
    assert len(str(vault)) > 260
    assert (vault / ".obsidian/app.json").is_file() and not (vault / "欢迎.md").exists()


def test_selected_components_match_comsync_and_welcome_scope(request_args, preset):
    request, state = request_args
    request = replace(request, source=str(preset), selected=("claude", "claudian", "obsidian", "templater", "file"))
    vault = Path(create_vault(request, state))
    actual = {p.relative_to(vault).as_posix() for p in vault.rglob("*") if p.is_file()}
    assert actual == {".claude/rules.md", ".claudian/app.json", ".obsidian/plugins/demo/data.json",
                      "File/Templater/欢迎.md"}
    for name in actual:
        assert (vault / name).read_bytes() == (preset / name).read_bytes()
    assert (vault / ".obsidian/empty").is_dir()
    assert all(not list((vault / "File" / n).iterdir()) for n in ("Note", "Attachment"))
    assert (preset / "欢迎.md").read_bytes() == "欢迎.md".encode()
    assert not (vault / "欢迎.md").exists()
    assert [row.path for row in discover_vaults(request.root).vaults] == [str(vault)]


@pytest.mark.parametrize("selected", [(), ("claude",), ("file",), ("templater",)])
def test_only_chosen_components_are_installed(request_args, preset, selected):
    request, state = request_args
    vault = Path(create_vault(replace(request, source=str(preset / ".obsidian"), selected=selected), state))
    assert not list((vault / ".obsidian").iterdir())
    assert (vault / ".claude/rules.md").is_file() == ("claude" in selected)
    assert (vault / "File/Note").is_dir() == ("file" in selected)
    assert (vault / "File/Templater/欢迎.md").is_file() == bool({"templater", "file"} & set(selected))


@pytest.mark.parametrize(("name", "group"), [
    ("", ""), ("../old", ""), ("A\\B", ""), ("CON.txt", ""), ("LPT¹", ""), ("name.", ""),
    ("tail ", ""), ("h:x", ""), ("a*b", ""), (".obsidian", ""), ("a" * 256, ""),
    ("vault", "../outside"), ("vault", "group/../work"), ("vault", r"C:\elsewhere"),
    ("vault", "/abs"), ("vault", r"\\server\share"), ("vault", ".trash/a"),
    ("vault", ".OBMANAGE-DEPLOY-dir"), ("vault", "a//b"),
])
def test_invalid_windows_names_and_subfolders_are_zero_write(request_args, name, group):
    request, state = request_args
    with pytest.raises(SyncError):
        create_vault(replace(request, name=name, subfolder=group), state)
    assert not list(Path(request.root).iterdir())


def test_conflicts_never_touch_existing_directory_or_file(request_args):
    request, state = request_args
    root = Path(request.root)
    put(root / request.name, "欢迎.md", b"personal")
    with pytest.raises(SyncError, match="同名"):
        create_vault(request, state)
    assert (root / request.name / "欢迎.md").read_bytes() == b"personal"
    put(root, "Other", b"keep")
    with pytest.raises(SyncError, match="同名"):
        create_vault(replace(request, name="OTHER"), state)
    assert (root / "Other").read_bytes() == b"keep"


def test_bad_component_and_state_overlap_do_not_leave_a_vault(request_args, preset):
    request, state = request_args
    (preset / ".claude" / "rules.md").unlink()
    (preset / ".claude").rmdir()
    with pytest.raises(SyncError, match="组件来源子目录不存在"):
        create_vault(replace(request, source=str(preset), selected=("obsidian", "claude")), state)
    with pytest.raises(SyncError, match="分离"):
        create_vault(request, Path(request.root) / "state")
    with pytest.raises(SyncError, match="来源"):
        create_vault(replace(request, root=str(preset), source=str(preset), selected=("obsidian",)), state)
    assert not list(Path(request.root).iterdir())


@pytest.mark.parametrize("link_at", ["parent", "component"])
def test_links_are_rejected_without_touching_destination(request_args, preset, link_at):
    request, state = request_args
    collection = Path(request.root)
    other = collection.parent / "outside"
    other.mkdir()
    link = collection / "alias" if link_at == "parent" else preset / ".obsidian/alias"
    try:
        link.symlink_to(other, target_is_directory=True)
    except OSError as exc:
        pytest.skip(str(exc))
    with pytest.raises(SyncError, match="链接|特殊"):
        create_vault(replace(request, subfolder="alias" if link_at == "parent" else "",
                             source=str(preset), selected=("obsidian",)), state)
    assert not list(other.iterdir())
    assert not (collection / request.name).exists()


@pytest.mark.parametrize("issue", ["cancel", "source_changed", "bad_copy", "unknown_entry"])
def test_incomplete_creation_is_never_published(request_args, preset, issue):
    request, state = request_args
    collection = Path(request.root)
    cancel = Event()
    def intervene(event):
        if event.phase == "verify":
            stage, = collection.glob(".obmanage-deploy-create-*")
            assert not discover_vaults(collection).vaults
            if issue == "cancel":
                cancel.set()
            elif issue == "source_changed":
                put(preset, ".obsidian/added.json", b"x")
            elif issue == "bad_copy":
                put(stage / request.name, ".obsidian/plugins/demo/data.json", b"bad")
            else:
                put(stage, "other.md", b"external")
    with pytest.raises((SyncCancelled, SyncError)):
        create_vault(replace(request, subfolder="new", source=str(preset), selected=("obsidian",)),
                     state, cancel, intervene)
    assert not (collection / "new").exists()
    if issue == "unknown_entry":
        assert next(collection.glob(".obmanage-deploy-*/other.md")).read_bytes() == b"external"
    elif issue == "bad_copy":
        assert next(collection.rglob("data.json")).read_bytes() == b"bad"
    else:
        assert not list(collection.iterdir())


@pytest.mark.parametrize("group", ["", "new/sub"])
def test_last_moment_name_collision_preserves_competitors_empty_directory(request_args, group, monkeypatch):
    request, state = request_args
    original = creation._publish
    def race(stage, target):
        os.mkdir(target)
        original(stage, target)
    monkeypatch.setattr(creation, "_publish", race)
    with pytest.raises(SyncError, match="同名"):
        create_vault(replace(request, subfolder=group), state)
    existing, = Path(request.root).iterdir()
    assert existing.name == ("new" if group else request.name)
    assert list(existing.iterdir()) == []


def test_legacy_recovery_blocks_creation(request_args, tmp_path, seed_legacy_quarantine):
    request, state = request_args
    other = tmp_path / "older"
    (other / ".obsidian").mkdir(parents=True)
    put(other, ".trash/old.md", b"old")
    seed_legacy_quarantine(state, other)
    with pytest.raises(SyncError, match="回收站"):
        create_vault(request, state)
    assert not list(Path(request.root).iterdir())


def test_two_creators_and_retry_share_one_new_group(request_args, monkeypatch):
    original = creation._publish
    together = Barrier(2)
    def publish(stage, target):
        together.wait(timeout=8)
        original(stage, target)
    monkeypatch.setattr(creation, "_publish", publish)
    base, state = request_args
    requests = [replace(base, subfolder="group", name=name) for name in ("A", "B")]
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(create_vault, request, state) for request in requests]
    failures = [i for i, future in enumerate(futures) if future.exception() is not None]
    assert len(failures) == 1
    failed, = failures
    assert isinstance(futures[failed].exception(), SyncError)
    monkeypatch.setattr(creation, "_publish", original)
    create_vault(requests[failed], state)
    assert {v.name for v in discover_vaults(base.root).vaults} == {"A", "B"}
    assert not list(Path(base.root).glob(".obmanage-deploy-*"))


def test_recovery_detected_during_preparation_prevents_publication(request_args, monkeypatch):
    request, state = request_args
    original = creation.require_recovery_clear
    def gate(state_dir):
        if list(Path(request.root).glob(".obmanage-deploy-create-*")):
            raise SyncError("新增待恢复事务")
        original(state_dir)
    monkeypatch.setattr(creation, "require_recovery_clear", gate)
    with pytest.raises(SyncError, match="待恢复"):
        create_vault(replace(request, subfolder="new/group"), state)
    assert not list(Path(request.root).iterdir())
