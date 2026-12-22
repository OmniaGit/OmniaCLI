# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Machine: a virtual machine of OmniaCLI as an object. Its jobs are the
application's own (services.MachineService), those the Virtual machines page
starts: one at a time, on its backup when it is busy, held by a build."""

from __future__ import annotations

from urllib.parse import quote

from ...virtualmachines import DEFAULT_COMMAND_TIMEOUT, MachineRefused
from .. import api
from ..api import Action, ActionRefused, Context, Field, Listed, ListedType, View


def _told(level_texts) -> api.Simulation:
    return api.Simulation(lines=list(level_texts))


async def _asked(call):
    try:
        return await call
    except MachineRefused as exc:
        raise ActionRefused(str(exc)) from None


def _action(id: str, label: str, role: str, what: str = "", payload=lambda values: {}, **more) -> Action:
    """what: the application's name of the job (default id), payload what it asks."""
    async def submit(ctx, vm, values, source, wrap):
        return await _asked(ctx.services["machines"].job(vm.name, what or id, source, payload(values), _who(ctx),
                                                         wrap=wrap))

    async def simulate(ctx, vm, values):
        return _told(await _asked(ctx.services["machines"].would(vm.name, what or id, payload(values), _who(ctx))))
    return Action(id, label, None, simulate, role=role, submit=submit, **more)


def _who(ctx: Context) -> str:
    """As a linked OmniaCLI is told, when its machine is the backup."""
    return ctx.caller.name if ctx.caller is not None else ""


async def _copy(ctx, vm, values, source, wrap):
    return await _asked(ctx.services["machines"].copy(vm.name, values, _who(ctx), source, wrap))


async def _copy_would(ctx, vm, values):
    return _told(await _asked(ctx.services["machines"].copy_would(vm.name, values, _who(ctx))))


async def _command_params(ctx: Context, vm) -> list[Field]:
    return [Field("command", "Command", kind="select", required=True,
                  choices=tuple((c.name, c.label or c.name) for c in vm.commands.values()))]


async def _copy_params(ctx: Context, vm) -> list[Field]:
    return [Field("link", "To the linked OmniaCLI", kind="select", required=True,
                  choices=tuple((n, n) for n in ctx.services["machines"].links())),
            Field("storage", "Storage there", required=True, help="Check names those it has"),
            Field("name", "Its name there", placeholder="empty: the same"),
            Field("cpus", "CPUs there", kind="number", placeholder="empty: as here"),
            Field("memory_mb", "Memory there (MB)", kind="number", placeholder="empty: as here")]


ACTIONS = (
    _action("start", "Start", "developer"),
    _action("shutdown", "Shut down", "developer"),
    _action("restart", "Restart", "developer"),
    _action("run", "Run a command", "developer", payload=lambda v: {"command": v["command"]}, params=_command_params,
            applies=lambda ctx, vm: bool(vm.commands), tooltip="One of its defined commands"),
    _action("script", "Run a program", "admin", params=(
        Field("script", "Program", required=True, help="Its full path in the machine"),
        Field("args", "Arguments", help="As a shell splits them"),
        Field("timeout", "Seconds at most", kind="number", default=DEFAULT_COMMAND_TIMEOUT)), payload=dict,
        tooltip="A program or script of the machine, once"),
    _action("poweroff", "Power off", "admin", tooltip="Stopped at once, as pulling the plug"),
    Action("copy", "Copy to a link", None, _copy_would, submit=_copy, params=_copy_params,
           applies=lambda ctx, vm: bool(ctx.services["machines"].links()),
           tooltip="The whole machine copied to a linked OmniaCLI, where it stays stopped"),
)


class MachineType(ListedType):
    name, label, plural, api_version = "machine", "Virtual machine", "Virtual machines", api.OBJECT_API
    about = "The virtual machines OmniaCLI starts and gives commands to: every action can be checked before it runs."
    needs = ("machines",)
    load_url = "/api/virtual-machines/load"
    form_template = "_machine_form.html"

    def listed(self, ctx: Context) -> dict[str, Listed]:
        return {vm.name: Listed(vm, vm.label, error=vm.error) for vm in ctx.services["machines"].all().values()}

    page_label = "VirtualBox: its VMs, templates and disks"

    def page(self, name: str = "") -> str:
        # each is changed on its own page, with its form
        return "" if name else "/vms"

    def choices(self, ctx: Context) -> dict:
        return ctx.services["machines"].form()

    async def form_data(self, ctx: Context, vm) -> dict:
        row = await ctx.services["machines"].row(vm)
        return {"name": vm.name, "label": row["label"], "role": row["role"], "type": row["type"],
                "backup": row["backup"], "values": row["settings"], "commands": row["commands"],
                "variables": row["variables"], "account": row["account"]}

    def pages(self, ctx: Context, vm) -> list[tuple[str, str]]:
        admin = ctx.caller is not None and ctx.caller.can("admin")
        shows = not vm.error and admin and ctx.services["machines"].can_show(vm)
        return ([("Screen", f"/vms/{quote(vm.name)}/screen")] if shows else []) + \
            [("Jobs", f"/jobs?machine={quote(vm.name)}")]

    def summary(self, vm) -> str:
        return vm.type + (f", {vm.role}" if vm.role else "")

    def actions(self) -> list[Action]:
        return list(ACTIONS)

    async def describe(self, ctx: Context, vm) -> View:
        row = await ctx.services["machines"].row(vm)
        view = View(facts=[("State", row["state"] + (f": {row['detail']}" if row["detail"] else "")),
                           ("Machine", row["describe"])])
        if vm.role:
            view.facts.append(("Role", vm.role))
        if row["uses_credentials"]:
            view.facts.append(("Commands as", row["account"] or "no account saved: its commands cannot run"))
        if vm.backup is not None:
            view.facts.append(("Its backup", str(vm.backup)))
        if row["shares"]:
            view.facts.append(("Shared spaces", ", ".join(
                s["name"] + (f" ({s['letter']}:)" if s["letter"] else "") + ("" if s["write"] else ", read only")
                for s in row["shares"])))
        if row["busy"]:
            view.notes.append(("warn", "A job is running on it, or a build holds it"))
        if row["idle_until"]:
            view.notes.append(("warn", f"Started for a command: shut down at {row['idle_until'][11:16]} "
                                       "if no other comes"))
        if vm.variables:
            view.tables.append(("Variables", ["In a recipe", "Here"], [
                [f"{{machine:{n}}}", v] for n, v in sorted(vm.variables.items())]))
        if vm.commands:
            # not their arguments: who may run them sees them in Check
            view.tables.append(("Commands", ["Command", "Program"], [
                [c.label or c.name, c.script] for c in vm.commands.values()]))
        return view

    async def used_by(self, ctx: Context, vm) -> list[str]:
        return ctx.services["machines"].used_by(vm.name)
