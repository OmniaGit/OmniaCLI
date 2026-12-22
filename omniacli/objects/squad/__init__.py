# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Squad: machines and balancers that all do what it is asked, together,
each with a job of its own; the squad ends when all have ended, with one line
for each. One that fails stops no other, and is not done again."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace

from ...jobs import SUCCESS
from ...virtualmachines import COMMAND_NAME, DEFAULT_COMMAND_TIMEOUT
from .. import api
from ..api import Action, ActionRefused, ConfigError, Context, Field, JobFailed, ObjectType, Port, Table, View

# the types whose objects it takes: both have the actions run and script
TYPES = ("balancer", "machine")
RUN, SCRIPT = "run", "script"


@dataclass
class Member:
    type: str
    name: str
    title: str
    command: str = ""
    args: str = ""

    @property
    def ref(self) -> str:
        return f"{self.type}:{self.name}"

    def values(self, action: str, values: dict) -> dict:
        """What it is asked: its own command, its own arguments after the others."""
        if action == RUN:
            return {"command": self.command or values["command"]}
        return {**values, "args": " ".join(a for a in (values.get("args") or "", self.args) if a)}


@dataclass
class Squad:
    name: str
    members: list[Member] = field(default_factory=list)


async def _command_params(ctx: Context, obj: Squad) -> list[Field]:
    """The commands of the members that name none of their own."""
    commands: dict[str, str] = {}
    asked = {m.ref: m for m in obj.members if not m.command}
    for member in asked.values():
        try:
            for f in await ctx.services["objects"].params(member.type, member.name, RUN, ctx.caller):
                if f.key == "command":
                    commands.update({v: text for v, text in f.choices if v not in commands})
        except ActionRefused:
            continue  # its Check says why
    if not asked:
        return [Field("command", "Command", kind="select", choices=(("", "each its own"),))]
    return [Field("command", "Command", kind="select", required=True, choices=tuple(sorted(commands.items())))]


def _action(id: str, label: str, role: str, **more) -> Action:
    async def run(ctx, job, obj, values):
        objects, started, results = ctx.services["objects"], {}, {}
        try:
            for member in obj.members:
                try:
                    one = await objects.start(member.type, member.name, id, ctx.caller, member.values(id, values),
                                              f"squad {obj.name}: {job.id}")
                except ActionRefused as exc:
                    results[member.title] = f"not started: {exc}"
                    job.log(f"--- {member.title}: not started: {exc}")
                    continue
                started[member.title] = one
                job.log(f"--- {member.title}: the job {one.id}")
            await asyncio.gather(*(objects.jobs.wait(one) for one in started.values()))
        except asyncio.CancelledError:
            for one in started.values():
                objects.jobs.stop(one.id, f"the job {job.id}")
            raise
        rows = []
        for member in obj.members:
            one = started.get(member.title)
            if one is not None:
                results[member.title] = "ok" if one.status == SUCCESS else f"{one.status}: {one.error or 'no reason'}"
            rows.append({"member": member.title, "ended": results[member.title], "job": one.id if one else "",
                         "machine": ", ".join(one.on_machines) if one else ""})
        # kept when some failed too: it is what the squad is for
        job.result = {**(job.result or {}), "report": rows}
        job.log("")
        for row in rows:
            job.log(f"--- {row['member']}: " + ("OK" if row["ended"] == "ok" else f"FAIL {row['ended']}")
                    + (f" (on {row['machine']})" if row["machine"] else ""))
        bad = [r["member"] for r in rows if r["ended"] != "ok"]
        if bad:
            raise JobFailed(f"{len(bad)} of {len(rows)} failed: {', '.join(bad)}")
        return {"report": rows}

    async def simulate(ctx, obj, values):
        async def one(member):
            try:
                return await ctx.services["objects"].simulate(member.type, member.name, id, ctx.caller,
                                                              member.values(id, values))
            except ActionRefused as exc:
                out = api.Simulation()
                out.stop(str(exc))
                return out
        found = await asyncio.gather(*(one(m) for m in obj.members))
        return api.Simulation(lines=[(level, f"{m.title}: {text}") for m, sim in zip(obj.members, found)
                                     for level, text in sim.lines])
    return Action(id, label, run, simulate, role=role, alone=False,
                  outputs=(Port("report", api.REPORT, "How each ended"),), **more)


ACTIONS = (
    _action(RUN, "Run a command", "developer", params=_command_params,
            tooltip="The same command on every member, all together; a member with a command of its own runs that"),
    _action(SCRIPT, "Run a program", "admin", params=(
        Field("script", "Program", required=True, help="Its full path in the machines"),
        Field("args", "Arguments", help="As a shell splits them; those of each member come after"),
        Field("timeout", "Seconds at most", kind="number", default=DEFAULT_COMMAND_TIMEOUT)),
        tooltip="The same program on every member, all together, each with its own arguments added"),
)


class SquadType(ObjectType):
    name, label, plural, api_version = "squad", "Squad", "Squads", api.OBJECT_API
    about = ("Machines and balancers that all do what the squad is asked, together: the tests of a program on every "
             "system, for one. It ends when all have, with how each ended.")
    needs = ("objects",)

    def fields(self) -> list:
        return [Table("members", "Members", (
            Field("member", "Machine or balancer", kind="select", required=True),
            Field("title", "Title", placeholder="its name"),
            Field("command", "Its own command", placeholder="the one asked"),
            Field("args", "Its own arguments", placeholder="none", help="Added when the squad runs a program")),
            help="Every one does it. A machine may be there twice, with another title: it does one thing at a time.")]

    def choices(self, ctx: Context) -> dict[str, list]:
        objects = ctx.services["objects"]
        return {"members.member": [("", "choose…"), *(
            (f"{t}:{n}", f"{n} ({t})") for t in TYPES for n in sorted(objects.names(t), key=str.lower))]}

    def parse(self, name: str, data: dict) -> Squad:
        rows = data.get("members") or []
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ConfigError(f"{name}: members is a list of {{member, title, command, args}}")
        members = []
        for row in rows:
            row = {k: str(row.get(k) or "").strip() for k in ("member", "title", "command", "args")}
            type_name, _, member = row["member"].partition(":")
            if type_name not in TYPES or not member:
                raise ConfigError(f"{name}: a member is {' or '.join(t + ':<name>' for t in TYPES)}, "
                                  f"not {row['member']!r}")
            if row["command"] and not COMMAND_NAME.fullmatch(row["command"]):
                raise ConfigError(f"{name}: {row['command']!r} is not a command's name")
            members.append(Member(type_name, member, row["title"] or member, row["command"], row["args"]))
        if not members:
            raise ConfigError(f"{name}: at least one member is needed")
        titles = [m.title for m in members]
        twice = sorted({t for t in titles if titles.count(t) > 1})
        if twice:
            raise ConfigError(f"{name}: two members are {', '.join(twice)}: give each a title of its own")
        return Squad(name, members)

    def to_dict(self, obj: Squad) -> dict:
        return {"members": [{"member": m.ref, **({"title": m.title} if m.title != m.name else {}),
                             **({"command": m.command} if m.command else {}), **({"args": m.args} if m.args else {})}
                            for m in obj.members]}

    def summary(self, obj: Squad) -> str:
        return ", ".join(m.title for m in obj.members)

    def actions(self) -> list[Action]:
        return list(ACTIONS)

    def uses(self, obj: Squad) -> list[tuple[str, str]]:
        return [(m.type, m.name) for m in obj.members]

    def follow(self, obj: Squad, type: str, old: str, new: str) -> Squad:
        # a title that was its name follows it, unless another has that one
        taken = {m.title for m in obj.members}
        return Squad(obj.name, [replace(m, name=new, title=new if m.title == old and new not in taken else m.title)
                               if (m.type, m.name) == (type, old) else m for m in obj.members])

    async def conflict(self, ctx: Context, obj: Squad, others: dict) -> str:
        for m in obj.members:
            if m.name not in ctx.services["objects"].names(m.type):
                return f"There is no {m.type} {m.name}"
        return ""

    async def describe(self, ctx: Context, obj: Squad) -> View:
        return View(tables=[("Members", ["Title", "Done by", "Its own command", "Its own arguments"], [
            [m.title, f"{m.type} {m.name}", m.command or "–", m.args or "–"] for m in obj.members])])
