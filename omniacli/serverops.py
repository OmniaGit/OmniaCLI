# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What is done to a server, each thing once: the buttons, the objects
(objects/server), the MCP tools, the pullers, the schedules and the auto
update all make the same Operation here, and start it as a job.

A function checks what is asked (ActionRefused says why not) and gives the
Operation; nothing runs before its job does. A pull also holds the folders
it changes: servers that share one never pull it together."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable

from . import linkcopy, ops, sqldump
from .config import Instance, Server, Settings
from .consumer import copy_steps
from .fields import field_value
from .jobs import Job, JobManager
from .links import link_headers
from .plugin_api import Action, ActionRefused, restore_fetched

# the restart types that can be started and stopped, not only restarted
STARTABLE = ("systemd", "compose", "process")


class NotThere(ActionRefused):
    """What is asked for does not exist (404)."""


@dataclass
class Operation:
    title: str
    # the instances it works on: their other jobs wait
    keys: list[str]
    # run(job): what it gives, by name, or None
    run: Callable[[Job], Awaitable[dict | None]]
    # what else it holds meanwhile (JobManager.submit)
    holds: list[str] = field(default_factory=list)

    def start(self, jobs: JobManager, source: str, wrap: Callable | None = None) -> Job:
        """Its job; wrap(run): what runs in its place (an object's action
        adds what it gives)."""
        return jobs.submit(self.title, self.keys, source, wrap(self.run) if wrap else self.run, holds=self.holds)


def folder_key(path) -> str:
    """What a job that changes a working copy holds, whoever starts it."""
    return f"folder/{path}"


def folders(instance: Instance, only: set[str] | None = None) -> list[str]:
    return [folder_key(r.path) for r in instance.repositories if only is None or r.name in only]


# --- the service -------------------------------------------------------------


def startable(instance: Instance) -> bool:
    return instance.restart.type in STARTABLE


def _service(what: str, instance: Instance, run) -> Operation:
    if what != "Restart" and not startable(instance):
        raise ActionRefused(f"{what} is for a systemd service, a compose project or an {instance.plugin.label} "
                            "OmniaCLI starts itself")
    return Operation(f"{what} {instance.key}", [instance.key], lambda job: run(job, instance))


def restart(instance: Instance) -> Operation:
    return _service("Restart", instance, ops.restart)


def start(instance: Instance) -> Operation:
    return _service("Start", instance, ops.start)


def stop(instance: Instance) -> Operation:
    return _service("Stop", instance, ops.stop)


# --- the code ----------------------------------------------------------------


def pull_choices(instance: Instance) -> list[tuple[str, str]]:
    """What a pull may be limited to: (value, label)."""
    out = [(r.name, r.name) for r in instance.repositories]
    if instance.package is not None:
        out.append((ops.PACKAGE_CHOICE, f"package {instance.package.name}"))
    return out


def _pull_title(what: str, instance: Instance, only: set[str] | None) -> str:
    if only is None:
        return f"{what} {instance.key}"
    return f"{what} {instance.key} ({', '.join(label for value, label in pull_choices(instance) if value in only)})"


def _chosen(instance: Instance, only: set[str] | None) -> None:
    if only is None:
        return
    unknown = sorted(only - {value for value, _ in pull_choices(instance)})
    if unknown:
        raise ActionRefused(f"{instance.key} has no repository {', '.join(unknown)}")
    if not only:
        raise ActionRefused("Choose at least one repository")


def pull(instance: Instance, only: set[str] | None = None) -> Operation:
    """only: the names of the repositories (pull_choices); None: all."""
    _chosen(instance, only)

    async def run(job: Job) -> None:
        await ops.pull(job, instance, only)
    return Operation(_pull_title("Git pull", instance, only), [instance.key], run, folders(instance, only))


def pull_restart(instance: Instance, only: set[str] | None = None, only_if_changed: bool = False,
                 title: str = "") -> Operation:
    _chosen(instance, only)
    return Operation(title or _pull_title("Git pull and restart", instance, only), [instance.key],
                     lambda job: ops.pull_restart(job, instance, only_if_changed, only), folders(instance, only))


def merge(settings: Settings, server: str) -> Operation:
    """The commits a test or develop server runs, into the production of its
    parent (docs/environments.md)."""
    srv = settings.paired(server)
    if srv is None:
        raise ActionRefused(f"No server {server} with production and test")
    return Operation(f"Merge test to production {server}" if srv.production.server == server
                     else f"Merge {server} into production {srv.production.server}",
                     [srv.production.key, srv.test.key],
                     lambda job: ops.merge_to_production(job, srv, settings.backup_dir), folders(srv.production))


# --- the data ----------------------------------------------------------------


def backup_folder(settings: Settings, instance: Instance):
    return settings.backup_dir / instance.server / instance.role


def checkbox_options(instance: Instance, raw: dict) -> dict:
    """The checkboxes of the plugin's backup; its other fields take their
    values from the instance's last backup dialog (backupchoices)."""
    return {f.key: field_value(f, raw.get(f.key)) for f in instance.plugin.backup_fields() if f.kind == "checkbox"}


def _ticked(instance: Instance, options: dict) -> list[str]:
    return [f.label for f in instance.plugin.backup_fields() if f.kind == "checkbox" and options.get(f.key)]


def backup(settings: Settings, instance: Instance, options: dict | None = None, what: str = "") -> Operation:
    """what: said in the title after the instance."""
    if not instance.plugin.has_backup:
        raise ActionRefused(f"{instance.key} has no backup")
    options = dict(options or {})

    async def run(job: Job) -> dict:
        dest = await ops.backup(job, instance, settings.backup_dir, options)
        job.result.update(file=dest.name, size=dest.stat().st_size,
                          download=f"/backups/{instance.server}/{instance.role}/{dest.name}")
        return {"backup": dest.name}
    chosen = _ticked(instance, options)
    return Operation(f"Backup {instance.key}{what}" + (f" ({', '.join(chosen).lower()})" if chosen else ""),
                     [instance.key], run)


def confirm_word(instance: Instance) -> str:
    """What is typed before a production's database is replaced; "" for another."""
    if instance.role != "production":
        return ""
    return str(instance.plugin.describe(instance).get("database") or instance.key)


def _confirmed(instance: Instance, typed) -> None:
    expected = confirm_word(instance)
    if expected and str(typed or "").strip() != expected:
        raise ActionRefused(f"Type {expected} to replace the production database")


def _restore_options(instance: Instance, raw: dict) -> dict:
    return {f.key: field_value(f, raw.get(f.key)) for f in instance.plugin.restore_fields()}


def backups(settings: Settings, instance: Instance, dumps: bool = False) -> list:
    """The files of the instance's backups, newest first; dumps: the SQL ones too."""
    folder = backup_folder(settings, instance)
    found = [p for p in folder.iterdir() if p.is_file() and (
        p.suffix == ".zip" or (dumps and sqldump.is_dump_name(p.name)))] if folder.is_dir() else []
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def restore(settings: Settings, instance: Instance, raw: dict) -> Operation:
    """raw: backup (a file of the instance's backups), confirm (confirm_word),
    and the plugin's restore_fields."""
    if not instance.plugin.has_restore:
        raise ActionRefused(f"{instance.key} cannot restore a backup")
    name = str(raw.get("backup") or "").strip()
    if not sqldump.RESTORE_NAME.fullmatch(name):
        raise ActionRefused(f"{name!r} is not the name of a backup zip or SQL dump")
    if sqldump.is_dump_name(name) and not instance.plugin.restores_sql:
        raise ActionRefused(f"{instance.plugin.label} does not restore a SQL dump: a backup zip is asked")
    path = backup_folder(settings, instance) / name
    if not path.is_file():
        raise NotThere(f"No backup {name} of {instance.key}")
    problem = instance.plugin.backup_problem(path)
    if problem:
        raise ActionRefused(problem)
    _confirmed(instance, raw.get("confirm"))
    options = _restore_options(instance, raw)
    return Operation(f"Restore {name} into {instance.key}", [instance.key],
                     lambda job: instance.plugin.restore(job, instance, path, options))


def from_link_role(instance: Instance) -> str:
    """Who may copy a linked instance's database into instance: a production
    is an admin's."""
    return "admin" if instance.role == "production" else "developer"


def has_from_link(instance: Instance) -> bool:
    return instance.from_link is not None and instance.plugin.has_restore


def from_link(settings: Settings, links, consumers, instance: Instance, user, raw: dict) -> Operation:
    """A backup of the instance's from_link (raw["backup"]: one already made
    there, else a new one) downloaded and restored here. links: LinkClients;
    consumers: Consumers; user: the Principal who asks, a user allowed the link."""
    src = instance.from_link
    if not has_from_link(instance):
        raise ActionRefused(f"{instance.key} has no database from a link")
    name = str(raw.get("backup") or "").strip()
    if src.is_puller:
        if src.link not in settings.connections:
            raise ActionRefused(f"No puller connection {src.link}: add it on the Pullers page, or change the server")
        if name:
            raise ActionRefused("A puller brings a new backup only")
    elif src.link not in settings.link_targets:
        raise ActionRefused(f"No link {src.link}: add it on the Links page, or change the server")
    if name and not linkcopy.BACKUP_NAME.fullmatch(name):
        raise ActionRefused(f"{name!r} is not the name of a backup zip")
    _confirmed(instance, raw.get("confirm"))
    options = _restore_options(instance, raw)
    # the choices of a new backup there, asked as this instance's plugin asks
    # them (an OmniaCLI there without them backs up as usual); the fields that
    # are not checkboxes come from the instance's last backup dialog there
    backup_options = {} if name else checkbox_options(instance, raw)
    chosen = _ticked(instance, backup_options)
    what = name or "new backup" + (f" {', '.join(chosen).lower()}" if chosen else "")
    folder = backup_folder(settings, instance)

    async def from_puller(job: Job) -> None:
        connection = settings.connections[src.link]
        progress = job.result["progress"] = {"steps": copy_steps(connection, instance.key),
                                             "step": "backup", "done": 0, "total": 0}
        dest = await consumers.fetch_backup(job, connection.name, folder, progress, backup_options, user.name)
        progress["step"] = "restore"
        await restore_fetched(job, instance, dest, options)

    async def from_instance(job: Job) -> None:
        link = settings.link_targets[src.link]
        # the steps, drawn by the job page as they go
        progress = job.result["progress"] = {
            "steps": [{"id": "backup", "label": f"Backup {name}" if name else "Backup", "where": link.name},
                      {"id": "download", "label": "Transfer", "where": f"{link.name} → here"},
                      {"id": "restore", "label": "Restore", "where": instance.key}],
            "step": "backup", "done": 0, "total": 0,
        }
        dest = await linkcopy.fetch_backup(job, links.client(link), link, link_headers(link, user.name, user.role),
                                           src, name, folder, progress, backup_options)
        progress["step"] = "restore"
        await restore_fetched(job, instance, dest, options)
    return Operation(f"Copy from {src.label} to {instance.key} ({what})", [instance.key],
                     from_puller if src.is_puller else from_instance)


def is_demo(server: Server) -> bool:
    return server.stage == "demo" and server.demo is not None and server.test is not None and server.active


def recreate(server: Server) -> Operation:
    """A demo server's database made again from nothing."""
    if not is_demo(server):
        raise ActionRefused(f"{server.name} is not a live demo server")
    instance, demo = server.test, server.demo
    return Operation(f"Recreate demo database {instance.key}", [instance.key],
                     lambda job: instance.plugin.recreate_database(job, instance, list(demo.modules),
                                                                   demo.demo_data, demo.language))


# --- the plugins' own ----------------------------------------------------------


def plugin_target(settings: Settings, server: Server, action: Action, role: str = ""):
    """What an action of the server's plugin works on: the instance of that
    role, or (scope server) the server with the production of its parent."""
    if action.scope == "instance":
        return server.instances[role]
    return settings.paired(server.name) or server


def plugin_action(target, action: Action, raw: dict) -> Operation:
    """An action of the plugin (plugin_api.Action) on an instance, or on a
    server; raw: its parameters as posted."""
    if not action.applies_to(target):
        raise ActionRefused(f"No {action.label} for {getattr(target, 'key', None) or target.name}")
    if action.params:
        params = {f.key: field_value(f, raw.get(f.key)) for f in action.params}
    else:
        # a dialog of the plugin's own: what its script posted
        params = {k: v for k, v in raw.items() if k != "next"} if action.dialog else {}
    if action.prepare is not None:
        params = action.prepare(target, params)
    keys = [target.key] if isinstance(target, Instance) else [i.key for i in target.instances.values()]
    return Operation(action.title_of(target, params), keys, lambda job: action.run(job, target, params))
