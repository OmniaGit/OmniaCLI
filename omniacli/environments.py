# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Servers as environments (docs/environments.md): each server is one
production, test or develop server, a test or develop one naming the
production it was made of (its parent). Before, a server held a production
and a test together: split() makes each such pair two servers, <name> (the
production) and <name>-test (the test, its parent <name>), and moves what
OmniaCLI keeps under the test's old name.

What moves, for the test of <name> (now <child>):
- the servers file: the pair becomes two servers, the test right after;
- the schedules and the publications that name <name>/test: <child>/test;
- the groups of the lists: <child> beside <name> where <name> is written
  by name (a pattern is left as it is);
- its backups, backup_dir/<name>/test -> backup_dir/<child>/test;
- the log and the pid of an Odoo OmniaCLI starts itself,
  logs/<name>_test.log* and logs/<name>_test.pid;
- the state of its signed package, packages/<name>_test.{deb,json}.

Nothing else moves: its folders, repositories, database and service stay
where they are. The servers of a workspace keep their pair (their Docker
projects are made by pairs). Every file changed is copied first to
<file>.before-environments."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import listgroups
from .config import SERVER_NAME, ConfigError, logs_dir_of

BACKUP_SUFFIX = ".before-environments"
CHILD_SUFFIX = "-test"


@dataclass
class Split:
    server: str
    child: str
    # what was (or would be) done, one line each
    lines: list[str] = field(default_factory=list)


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: not a mapping")
    return data


def _write(path: Path, data: dict) -> None:
    """Written atomically, its mode kept, the file of before copied aside once."""
    aside = path.with_name(path.name + BACKUP_SUFFIX)
    if path.exists() and not aside.exists():
        shutil.copy2(path, aside)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def child_name(server: str, taken: set[str]) -> str:
    name, number = f"{server}{CHILD_SUFFIX}", 2
    while name in taken:
        name, number = f"{server}{CHILD_SUFFIX}-{number}", number + 1
    return name


def pairs(servers: dict, workspace_servers: set[str]) -> list[str]:
    """The servers of the file that hold a production and a test, but a workspace's."""
    return [str(name) for name, srv in servers.items()
            if isinstance(srv, dict) and srv.get("production") and srv.get("test")
            and str(name) not in workspace_servers]


def _move(source: Path, target: Path, what: str, split: Split, apply: bool) -> None:
    if not source.exists():
        return
    if target.exists():
        split.lines.append(f"{what}: {target} exists already, {source} left where it is")
        return
    split.lines.append(f"{what}: {source} -> {target}")
    if apply:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, target)


def _add_beside(groups: list[dict], server: str, child: str) -> bool:
    """child after server in every group that names server; True when one did."""
    changed = False
    for group in groups:
        members = group.get("members") or []
        if server in members and child not in members:
            members.insert(members.index(server) + 1, child)
            group["members"] = members
            changed = True
        changed = _add_beside(group.get("groups") or [], server, child) or changed
    return changed


def split(settings, apply: bool = False) -> list[Split]:
    """Each pair of the servers file split in two (apply False: only said).
    Run while OmniaCLI is stopped, or under its configuration lock."""
    data = _read(settings.servers_file)
    servers = data.get("servers") or {}
    if not isinstance(servers, dict):
        raise ConfigError(f"{settings.servers_file}: servers must be a mapping")
    in_workspaces = {s for ws in settings.workspaces.values() for s in ws.servers}
    found = pairs(servers, in_workspaces)
    if not found:
        return []
    taken = {str(n) for n in servers}
    done: list[Split] = []
    new_servers: dict = {}
    for name, srv in servers.items():
        name = str(name)
        if name not in found:
            new_servers[name] = srv
            continue
        child = child_name(name, taken)
        if not SERVER_NAME.fullmatch(child):
            raise ConfigError(f"servers.{name}: {child!r} is not a server name")
        taken.add(child)
        one = Split(name, child)
        production = {k: v for k, v in srv.items() if k != "test"}
        production["stage"] = "production"
        production.pop("parent", None)
        test = {"status": srv.get("status", "active"), "type": srv.get("type", "odoo"),
                "stage": "test", "parent": name, "test": srv["test"]}
        new_servers[name] = production
        new_servers[child] = test
        one.lines.append(f"servers: {name} keeps its production, {child} (stage test, parent {name}) "
                         f"has its test")
        done.append(one)
    by_name = {s.server: s for s in done}

    # schedules and publications: <name>/test -> <child>/test
    renamed = {f"{s.server}/test": f"{s.child}/test" for s in done}
    schedules = _read(settings.schedules_file)
    changed = False
    for sname, sch in (schedules.get("schedules") or {}).items():
        if isinstance(sch, dict) and sch.get("instance") in renamed:
            old = sch["instance"]
            sch["instance"] = renamed[old]
            by_name[old.partition("/")[0]].lines.append(f"schedule {sname}: {old} -> {renamed[old]}")
            changed = True
    publications = _read(settings.publications_file)
    pubs = publications.get("publications") or {}
    if any(k in renamed for k in pubs):
        publications["publications"] = {renamed.get(k, k): v for k, v in pubs.items()}
        for k in pubs:
            if k in renamed:
                by_name[k.partition("/")[0]].lines.append(f"publication: {k} -> {renamed[k]}")

    # groups of the lists: the child beside its production
    groups = _read(settings.groups_file)
    groups_changed = False
    for list_name, tree in ((groups.get("lists") or {}).items() if isinstance(groups.get("lists"), dict) else []):
        for s in done:
            if _add_beside(tree or [], s.server, s.child):
                s.lines.append(f"groups ({list_name}): {s.child} beside {s.server}")
                groups_changed = True

    # the files kept under the test's old name
    logs = logs_dir_of(settings.jobs_dir)
    packages = logs.parent / "packages"
    for s in done:
        _move(settings.backup_dir / s.server / "test", settings.backup_dir / s.child / "test", "backups", s, apply)
        if apply:
            try:
                # the production's folder, empty when it had no backup
                (settings.backup_dir / s.server).rmdir()
            except OSError:
                pass
        for log in sorted(logs.glob(f"{s.server}_test.log*")) if logs.is_dir() else []:
            _move(log, logs / log.name.replace(f"{s.server}_test.log", f"{s.child}_test.log", 1), "log", s, apply)
        # the pid of the Odoo it started, which runs on: else it is not known again
        _move(logs / f"{s.server}_test.pid", logs / f"{s.child}_test.pid", "pid", s, apply)
        for ext in (".deb", ".json"):
            _move(packages / f"{s.server}_test{ext}", packages / f"{s.child}_test{ext}", "package", s, apply)

    if apply:
        data["servers"] = new_servers
        _write(settings.servers_file, data)
        if changed:
            _write(settings.schedules_file, schedules)
        if any(k in renamed for k in pubs):
            _write(settings.publications_file, publications)
        if groups_changed:
            # checked as the groups file is read, before it is written
            listgroups.parse_lists(groups)
            _write(settings.groups_file, groups)
    return done
