# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Balancer: equivalent machines, here and of linked OmniaCLIs. What it is
asked is done by one of them, the least loaded of those free
(machinebalance.py says how it is chosen)."""

from __future__ import annotations

from dataclasses import dataclass, field

from ...machinebalance import FREE, OUT, choose, ref_text
from ...virtualmachines import DEFAULT_COMMAND_TIMEOUT, MachineRef, parse_machine_ref
from .. import api
from ..api import Action, ActionRefused, ConfigError, Context, Field, ObjectType, Port, Table, View

MACHINE = "machine"  # the type of its machines, and the output that names the one that did it


@dataclass
class Balancer:
    name: str
    machines: list[MachineRef] = field(default_factory=list)


def _user(ctx: Context) -> str:
    """As a linked OmniaCLI is told."""
    return ctx.caller.name if ctx.caller is not None else ""


async def _command_params(ctx: Context, obj: Balancer) -> list[Field]:
    found = await ctx.services["balance"].look(obj.machines, _user(ctx))
    commands: dict[str, str] = {}
    for one in found:
        # one left out now too: it may be there when it is asked again
        commands = {**one.commands, **commands}
    if not commands:
        why = "; ".join(f"{c.name}: {c.why}" for c in found if c.why)
        raise ActionRefused("No machine has a command" + (f" ({why})" if why else ""))
    return [Field("command", "Command", kind="select", required=True, choices=tuple(sorted(commands.items())))]


def _action(id: str, label: str, role: str, **more) -> Action:
    async def run(ctx, job, obj, values):
        return {MACHINE: await ctx.services["balance"].run(job, obj.name, obj.machines, id, values, _user(ctx))}

    async def simulate(ctx, obj, values):
        return api.Simulation(lines=await ctx.services["balance"].would(obj.machines, id, values, _user(ctx)))
    # its jobs run together, each on a machine of its own
    return Action(id, label, run, simulate, role=role, alone=False,
                  outputs=(Port(MACHINE, api.TEXT, "Done by"),), **more)


ACTIONS = (
    _action("run", "Run a command", "developer", params=_command_params,
            tooltip="One of the machines' defined commands, on the least loaded of those free"),
    _action("script", "Run a program", "admin", params=(
        Field("script", "Program", required=True, help="Its full path in the machines"),
        Field("args", "Arguments", help="As a shell splits them"),
        Field("timeout", "Seconds at most", kind="number", default=DEFAULT_COMMAND_TIMEOUT)),
        tooltip="A program or script of the machines, once, on the least loaded of those free"),
)


class BalancerType(ObjectType):
    name, label, plural, api_version = "balancer", "Balancer", "Balancers", api.OBJECT_API
    about = ("Equivalent machines, here and of linked OmniaCLIs: what a balancer is asked is done by one of them, "
             "the least loaded of those free; while all are busy, it waits.")
    needs = ("balance",)

    def fields(self) -> list:
        return [Table("machines", "Machines", (Field(MACHINE, "Machine", kind="select", required=True),),
                      help="Machines that can do the same work. At the same load one of this computer is taken "
                           "first, then the first of the list.")]

    async def choices(self, ctx: Context) -> dict[str, list]:
        balance = ctx.services["balance"]
        names = [*sorted(balance.machines(), key=str.lower), *await balance.names_there(_user(ctx))]
        return {f"machines.{MACHINE}": [("", "choose…"), *((n, n) for n in names)]}

    def parse(self, name: str, data: dict) -> Balancer:
        rows = data.get("machines") or []
        if not isinstance(rows, list):
            raise ConfigError(f"{name}: machines is a list")
        refs = [parse_machine_ref(r.get(MACHINE) if isinstance(r, dict) else r, name) for r in rows]
        texts = [ref_text(r) for r in refs]
        if not refs:
            raise ConfigError(f"{name}: at least one machine is needed")
        twice = sorted({t for t in texts if texts.count(t) > 1})
        if twice:
            raise ConfigError(f"{name}: {', '.join(twice)} given twice")
        return Balancer(name, refs)

    def to_dict(self, obj: Balancer) -> dict:
        return {"machines": [{MACHINE: ref_text(r)} for r in obj.machines]}

    def summary(self, obj: Balancer) -> str:
        return ", ".join(ref_text(r) for r in obj.machines)

    def actions(self) -> list[Action]:
        return list(ACTIONS)

    def uses(self, obj: Balancer) -> list[tuple[str, str]]:
        return [(MACHINE, r.vm) for r in obj.machines if not r.link]

    def follow(self, obj: Balancer, type: str, old: str, new: str) -> Balancer:
        return Balancer(obj.name, [MachineRef(vm=new) if type == MACHINE and not r.link and r.vm == old else r
                                   for r in obj.machines])

    async def conflict(self, ctx: Context, obj: Balancer, others: dict) -> str:
        balance = ctx.services["balance"]
        known, links = balance.machines(), balance.settings.link_targets
        for ref in obj.machines:
            if ref.link and ref.link not in links:
                return f"There is no link {ref.link}"
            if not ref.link and ref.vm not in known:
                return f"There is no machine {ref.vm}"
        return ""

    async def describe(self, ctx: Context, obj: Balancer) -> View:
        balance = ctx.services["balance"]
        found = await balance.look(obj.machines, _user(ctx))
        chosen = choose(found)
        waiting = balance.waiting.get(obj.name, 0)
        view = View(facts=[("Now", f"{chosen.name} would take it" if chosen else "none is free"),
                           ("Waiting", str(waiting) if waiting else "nobody")])
        view.tables.append(("Machines", ["Machine", "Now", "Its state", "Load of its computer"], [
            [c.name, "free" if c.state == FREE else f"{'left out' if c.state == OUT else 'busy'}: {c.why}",
             c.machine_state or "–", "–" if c.load is None else f"{c.load:.0f}%"] for c in found]))
        usable = [c for c in found if c.state != OUT]
        for c in usable:
            lacks = sorted({n for o in usable for n in o.commands} - set(c.commands))
            if lacks:
                view.notes.append(("warn", f"{c.name} has no command {', '.join(lacks)}: it never does "
                                           f"{'it' if len(lacks) == 1 else 'them'}"))
        return view
