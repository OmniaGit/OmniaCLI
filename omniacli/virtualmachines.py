# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Virtual machines (docs/vms.md): a machine OmniaCLI starts, shuts down
and restarts, and later runs commands on, each as a job.

What a machine is comes from its type, a plugin (plugin_api.VmType): a
VirtualBox VM, later a Windows VM or a Docker container. A machine may name
a backup machine, on this OmniaCLI or on a linked one: the machine a job
goes to when this one is busy or does not answer (not used yet: the job
dispatcher is a later step).

They are kept in their own file (virtual_machines.yaml, next to the
servers), one mapping per machine, as a server's: the core reads its own
keys (type, label, backup) and gives the type the whole mapping, of which it
reads its own (VmType.parse_options):

    build-windows:
      type: vbox_linux
      label: The build VM
      role: build                              # or test (builds.py)
      backup: {vm: build-windows-2}            # or {link: office, vm: build}
      vm: OdooPLM 2.12 Compile                 # the type's own keys

A machine whose type is not installed, or whose settings its type refuses,
is kept as it is, with the reason, and offers no action until fixed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from .config import SERVER_NAME, ConfigError
from .jobs import JobFailed

_logger = logging.getLogger(__name__)

# the keys of a machine's mapping the core reads
CORE_KEYS = ("type", "label", "role", "backup", "commands", "variables", "shares")
# {machine:<name>} in a recipe: what is where on this machine
VARIABLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# what a machine is for (builds.py): it builds, or it installs and tests a
# build; no role, either
ROLES = ("build", "test")
MAX_NAME = 63
# a command's name: what omniacli machine run and the page call it by
COMMAND_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
DEFAULT_COMMAND_TIMEOUT = 3600
MAX_COMMAND_TIMEOUT = 24 * 3600



class StartFailed(JobFailed):
    """The machine could not be made to take the command (missing, unknown,
    a start that failed): the command did not run, so its backup may run
    it (app.run_in_machine)."""


class MachineRefused(Exception):
    """A machine's job refused before it starts: the page's routes answer
    it with its HTTP code, the MCP tools as a tool error."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code

@dataclass
class Command:
    """A command of a machine, called by its name: a program or script in
    the machine (its full path there), with its arguments."""

    name: str
    script: str
    args: list[str] = field(default_factory=list)
    label: str = ""
    timeout: int = DEFAULT_COMMAND_TIMEOUT

    def to_dict(self) -> dict:
        out: dict = {"script": self.script}
        if self.args:
            out["args"] = list(self.args)
        if self.label:
            out["label"] = self.label
        if self.timeout != DEFAULT_COMMAND_TIMEOUT:
            out["timeout"] = self.timeout
        return out


def parse_args(value, where: str) -> list[str]:
    """A list of strings, or one line split as a shell splits it."""
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError as exc:
            raise ConfigError(f"{where}: args: {exc}") from None
    if isinstance(value, list) and all(isinstance(a, (str, int, float)) for a in value):
        return [str(a) for a in value]
    raise ConfigError(f"{where}: args is a list of strings")


def parse_command(name: str, data, where: str) -> Command:
    where = f"{where}, command {name}"
    if not COMMAND_NAME.fullmatch(name or ""):
        raise ConfigError(f"{where}: a command's name is lower case letters, digits, _ and -, at most 32")
    if isinstance(data, str):
        data = {"script": data}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping {{script, args, label, timeout}} is needed")
    unknown = set(data) - {"script", "args", "label", "timeout"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    script = str(data.get("script") or "").strip()
    if not script:
        raise ConfigError(f"{where}: no script")
    try:
        timeout = int(DEFAULT_COMMAND_TIMEOUT if data.get("timeout") in (None, "") else data["timeout"])
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_COMMAND_TIMEOUT:
        raise ConfigError(f"{where}: timeout from 1 to {MAX_COMMAND_TIMEOUT} seconds")
    return Command(name=name, script=script, args=parse_args(data.get("args"), where),
                   label=str(data.get("label") or "").strip()[:200], timeout=timeout)


def parse_commands(value, where: str) -> dict[str, Command]:
    if value in (None, "", {}):
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: commands is a mapping of names")
    return {str(name): parse_command(str(name), data, where) for name, data in value.items()}


def parse_variables(value, where: str) -> dict[str, str]:
    """{name: value}, or its lines name=value: what a recipe names as
    {machine:<name>}, such as the path of a program on this machine."""
    if value in (None, "", {}):
        return {}
    if isinstance(value, str):
        rows = [line.strip().partition("=") for line in value.splitlines() if line.strip()]
        if not all(equal for _, equal, _ in rows):
            raise ConfigError(f"{where}: its variables are name=value, one for each line")
        value = {name.strip(): given for name, _, given in rows}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: variables is a mapping of names")
    out = {}
    for name, given in value.items():
        given = str(given if given is not None else "").strip()
        if not VARIABLE.fullmatch(str(name)):
            raise ConfigError(f"{where}: the variable {name!r}: lower case letters, digits, - and _, up to 32")
        if not given or "\n" in given or "{" in given:
            raise ConfigError(f"{where}: the variable {name} is one line, with no {{")
        out[str(name)] = given
    return out


@dataclass
class Backup:
    """The machine a job goes to when this one cannot take it: vm on this
    OmniaCLI (link ""), or on the linked OmniaCLI link."""

    vm: str
    link: str = ""

    def to_dict(self) -> dict:
        return {"vm": self.vm, **({"link": self.link} if self.link else {})}

    def __str__(self) -> str:
        return f"{self.vm} on {self.link}" if self.link else self.vm


@dataclass
class VirtualMachine:
    name: str
    type: str
    label: str = ""
    # build, test or "" (builds.py)
    role: str = ""
    backup: Backup | None = None
    # its commands, by name
    commands: dict[str, Command] = field(default_factory=dict)
    # {name: value}: what a recipe names as {machine:<name>}
    variables: dict[str, str] = field(default_factory=dict)
    # the shared spaces it sees (vmshares.py): None, all of them
    shares: list[str] | None = None
    # what the type's parse_options returned (None while error is set)
    options: Any = None
    # the whole mapping as the file has it: written back unchanged when the
    # type is missing
    data: dict = field(default_factory=dict)
    # why the machine cannot be used (no such type, settings refused)
    error: str = ""

    @property
    def key(self) -> str:
        """The key of its jobs."""
        return f"vm/{self.name}"


def check_name(name: str) -> None:
    if not SERVER_NAME.fullmatch(name or "") or len(name) > MAX_NAME:
        raise ConfigError("A machine's name is letters, digits and . _ - , at most 63")


# a machine named by a build (builds.py): here, or on a linked OmniaCLI
MachineRef = Backup


def parse_machine_ref(value, where: str) -> MachineRef:
    """A machine of this OmniaCLI ("build-windows"), or of a linked one:
    "office:build-windows" or {vm: build-windows, link: office}."""
    if isinstance(value, str):
        link, _, vm = value.strip().rpartition(":")
        value = {"vm": vm, **({"link": link} if link else {})}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a machine is <machine>, <link>:<machine> or {{vm, link}}")
    vm, link = str(value.get("vm") or "").strip(), str(value.get("link") or "").strip()
    if not vm:
        raise ConfigError(f"{where}: a machine with no name")
    if not SERVER_NAME.fullmatch(vm) or (link and not SERVER_NAME.fullmatch(link)):
        raise ConfigError(f"{where}: a machine's and a link's names are letters, digits and . _ -")
    unknown = set(value) - {"vm", "link"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    return MachineRef(vm=vm, link=link)


def parse_backup(value, where: str) -> Backup | None:
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: backup is a mapping {{vm: <machine>, link: <link>}}")
    vm, link = str(value.get("vm") or "").strip(), str(value.get("link") or "").strip()
    if not vm:
        raise ConfigError(f"{where}: backup names no vm")
    if not SERVER_NAME.fullmatch(vm) or (link and not SERVER_NAME.fullmatch(link)):
        raise ConfigError(f"{where}: backup's vm and link are letters, digits and . _ -")
    unknown = set(value) - {"vm", "link"}
    if unknown:
        raise ConfigError(f"{where}: backup has no key {', '.join(sorted(unknown))}")
    return Backup(vm=vm, link=link)


def parse_machine(name: str, data, types: dict) -> VirtualMachine:
    """One machine; types: {name: VmType} of the loaded plugins. A type that
    is missing, or settings it refuses, give a machine with error set."""
    where = f"virtual machine {name}"
    check_name(name)
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping is needed")
    type_name = str(data.get("type") or "").strip()
    if not type_name:
        raise ConfigError(f"{where}: no type")
    label = str(data.get("label") or "").strip()
    role = str(data.get("role") or "").strip()
    if role and role not in ROLES:
        raise ConfigError(f"{where}: role is {' or '.join(ROLES)}")
    backup = parse_backup(data.get("backup"), where)
    if backup is not None and not backup.link and backup.vm == name:
        raise ConfigError(f"{where}: it cannot be its own backup")
    commands = parse_commands(data.get("commands"), where)
    variables = parse_variables(data.get("variables"), where)
    shares = data.get("shares")
    if shares is not None and not (isinstance(shares, list) and all(isinstance(x, str) for x in shares)):
        raise ConfigError(f"{where}: shares is a list of share names")
    vm = VirtualMachine(name=name, type=type_name, label=label, role=role, backup=backup, commands=commands,
                        variables=variables, data=dict(data),
                        shares=sorted(set(shares)) if shares is not None else None)
    vm_type = types.get(type_name)
    if vm_type is None:
        vm.error = f"no plugin of the type {type_name} is loaded"
        return vm
    try:
        vm.options = vm_type.parse_options(dict(data), where)
    except ConfigError as exc:
        vm.error = str(exc)
    return vm


def check_backups(vms: dict[str, VirtualMachine], links: set[str]) -> list[str]:
    """What is wrong in the backups: a machine missing here, a link that
    does not exist (what the machine there is, only that OmniaCLI knows)."""
    problems = []
    for vm in vms.values():
        b = vm.backup
        if b is None:
            continue
        if b.link and b.link not in links:
            problems.append(f"{vm.name}: its backup's link {b.link} does not exist")
        elif not b.link and b.vm not in vms:
            problems.append(f"{vm.name}: its backup {b.vm} is no machine of this OmniaCLI")
    return problems


def to_dict(vm: VirtualMachine, vm_type=None) -> dict:
    """The mapping written to the file: the core's keys, then the type's
    (as its options_to_dict gives them), or the mapping as it was read when
    the type cannot say."""
    if vm.error or vm_type is None:
        own = {k: v for k, v in vm.data.items() if k not in CORE_KEYS}
    else:
        own = {k: v for k, v in vm_type.options_to_dict(vm.options).items() if k not in CORE_KEYS}
    out: dict = {"type": vm.type}
    if vm.label:
        out["label"] = vm.label
    if vm.role:
        out["role"] = vm.role
    if vm.backup is not None:
        out["backup"] = vm.backup.to_dict()
    if vm.commands:
        out["commands"] = {name: vm.commands[name].to_dict() for name in sorted(vm.commands)}
    if vm.variables:
        out["variables"] = dict(sorted(vm.variables.items()))
    if vm.shares is not None:
        out["shares"] = list(vm.shares)
    out.update(own)
    return out


def load(path: Path, types: dict) -> dict[str, VirtualMachine]:
    """The machines of the file; no file, none. ConfigError when the file
    cannot be read or a machine's core keys are wrong."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a mapping of machines is needed")
    return {str(name): parse_machine(str(name), value, types) for name, value in data.items()}


def save(path: Path, vms: dict[str, VirtualMachine], types: dict) -> None:
    """Written atomically, sorted by name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {name: to_dict(vms[name], types.get(vms[name].type)) for name in sorted(vms, key=str.lower)}
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)


# --- what the machines use, for their rows on the Dashboard -------------------


class LoadSampler:
    """Every INTERVAL seconds, what each running machine uses (its type's
    usage): CPU, and the rates of its network counters; its disks every
    DISKS_EVERY seconds. The points of the last KEEP samples are kept in
    memory, as the machine's own load is (metrics.Sampler).

    machines: a callable giving {name: VirtualMachine} (the file, read
    again at every sample); types: a callable giving {name: VmType}."""

    INTERVAL = 5.0
    DISKS_EVERY = 60.0
    KEEP = 180  # 15 minutes
    # a type's usage or disks that take longer are left for this round
    CALL_TIMEOUT = 10.0

    def __init__(self, machines: Callable[[], dict], types: Callable[[], dict]):
        self._machines, self._types = machines, types
        self.points: dict[str, deque] = {}
        self.disks: dict[str, list[dict]] = {}
        self.running: dict[str, bool] = {}
        self._prev: dict[str, tuple[float, int | None, int | None]] = {}
        self._disks_at: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        # the clock of the rates (the tests give their own)
        self.clock = time.monotonic

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            try:
                await self.sample()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - sampling must never stop
                _logger.exception("Sampling the virtual machines failed")
            await asyncio.sleep(self.INTERVAL)

    async def sample(self) -> None:
        try:
            vms = self._machines()
        except ConfigError:
            return
        types = self._types()
        for gone in set(self.points) - set(vms):
            for kept in (self.points, self.disks, self.running, self._prev, self._disks_at):
                kept.pop(gone, None)
        usable = [vm for vm in vms.values()
                  if not vm.error and vm.type in types and types[vm.type].available() is None]
        await asyncio.gather(*(self._sample_one(vm, types[vm.type]) for vm in usable))

    async def _sample_one(self, vm: VirtualMachine, vm_type) -> None:
        now = self.clock()
        try:
            usage = await asyncio.wait_for(vm_type.usage(vm), self.CALL_TIMEOUT)
        except Exception:  # noqa: BLE001 - a type's failure is no usage
            usage = None
        self.running[vm.name] = usage is not None
        if usage is None:
            # a gap: the next start begins from new counters
            self._prev.pop(vm.name, None)
        else:
            point = {"t": int(time.time()), "cpu": usage.cpu, "rx": None, "tx": None}
            if usage.memory is not None:
                # as the machine's own: percent of its memory, and the bytes for the tooltip
                point.update(mem_used=usage.memory, mem_total=usage.memory_total,
                             mem=round(usage.memory / usage.memory_total * 100, 1) if usage.memory_total else None)
            previous = self._prev.get(vm.name)
            self._prev[vm.name] = (now, usage.rx_bytes, usage.tx_bytes)
            if previous is not None and now > previous[0]:
                seconds = now - previous[0]
                for key, value, before in (("rx", usage.rx_bytes, previous[1]), ("tx", usage.tx_bytes, previous[2])):
                    if value is not None and before is not None:
                        # a counter that went back (a restart) is no traffic
                        point[key] = round(max(value - before, 0) / seconds)
            self.points.setdefault(vm.name, deque(maxlen=self.KEEP)).append(point)
        if now - self._disks_at.get(vm.name, -self.DISKS_EVERY) >= self.DISKS_EVERY:
            self._disks_at[vm.name] = now
            try:
                self.disks[vm.name] = list(await asyncio.wait_for(vm_type.disks(vm), self.CALL_TIMEOUT))
            except Exception:  # noqa: BLE001
                pass

    def series(self, name: str, since: float = 0) -> list[dict]:
        return [p for p in self.points.get(name, ()) if p["t"] > since]
