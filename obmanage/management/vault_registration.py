"""Complete new-vault registration even when the desktop app must exit first."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..models import Progress, SyncError
from ..paths import assert_plain_chain, snapshot, validate_state_separation
from .comsync_targets import DirectoryBinding
from .create_vault import publish_vault
from .obsidian_profile import (ProfileBusy, offline_profile, open_new_in_running_client,
                               open_registered, profile_directory, published_folder, register_offline,
                               wait_for_profile_exit)


@dataclass(frozen=True)
class CreationResult:
    path: str
    registration: str
    warning: bool = False
    pending: bool = False


_DATABASE = "vault-registrations.sqlite3"
_ERRORS = (OSError, ValueError, SyncError, sqlite3.Error, subprocess.SubprocessError)


@contextmanager
def _queue(state_dir):
    directory = Path(state_dir)
    assert_plain_chain(directory)
    directory.mkdir(parents=True, exist_ok=True)
    database = directory / _DATABASE
    state = snapshot(database)
    if state and state["kind"] != "file":
        raise SyncError("待登记记录不是普通文件。")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS pending (
            profile TEXT, path TEXT, identity TEXT NOT NULL, volume TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(profile,path))""")
        db.execute("BEGIN IMMEDIATE")
        yield db


def _launch_waiter(state_dir):
    program = [sys.executable]
    if not getattr(sys, "frozen", False):
        program.append(str(Path(__file__).resolve().parents[2] / "run_obmanage.py"))
    subprocess.Popen([*program, "--finish-vault-registrations", "--state-dir", str(state_dir)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def pending_entries(state_dir):
    database = Path(state_dir).absolute() / _DATABASE
    if not database.is_file():
        return {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return dict(db.execute("SELECT path,error FROM pending WHERE profile=? ORDER BY rowid",
                               (str(profile_directory()),)))


def resume_pending(state_dir):
    if pending_entries(state_dir):
        _launch_waiter(state_dir)


def _forget(state_dir, profile, binding):
    with _queue(state_dir) as db:
        db.execute("DELETE FROM pending WHERE profile=? AND path=? AND identity=?",
                   (str(profile), binding.path, json.dumps(binding.identity)))


def create_and_register(request, state_dir, cancel=None, progress=None, *, open_after=False):
    binding = publish_vault(request, state_dir, cancel, progress)
    open_after = open_after and not (cancel is not None and cancel.is_set())
    queued = False
    try:
        if progress:
            progress(Progress("register", message="正在登记新仓库…"))
        profile = profile_directory()
        validate_state_separation(profile, (state_dir, binding.path))
        with published_folder(binding, profile):
            with _queue(state_dir) as db:
                db.execute("INSERT OR REPLACE INTO pending(profile,path,identity,volume) VALUES(?,?,?,?)",
                           (str(profile), binding.path, json.dumps(binding.identity), binding.volume))
            queued = True
            try:
                with offline_profile(profile):
                    vault_id = register_offline(profile, binding)
            except ProfileBusy:
                if open_after:
                    try:
                        if progress:
                            progress(Progress("open", message="正在用 Obsidian 打开新仓库…"))
                        open_new_in_running_client(profile, binding)
                    except _ERRORS as exc:
                        _launch_waiter(state_dir)
                        return CreationResult(binding.path, f"打开未完成，Obsidian 退出后会补登记。{exc}", True, True)
                    _forget(state_dir, profile, binding)
                    return CreationResult(binding.path, "Obsidian 已登记并已请求打开")
                _launch_waiter(state_dir)
                return CreationResult(binding.path, "Obsidian 退出后将自动登记", pending=True)
            _forget(state_dir, profile, binding)
            if open_after:
                try:
                    open_registered(vault_id)
                except _ERRORS as exc:
                    return CreationResult(binding.path, f"已登记，打开 Obsidian 失败。{exc}", True)
                return CreationResult(binding.path, "已登记，已请求 Obsidian 打开")
            return CreationResult(binding.path, "已登记到 Obsidian")
    except _ERRORS as exc:
        if queued:
            try:
                with _queue(state_dir) as db:
                    db.execute("UPDATE pending SET error=? WHERE profile=? AND path=? AND identity=?",
                               (str(exc), str(profile), binding.path, json.dumps(binding.identity)))
            except _ERRORS as queue_error:
                return CreationResult(binding.path, f"登记未完成。{exc}。无法更新待登记记录。{queue_error}", True)
            return CreationResult(binding.path, f"登记待重试。{exc}", True, True)
        return CreationResult(binding.path, f"Obsidian 登记未完成。{exc}", True)


def _register_waiting(db, profile, rows):
    for path, identity, volume in rows:
        try:
            binding = DirectoryBinding(path, path, tuple(json.loads(identity)), volume)
            with published_folder(binding, profile):
                register_offline(profile, binding)
        except _ERRORS as exc:
            db.execute("UPDATE pending SET error=? WHERE profile=? AND path=?", (str(exc), str(profile), path))
        else:
            db.execute("DELETE FROM pending WHERE profile=? AND path=?", (str(profile), path))


def finish_pending(state_dir, worker_lock):
    """Elect one waiter. Release its lock inside the queue transaction to avoid losing a wake-up."""
    profile = profile_directory()
    with _queue(state_dir) as db:
        if not worker_lock.tryLock(0):
            return
    try:
        while True:
            with _queue(state_dir) as db:
                rows = db.execute("SELECT path,identity,volume FROM pending WHERE profile=?",
                                  (str(profile),)).fetchall()
                waiting = False
                if rows:
                    try:
                        with offline_profile(profile):
                            _register_waiting(db, profile, rows)
                    except ProfileBusy:
                        waiting = True
                    except _ERRORS as exc:
                        db.execute("UPDATE pending SET error=? WHERE profile=?", (str(exc), str(profile)))
                if not waiting:
                    worker_lock.unlock()
                    return
            wait_for_profile_exit(profile)
    finally:
        if worker_lock.isLocked():
            worker_lock.unlock()
