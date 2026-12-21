# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Server: a server of OmniaCLI as an object. Its parts are its
instances (production, test), with the actions of the core and those its
plugin gives; what each does is in serverops.py, the same the buttons do."""

from __future__ import annotations

from ... import serverops
from ...plugin_api import Action as PluginAction
from .. import api
from ..api import ON_OBJECT, ON_PART, Action, ActionRefused, Context, Field, Listed, ListedType, Part, Port, View
from . import would

BACKUP = Port("backup", api.FILES, "Backup")


def _instance(ctx: Context, server):
    found = server.instances.get(ctx.part)
    if found is None:
        raise ActionRefused(f"{server.name} has no {ctx.part}")
    return found


def _action(id: str, label: str, make, simulate, role: str, on: str = ON_PART, **more) -> Action:
    """An action made of an Operation: make(ctx, target, values) checks it
    and gives it, simulate(ctx, target, values, out) says what it would do;
    target: the instance, or the server for one on the whole of it."""
    def target(ctx: Context, server):
        return _instance(ctx, server) if on == ON_PART else server

    async def submit(ctx, server, values, source, wrap):
        return make(ctx, target(ctx, server), values).start(ctx.services["servers"].jobs, source, wrap)

    async def simulated(ctx, server, values) -> api.Simulation:
        out = api.Simulation()
        # refused here as it would be by the action
        make(ctx, target(ctx, server), values)
        await simulate(ctx, target(ctx, server), values, out)
        return out
    applies = more.pop("applies", None)
    return Action(id, label, None, simulated, role=role, on=on, submit=submit,
                  applies=(lambda ctx, server: applies(ctx, target(ctx, server))) if applies else None, **more)


def _settings(ctx: Context):
    return ctx.services["servers"].settings


def _only(values: dict) -> set | None:
    return set(values.get("repositories") or []) or None


async def _pull_params(ctx: Context, server) -> list[Field]:
    return [Field("repositories", "Only these (none ticked: all)", kind="checklist",
                  choices=tuple(serverops.pull_choices(_instance(ctx, server))))]


def _checkboxes(fields) -> list[Field]:
    return [f for f in fields if f.kind == "checkbox"]


async def _backup_params(ctx: Context, server) -> list[Field]:
    return _checkboxes(_instance(ctx, server).plugin.backup_fields())


def _confirm(instance) -> list[Field]:
    word = serverops.confirm_word(instance)
    return [Field("confirm", f"Type {word}", required=True,
                  help="The production database is replaced")] if word else []


async def _restore_params(ctx: Context, server) -> list[Field]:
    instance = _instance(ctx, server)
    files = [p.name for p in serverops.backups(_settings(ctx), instance, instance.plugin.restores_sql)]
    return [Field("backup", "Backup", kind="select", required=True, choices=tuple((f, f) for f in files)),
            *instance.plugin.restore_fields(), *_confirm(instance)]


async def _from_link_params(ctx: Context, server) -> list[Field]:
    instance = _instance(ctx, server)
    fields = [] if instance.from_link.is_puller else [
        Field("backup", "Backup", placeholder="empty: a new one", help="A backup already made there, by its file name")]
    restore = instance.plugin.restore_fields()
    known = {f.key for f in restore}
    return [*fields, *restore, *(f for f in _checkboxes(instance.plugin.backup_fields()) if f.key not in known),
            *_confirm(instance)]


async def _from_link_role(ctx: Context, server, values: dict) -> str:
    return serverops.from_link_role(_instance(ctx, server))


def _a_person(ctx: Context, what: str) -> None:
    if ctx.caller is None or ctx.caller.kind != "user":
        raise ActionRefused(f"Only a user who logs in here may {what}")


def _restore(ctx: Context, instance, values: dict) -> serverops.Operation:
    _a_person(ctx, "restore a backup")
    return serverops.restore(_settings(ctx), instance, values)


def _from_link(ctx: Context, instance, values: dict) -> serverops.Operation:
    _a_person(ctx, "use a link")
    service, src = ctx.services["servers"], instance.from_link
    link = None if src.is_puller else service.settings.link_targets.get(src.link)
    if link is not None and not link.usable_by(ctx.caller.name, ctx.caller.can("admin")):
        raise ActionRefused(f"The link {src.link} is not yours to use: an admin adds you to its users (Links page)")
    return serverops.from_link(service.settings, service.links, service.consumers, instance, ctx.caller, values)


def _startable(ctx: Context, instance) -> bool:
    return serverops.startable(instance)


CORE = (
    _action("start", "Start", lambda ctx, i, v: serverops.start(i), would.start, "user", applies=_startable),
    _action("stop", "Stop", lambda ctx, i, v: serverops.stop(i), would.stop, "user", applies=_startable),
    _action("restart", "Restart", lambda ctx, i, v: serverops.restart(i), would.restart, "user"),
    _action("pull", "Git pull", lambda ctx, i, v: serverops.pull(i, _only(v)), would.pull, "developer",
            params=_pull_params, applies=lambda ctx, i: bool(serverops.pull_choices(i))),
    _action("pull-restart", "Git pull and restart", lambda ctx, i, v: serverops.pull_restart(i, _only(v)),
            would.pull_restart, "developer", params=_pull_params,
            applies=lambda ctx, i: bool(serverops.pull_choices(i)),
            tooltip="Then what the type does after a pull (Odoo: the changed modules updated), and the restart"),
    _action("backup", "Backup", lambda ctx, i, v: serverops.backup(_settings(ctx), i, v), would.backup, "developer",
            params=_backup_params, outputs=(BACKUP,), applies=lambda ctx, i: i.plugin.has_backup),
    _action("restore", "Restore", _restore, would.restore, "admin", params=_restore_params, inputs=(BACKUP,),
            applies=lambda ctx, i: i.plugin.has_restore, tooltip="One of its backups loaded in place of its data"),
    _action("from-link", "Copy from link", _from_link, would.from_link, "developer", role_for=_from_link_role,
            params=_from_link_params, applies=lambda ctx, i: serverops.has_from_link(i),
            tooltip="A backup of the linked server it is copied from, loaded in place of its data"),
    _action("recreate", "Recreate demo database", lambda ctx, s, v: serverops.recreate(s), would.recreate,
            "developer", on=ON_OBJECT, applies=lambda ctx, s: serverops.is_demo(s)),
    _action("merge", "Merge to production", lambda ctx, s, v: serverops.merge(_settings(ctx), s.name), would.merge,
            "admin", on=ON_OBJECT, applies=lambda ctx, s: _settings(ctx).paired(s.name) is not None,
            tooltip="Backup of production, the commits that run on test merged into it, pushed, and its restart"),
)


def _plugin_action(server, given: PluginAction) -> Action:
    """An action of the server's plugin. One with a dialog of its own is not
    here: only that dialog knows what it asks."""
    on = ON_PART if given.scope == "instance" else ON_OBJECT

    def on_target(ctx, target):
        return target if on == ON_PART else serverops.plugin_target(_settings(ctx), target, given)

    return _action(f"x-{server.type}-{given.id}", given.label,
                   lambda ctx, target, values: serverops.plugin_action(on_target(ctx, target), given, values),
                   lambda ctx, target, values, out: would.plugin(ctx, on_target(ctx, target), given, out),
                   given.role, on=on, params=tuple(given.params), tooltip=given.tooltip,
                   applies=lambda ctx, target: given.applies_to(on_target(ctx, target)))


class ServerType(ListedType):
    name, label, plural, api_version = "server", "Server", "Servers", api.OBJECT_API
    about = "The servers OmniaCLI runs, with what can be done to each: every action can be checked before it runs."
    needs = ("servers",)
    page_role = "user"

    def listed(self, ctx: Context) -> dict[str, Listed]:
        settings = _settings(ctx)
        return {s.name: Listed(s, workspace=settings.workspace_of(s.name) or "main",
                               error="" if s.active else (s.error or f"{s.status}: not live"))
                for s in settings.servers.values()}

    def page(self, name: str = "") -> str:
        return f"/servers/{name}" if name else "/config"

    def summary(self, server) -> str:
        return f"{server.type}, {server.stage}" + (f" of {server.parent}" if server.parent else "")

    def actions(self) -> list[Action]:
        return list(CORE)

    def own_actions(self, ctx: Context, server) -> list[Action]:
        plugin = next((i.plugin for i in server.instances.values()), None)
        return [_plugin_action(server, a) for a in (plugin.actions() if plugin else []) if not a.dialog]

    async def describe(self, ctx: Context, server) -> View:
        service = ctx.services["servers"]
        view = View(parts_title="Instances", facts=[("Type", server.type), ("Stage", server.stage)])
        if server.parent:
            view.facts.append(("Production", server.parent))
        for role, instance in server.instances.items():
            part = Part(role, instance.key, [("State", await service.state(instance))])
            if instance.repositories:
                part.facts.append(("Repositories", ", ".join(f"{r.name} ({r.branch})" for r in instance.repositories)))
            if instance.from_link is not None:
                part.facts.append(("Copied from", instance.from_link.label))
            running = service.jobs.running_on(instance.key)
            if running:
                part.notes.append(("warn", f"A job is running: {running.title}"))
            view.parts.append(part)
        return view

    async def used_by(self, ctx: Context, server) -> list[str]:
        return [f"{s.stage} server {s.name}" for s in _settings(ctx).children(server.name)]
