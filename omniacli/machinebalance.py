# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One of several equivalent machines, here or of linked OmniaCLIs, to run a
command or a program: the least loaded of those free now.

- out: a machine that cannot be used (no such machine, no such command, its
  link does not answer, a start that failed): left out, and why is told;
- busy: a job runs on it or waits for it, or a build holds it;
- free ones: that of the computer with the lowest load, the higher of its CPU
  and its memory over the last minute. Within TIE points it is a tie: a
  machine of this computer first (no files to send), then the list's order;
- all busy: it waits for the first that is free, first come first served.

A command that ran and failed is not run again elsewhere: only a machine that
could not be started leaves its place to another."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from .config import ConfigError
from .jobs import Job, JobFailed
from .links import LIST_TIMEOUT, describe_error, link_headers
from .virtualmachines import MachineRef, StartFailed, VirtualMachine, parse_command

FREE, BUSY, OUT = "free", "busy", "out"
TIE = 10  # points of load
WAIT = 5  # seconds between two looks while all are busy
_LAST = 12  # points of load of the last minute (one every 5 seconds)
_SINCE = 300  # the clocks of two computers may differ by some minutes


def ref_text(ref: MachineRef) -> str:
    """As it is written: <machine> or <link>:<machine>."""
    return f"{ref.link}:{ref.vm}" if ref.link else ref.vm


@dataclass
class Candidate:
    ref: MachineRef
    state: str = OUT
    why: str = ""  # busy or out
    # stopped, running...
    machine_state: str = ""
    # percent of its computer, None when it is not known
    load: float | None = None
    commands: dict[str, str] = field(default_factory=dict)  # name -> label
    # the names of its variables; None: an OmniaCLI of before does not say
    variables: set[str] | None = None

    @property
    def name(self) -> str:
        return ref_text(self.ref)

    @property
    def load_text(self) -> str:
        return "load not known" if self.load is None else f"load {self.load:.0f}%"


def load_of(points: list[dict]) -> float | None:
    """The load told by the points of a computer (metrics.Sampler.machine):
    the higher of CPU and memory, each its mean over the last minute."""
    means = []
    for key in ("cpu", "mem"):
        values = [p[key] for p in points[-_LAST:] if p.get(key) is not None]
        if values:
            means.append(sum(values) / len(values))
    return round(max(means), 1) if means else None


def choose(found: list[Candidate]) -> Candidate | None:
    """Which of them, in the list's order, takes the work now; None: none is free."""
    free = [c for c in found if c.state == FREE]
    if not free:
        return None

    def load(c: Candidate) -> float:
        return 100.0 if c.load is None else c.load
    best = min(load(c) for c in free)
    tied = [c for c in free if load(c) - best <= TIE]
    return next((c for c in tied if not c.ref.link), tied[0])


def first_usable(found: list[Candidate]) -> Candidate | None:
    """The first of the list that can be used, free or busy (it is waited
    for); None: none can."""
    return next((c for c in found if c.state != OUT), None)


@dataclass
class Balance:
    """What it needs of the application (app.py), which knows its machines."""

    settings: Any
    jobs: Any
    links: Any  # links.LinkClients
    sampler: Any
    # machines() -> {name: VirtualMachine}
    machines: Callable[[], dict[str, VirtualMachine]]
    # row(vm): as the page shows it, its state read now (async)
    row: Callable[[VirtualMachine], Awaitable[dict]]
    # holder(vm) -> why no other job may take it now ("" it may)
    holder: Callable[[VirtualMachine], str]
    # taking(job, vm): holds a free machine for the job (async context manager)
    taking: Callable[..., Any]
    # run_here(job, vm, command), run_there(job, link, machine, what, payload,
    # seen_by, user) (async): StartFailed when the machine could not take it
    run_here: Callable[..., Awaitable[None]]
    run_there: Callable[..., Awaitable[None]]

    def __post_init__(self) -> None:
        # by who balances: its jobs that wait, one after the other
        self._turns: dict[str, asyncio.Lock] = {}
        self.waiting: dict[str, int] = {}
        # the linked machines this OmniaCLI's jobs were just sent to
        self._sent: set[str] = set()

    # --- the machines now ------------------------------------------------------

    async def _here(self, ref: MachineRef) -> Candidate:
        found = Candidate(ref, load=load_of(self.sampler.machine_series()))
        vm = self.machines().get(ref.vm)
        if vm is None:
            found.why = "there is no such machine"
            return found
        self._judge(found, await self.row(vm), self.holder(vm) if not vm.error else "")
        return found

    @staticmethod
    def _judge(found: Candidate, row: dict, holder: str = "") -> None:
        """found, from the machine's row, the same here and on a link."""
        found.machine_state = row.get("state") or ""
        found.commands = {c["name"]: c.get("label") or c["name"] for c in row.get("commands") or []}
        found.variables = set(row["variables"]) if "variables" in row else None
        if row.get("error"):
            found.why = row["error"]
        elif not row.get("can_run"):
            found.why = "a machine of its type runs no commands"
        elif found.machine_state in ("missing", "unknown"):
            found.why = f"it is {found.machine_state}" + (f": {row['detail']}" if row.get("detail") else "")
        elif row.get("uses_credentials") and not row.get("account"):
            found.why = "no account saved: its commands cannot run"
        elif holder or row.get("busy"):
            found.state, found.why = BUSY, holder or "a job runs on it, or a build holds it"
        else:
            found.state = FREE

    async def _rows_there(self, name: str, user: str) -> tuple[dict[str, dict], float | None, str]:
        """The rows of a linked OmniaCLI's machines by name, its computer's
        load, and why they cannot be read."""
        link = self.settings.link_targets.get(name)
        if link is None:
            return {}, None, f"there is no link {name}"
        why = self.links.unreachable(link)
        if why:
            return {}, None, f"{name} does not answer: {why}"
        client, headers = self.links.client(link), link_headers(link, user, "admin")
        try:
            machines, load = await asyncio.gather(
                client.get("/api/virtual-machines", headers=headers, timeout=LIST_TIMEOUT),
                client.get("/api/metrics", headers=headers, timeout=LIST_TIMEOUT, params={"machine_only": "true"}),
                return_exceptions=True)
            if isinstance(machines, BaseException):
                raise machines
        except httpx.HTTPError as exc:
            self.links.answered(link, exc)
            return {}, None, f"{name} does not answer: {describe_error(exc)}"
        self.links.answered(link)
        if machines.status_code != 200:
            return {}, None, f"{name} answered {machines.status_code}" + (
                ": its machines need the admin role there" if machines.status_code in (401, 403) else "")
        points = [] if isinstance(load, BaseException) or load.status_code != 200 else load.json().get("machine", [])
        return {m["name"]: m for m in machines.json().get("machines", [])}, load_of(points), ""

    async def look(self, refs: list[MachineRef], user: str = "", command: str = "") -> list[Candidate]:
        """Every machine as it is now, in the list's order; command: one they
        must have. Each link is asked once, all together."""
        names = list(dict.fromkeys(r.link for r in refs if r.link))
        there = dict(zip(names, await asyncio.gather(*(self._rows_there(n, user) for n in names))))

        async def one(ref: MachineRef) -> Candidate:
            if not ref.link:
                return await self._here(ref)
            rows, load, why = there[ref.link]
            found = Candidate(ref, why=why, load=load)
            if not why and ref.vm not in rows:
                found.why = f"{ref.link} has no such machine"
            elif not why:
                self._judge(found, rows[ref.vm], "a job of this OmniaCLI was sent to it"
                            if ref_text(ref) in self._sent else "")
            return found
        out = list(await asyncio.gather(*(one(r) for r in refs)))
        for found in out:
            if command and found.state != OUT and command not in found.commands:
                found.state, found.why = OUT, f"it has no command {command}"
        return out

    async def names_there(self, user: str = "") -> list[str]:
        """The machines of the linked OmniaCLIs that answer, as they are written."""
        links = sorted(self.settings.link_targets)
        found = await asyncio.gather(*(self._rows_there(n, user) for n in links))
        return [f"{link}:{name}" for link, (rows, _, _) in zip(links, found) for name in sorted(rows)]

    # --- the work -----------------------------------------------------------------

    async def _next(self, job: Job, refs: list[MachineRef], user: str, command: str,
                    failed: dict[str, str]) -> Candidate:
        """The machine that takes it, waiting while all are busy."""
        said = ""
        while True:
            found = await self.look(refs, user, command)
            for one in found:
                if one.name in failed:
                    one.state, one.why = OUT, failed[one.name]
            chosen = choose(found)
            told = "; ".join(f"{c.name}: {c.why}" for c in found if c.state != FREE)
            if chosen is not None:
                others = "; ".join(f"{c.name}: {c.why or c.load_text}" for c in found if c is not chosen)
                job.log(f"--- {chosen.name} takes it ({chosen.load_text})" + (f"; {others}" if others else ""))
                return chosen
            if all(c.state == OUT for c in found):
                raise JobFailed(f"no machine can take it: {told}")
            if told != said:
                job.log(f"--- waiting for the first that is free ({told})")
                said = told
            await asyncio.sleep(WAIT)

    async def run(self, job: Job, turn: str, refs: list[MachineRef], what: str, payload: dict, user: str) -> str:
        """what: "run" (payload command) or "script" (payload script, args,
        timeout), done by one of the machines; its name. turn: who balances."""
        command = str(payload.get("command") or "") if what == "run" else ""
        failed: dict[str, str] = {}
        own, seen_by = list(job.instances), [r.vm for r in refs if not r.link]
        while True:
            async with contextlib.AsyncExitStack() as held:
                self.waiting[turn] = self.waiting.get(turn, 0) + 1
                try:
                    async with self._turns.setdefault(turn, asyncio.Lock()):
                        chosen = await self._next(job, refs, user, command, failed)
                        ref = chosen.ref
                        if ref.link:
                            self._sent.add(chosen.name)
                            held.callback(self._sent.discard, chosen.name)
                        else:
                            vm = self.machines().get(ref.vm)
                            if vm is None or self.holder(vm):
                                continue  # taken, or gone, since it was looked at
                            await held.enter_async_context(self.taking(job, vm))
                finally:
                    self.waiting[turn] -= 1
                job.machines = [chosen.name]
                job.result = {**(job.result or {}), "machine": chosen.name}
                try:
                    if ref.link:
                        await self.run_there(job, self.settings.link_targets[ref.link], ref.vm, what, payload,
                                             seen_by, user)
                    else:
                        cmd = vm.commands.get(command) if what == "run" else self.once(payload, ref.vm)
                        if cmd is None:
                            raise StartFailed(f"{ref.vm} has no command {command}")
                        await self.run_here(job, vm, cmd)
                    return chosen.name
                except StartFailed as exc:
                    failed[chosen.name] = str(exc)
                    job.log(f"FAILED to start {chosen.name}: {exc}")
                finally:
                    job.instances = own

    @staticmethod
    def once(payload: dict, where: str):
        """The program of a payload; JobFailed when it cannot be one."""
        try:
            return parse_command("once", {k: payload.get(k) for k in ("script", "args", "timeout", "label")}, where)
        except ConfigError as exc:
            raise JobFailed(str(exc).replace(", command once", "")) from None

    async def would(self, refs: list[MachineRef], what: str, payload: dict, user: str) -> list[tuple[str, str]]:
        """What run would do now, as a simulation's lines."""
        command = str(payload.get("command") or "") if what == "run" else ""
        found = await self.look(refs, user, command)
        lines = [("warn", f"{c.name} is left out: {c.why}") if c.state == OUT else
                 ("ok", f"{c.name} is " + (f"busy ({c.why})" if c.state == BUSY else "free") + f", {c.load_text}")
                 for c in found]
        chosen = choose(found)
        if all(c.state == OUT for c in found):
            return [*lines, ("stop", "No machine can take it")]
        if chosen is None:
            lines.append(("warn", "All are busy: it waits for the first that is free"))
        else:
            lines.append(("ok", f"Now {chosen.name} would take it"
                          + (": it is started first" if chosen.machine_state == "stopped" else "")))
        if what == "run":
            lines.append(("ok", f"It runs its command {command}"))
        else:
            cmd = self.once(payload, "the program")
            lines.append(("ok", f"It runs {cmd.script} {shlex.join(cmd.args)}".rstrip()))
        lines.append(("later", "Which machine is the least loaded when it starts, and how it ends"))
        return lines
