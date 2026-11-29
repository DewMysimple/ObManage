"""Assign inventory paths to the nearest Obsidian vault without another disk walk."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from types import MappingProxyType


def path_key(path: str) -> str:
    return os.path.normcase(path).replace("\\", "/")


def _parents(name):
    while "/" in name:
        name = name.rpartition("/")[0]
        yield name


@dataclass(frozen=True)
class VaultLayout:
    # Relative names preserve the observed spelling for display, including "" for the root.
    roots: tuple[str, ...] = ()

    @cached_property
    def names(self):
        return MappingProxyType({path_key(name): name for name in self.roots})

    @classmethod
    def from_entries(cls, entries, *, exclude_trash=False, known=()):
        candidates = {path_key(name): name for name in known}
        for path, state in entries:
            parent, _, leaf = path.rpartition("/")
            if leaf.casefold() == ".obsidian" and state["kind"] == "dir":
                candidates.setdefault(path_key(parent), parent)
        roots = []
        for key, path in sorted(candidates.items()):
            parts = key.split("/")
            if any(part == ".obsidian" or (part == ".trash" and (exclude_trash or "/".join(parts[:i]) in candidates))
                   for i, part in enumerate(parts)):
                continue
            roots.append(path)
        return cls(tuple(roots))

    def owner(self, path: str) -> str:
        if not self.names or (len(self.names) == 1 and "" in self.names):
            return ""
        key = path_key(path)
        while key and key not in self.names:
            key = key.rpartition("/")[0]
        return key

    def label(self, key, root):
        if key:
            return self.names[key]
        if self.roots and "" not in self.names:
            return "集合其他内容"
        return Path(root).name or root

    def groups(self, paths):
        keys = set(self.names)
        if not keys or "" not in keys and any(not self.owner(name) for name in paths):
            keys.add("")
        return keys


@dataclass(frozen=True)
class VaultScope:
    layout: VaultLayout
    selected: frozenset[str]
    required_parents: frozenset[str] = field(init=False, repr=False)
    protected_parents: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "required_parents", frozenset(
            p for name in self.selected for p in _parents(name)))
        object.__setattr__(self, "protected_parents", frozenset(
            p for name in self.layout.names.keys() - self.selected for p in _parents(name)))

    def owns(self, path):
        return self.layout.owner(path) in self.selected

    def record(self):
        return {"roots": list(self.layout.roots), "selected": sorted(self.selected)}

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, dict) or set(record) != {"roots", "selected"}:
            raise ValueError("自动同步的仓库范围记录无效，请重新绑定。")
        def valid_name(name):
            return (isinstance(name, str) and not any(c in name for c in "\\:\0")
                    and (not name or all(part not in ("", ".", "..") for part in name.split("/"))))

        for names in record.values():
            if not isinstance(names, list) or not all(valid_name(name) for name in names):
                raise ValueError("自动同步的仓库相对路径无效，请重新绑定。")
        layout = VaultLayout(tuple(record["roots"]))
        selected = frozenset(record["selected"])
        if not selected or not selected <= layout.names.keys() | {""}:
            raise ValueError("自动同步的仓库选择无效，请重新绑定。")
        return cls(layout, selected)

    def includes(self, path, action):
        key = path_key(path)
        if action == "mkdir" and key in self.required_parents:
            return True
        if action in ("rename", "rmdir") and key in self.protected_parents:
            return False
        return self.owns(path)
