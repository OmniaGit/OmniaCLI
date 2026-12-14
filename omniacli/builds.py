# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Builds (docs/vms.md): a program built on a build machine and then
installed on test machines, each step a job, as one build job.

A build is defined once and run whenever it is wanted. Its definition
says:

- build_on: the machines that may build it, on this OmniaCLI or on a
  linked one; the build takes the first free one;
- sync: the shared spaces (vmshares.py) its files are in, each whole or a
  folder of it (<space>/<folder>): synced with the link before and after
  each step of the script on a machine of a linked OmniaCLI;
- install_on: the machines that install what it built, here or linked (a
  linked one's do not install yet: its install is reported not run);
- script: the build itself, a program run on this OmniaCLI's host (the
  product's build script, which sends its steps to the build machine);
- output: the folder, on this host, its installers end up in;
- install: how install_on reaches and installs them (Install);
- actions: optional programs at four moments: before_build and
  after_build on this host, before_install and after_install in each
  machine that installs (a path there, as a machine's command).

They are kept in their own file (builds.yaml, next to the servers):

    api:
      label: api (OmniaConfigurator3)
      build_on: [build-windows, office:build-windows]
      sync: [share/_build/api, share/Software/OmniaSolutions/api]
      install_on: [W11-IV25-SW25, office:test-sw]
      script:
        program: /media/OneTDisk/workspace/OmniaConfigurator3/Setup/release.py
        args: [test]
        timeout: 14400
      output: /home/build/share/Software/OmniaSolutions/api
      install:
        in_machine: 'Z:\\Software\\OmniaSolutions\\api'
        installers: '*.exe'
      actions:
        before_build: /usr/local/bin/notify start
        after_install: {script: 'C:\\tests\\smoke.bat', timeout: 600}
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import ConfigError
from .virtualmachines import (MAX_COMMAND_TIMEOUT, Command, MachineRef, VirtualMachine, parse_args,
                              parse_command, parse_machine_ref)

BUILD_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
KEYS = ("label", "build_on", "sync", "install_on", "script", "output", "install", "actions")
# a space of sync: its name (vmshares.SHARE_NAME), then a folder of it
SYNC_ENTRY = re.compile(r"([a-z0-9][a-z0-9_-]{0,31})(/.*)?")
# the moments of the actions: on this host, then in each installing machine
HOST_ACTIONS = ("before_build", "after_build")
MACHINE_ACTIONS = ("before_install", "after_install")
DEFAULT_BUILD_TIMEOUT = 4 * 3600
DEFAULT_ACTION_TIMEOUT = 3600
DEFAULT_INSTALL_TIMEOUT = 3600
# in install's script and args: the installer, as the machine reaches it
INSTALLER = "{installer}"
# and the name of the machine that installs
MACHINE = "{machine}"


@dataclass
class HostProgram:
    """A program run on this OmniaCLI's host: the build script, or an
    action before or after the build."""

    program: str
    args: list[str] = field(default_factory=list)
    # the folder it runs in ("": the program's own)
    cwd: str = ""
    timeout: int = DEFAULT_ACTION_TIMEOUT

    def to_dict(self, default_timeout: int) -> dict:
        out: dict = {"program": self.program}
        if self.args:
            out["args"] = list(self.args)
        if self.cwd:
            out["cwd"] = self.cwd
        if self.timeout != default_timeout:
            out["timeout"] = self.timeout
        return out


@dataclass
class Install:
    """How a machine of install_on installs what the build made: for each
    installer the build wrote in output (a file new or changed, its name
    matching installers), script with args run in the machine, {installer}
    in them replaced by the installer's path there (in_machine, the output
    folder as the machines reach it, and its name). By default the
    installer itself is run."""

    in_machine: str
    installers: str = "*"
    script: str = INSTALLER
    args: list[str] = field(default_factory=list)
    timeout: int = DEFAULT_INSTALL_TIMEOUT

    def installer_path(self, name: str) -> str:
        sep = "/" if "/" in self.in_machine and "\\" not in self.in_machine else "\\"
        return self.in_machine.rstrip("/\\") + sep + name

    def command(self, name: str, machine: str = "") -> tuple[str, list[str]]:
        """The program and its arguments for the installer name, in machine."""
        path = self.installer_path(name)

        def fill(text: str) -> str:
            return text.replace(INSTALLER, path).replace(MACHINE, machine)
        return fill(self.script), [fill(a) for a in self.args]

    def to_dict(self) -> dict:
        out: dict = {"in_machine": self.in_machine}
        if self.installers != "*":
            out["installers"] = self.installers
        if self.script != INSTALLER:
            out["script"] = self.script
        if self.args:
            out["args"] = list(self.args)
        if self.timeout != DEFAULT_INSTALL_TIMEOUT:
            out["timeout"] = self.timeout
        return out


def parse_install(value, where: str) -> Install:
    where = f"{where}, install"
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a mapping {{in_machine, installers, script, args, timeout}} is needed")
    unknown = set(value) - {"in_machine", "installers", "script", "args", "timeout"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    in_machine = str(value.get("in_machine") or "").strip()
    if not in_machine:
        raise ConfigError(f"{where}: no in_machine (the output folder as the machines reach it)")
    installers = str(value.get("installers") or "*").strip()
    if "/" in installers or "\\" in installers:
        raise ConfigError(f"{where}: installers is a pattern of file names (*.exe), no folder")
    script = str(value.get("script") or INSTALLER).strip()
    try:
        timeout = int(DEFAULT_INSTALL_TIMEOUT if value.get("timeout") in (None, "") else value["timeout"])
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_COMMAND_TIMEOUT:
        raise ConfigError(f"{where}: timeout from 1 to {MAX_COMMAND_TIMEOUT} seconds")
    return Install(in_machine=in_machine, installers=installers, script=script,
                   args=parse_args(value.get("args"), where), timeout=timeout)


@dataclass
class Build:
    name: str
    build_on: list[MachineRef]
    script: HostProgram
    label: str = ""
    install_on: list[MachineRef] = field(default_factory=list)
    output: str = ""
    # how install_on installs (None: install_on is empty)
    install: Install | None = None
    # host actions by moment (HOST_ACTIONS)
    host_actions: dict[str, HostProgram] = field(default_factory=dict)
    # machine actions by moment (MACHINE_ACTIONS)
    machine_actions: dict[str, Command] = field(default_factory=dict)
    # the shared spaces synced around a step on a linked machine: (space, folder or "")
    sync: list[tuple[str, str]] = field(default_factory=list)

    @property
    def key(self) -> str:
        """The key of its jobs: one build of it at a time."""
        return f"build/{self.name}"


def parse_host_program(value, where: str, default_timeout: int) -> HostProgram:
    """A command line, or {program, args, cwd, timeout}; the program by its
    absolute path."""
    if isinstance(value, str):
        try:
            words = shlex.split(value)
        except ValueError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        if not words:
            raise ConfigError(f"{where}: no program")
        value = {"program": words[0], "args": words[1:]}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a command line or a mapping {{program, args, cwd, timeout}} is needed")
    unknown = set(value) - {"program", "args", "cwd", "timeout"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    program = str(value.get("program") or "").strip()
    if not program:
        raise ConfigError(f"{where}: no program")
    if not os.path.isabs(program):
        raise ConfigError(f"{where}: the program by its absolute path")
    cwd = str(value.get("cwd") or "").strip()
    if cwd and not os.path.isabs(cwd):
        raise ConfigError(f"{where}: cwd is an absolute path")
    try:
        timeout = int(default_timeout if value.get("timeout") in (None, "") else value["timeout"])
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_COMMAND_TIMEOUT:
        raise ConfigError(f"{where}: timeout from 1 to {MAX_COMMAND_TIMEOUT} seconds")
    return HostProgram(program=program, args=parse_args(value.get("args"), where), cwd=cwd, timeout=timeout)


def _refs(value, where: str, what: str, needed: bool) -> list[MachineRef]:
    if value in (None, "", []):
        if needed:
            raise ConfigError(f"{where}: {what} names no machine")
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: {what} is a list of machines")
    refs = [parse_machine_ref(v, f"{where}, {what}") for v in value]
    seen = set()
    for ref in refs:
        if (ref.link, ref.vm) in seen:
            raise ConfigError(f"{where}: {what} names {ref} twice")
        seen.add((ref.link, ref.vm))
    return refs


def parse_sync(value, where: str) -> list[tuple[str, str]]:
    """<space> or <space>/<folder>: (space, folder)."""
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: sync is a list of shared spaces (<space> or <space>/<folder>)")
    found = []
    for entry in value:
        match = SYNC_ENTRY.fullmatch(str(entry).strip().strip("/"))
        if match is None:
            raise ConfigError(f"{where}: sync {entry!r}: a shared space's name, then a folder of it")
        folder = (match.group(2) or "").strip("/")
        if any(part in ("", ".", "..") for part in folder.split("/")) and folder:
            raise ConfigError(f"{where}: sync {entry!r}: a folder inside the space")
        if (match.group(1), folder) not in found:
            found.append((match.group(1), folder))
    return found


def parse_build(name: str, data) -> Build:
    where = f"build {name}"
    if not BUILD_NAME.fullmatch(name or ""):
        raise ConfigError(f"{where}: a build's name is letters, digits and . _ - , at most 64")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping is needed")
    unknown = set(data) - set(KEYS)
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    if data.get("script") in (None, ""):
        raise ConfigError(f"{where}: no script")
    script = parse_host_program(data["script"], f"{where}, script", DEFAULT_BUILD_TIMEOUT)
    output = str(data.get("output") or "").strip()
    if output and not os.path.isabs(output):
        raise ConfigError(f"{where}: output is an absolute path")
    actions = data.get("actions") or {}
    if not isinstance(actions, dict):
        raise ConfigError(f"{where}: actions is a mapping of moments")
    unknown = set(actions) - set(HOST_ACTIONS) - set(MACHINE_ACTIONS)
    if unknown:
        raise ConfigError(f"{where}: no moment {', '.join(sorted(unknown))} "
                          f"(they are {', '.join(HOST_ACTIONS + MACHINE_ACTIONS)})")
    host_actions = {m: parse_host_program(actions[m], f"{where}, {m}", DEFAULT_ACTION_TIMEOUT)
                    for m in HOST_ACTIONS if actions.get(m) not in (None, "")}
    machine_actions = {m: parse_command(m.replace("_", "-"), actions[m], where)
                       for m in MACHINE_ACTIONS if actions.get(m) not in (None, "")}
    install_on = _refs(data.get("install_on"), where, "install_on", needed=False)
    if machine_actions and not install_on:
        raise ConfigError(f"{where}: {', '.join(machine_actions)} with no machine in install_on")
    install = None
    if data.get("install") not in (None, "", {}):
        install = parse_install(data["install"], where)
    if install_on and (install is None or not output):
        raise ConfigError(f"{where}: install_on needs output (where the build puts its installers) "
                          "and install (how the machines reach and install them)")
    if install is not None and not install_on:
        raise ConfigError(f"{where}: install with no machine in install_on")
    return Build(name=name, label=str(data.get("label") or "").strip()[:200],
                 build_on=_refs(data.get("build_on"), where, "build_on", needed=True),
                 install_on=install_on, script=script, output=output, install=install,
                 host_actions=host_actions, machine_actions=machine_actions,
                 sync=parse_sync(data.get("sync"), where))


def check_machines(builds: dict[str, Build], vms: dict[str, VirtualMachine], links: set[str]) -> list[str]:
    """What is wrong in the machines the builds name: one missing here, a
    link that does not exist, a machine of the other role (what a machine
    on a link is, only that OmniaCLI knows)."""
    problems = []
    for build in builds.values():
        for what, refs, role in (("build_on", build.build_on, "build"), ("install_on", build.install_on, "test")):
            for ref in refs:
                if ref.link:
                    if ref.link not in links:
                        problems.append(f"{build.name}: {what} {ref}: no link {ref.link}")
                elif ref.vm not in vms:
                    problems.append(f"{build.name}: {what} {ref}: no machine of this OmniaCLI")
                elif vms[ref.vm].role and vms[ref.vm].role != role:
                    problems.append(f"{build.name}: {what} {ref}: a {vms[ref.vm].role} machine")
    return problems


def to_dict(build: Build) -> dict:
    out: dict = {}
    if build.label:
        out["label"] = build.label
    out["build_on"] = [str_ref(r) for r in build.build_on]
    if build.sync:
        out["sync"] = [f"{space}/{folder}" if folder else space for space, folder in build.sync]
    if build.install_on:
        out["install_on"] = [str_ref(r) for r in build.install_on]
    out["script"] = build.script.to_dict(DEFAULT_BUILD_TIMEOUT)
    if build.output:
        out["output"] = build.output
    if build.install is not None:
        out["install"] = build.install.to_dict()
    actions: dict = {m: build.host_actions[m].to_dict(DEFAULT_ACTION_TIMEOUT)
                     for m in HOST_ACTIONS if m in build.host_actions}
    actions.update({m: build.machine_actions[m].to_dict() for m in MACHINE_ACTIONS if m in build.machine_actions})
    if actions:
        out["actions"] = actions
    return out


def str_ref(ref: MachineRef) -> str:
    """As the file writes it: <machine> or <link>:<machine>."""
    return f"{ref.link}:{ref.vm}" if ref.link else ref.vm


def load(path: Path) -> dict[str, Build]:
    """The builds of the file; no file, none."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a mapping of builds is needed")
    return {str(name): parse_build(str(name), value) for name, value in data.items()}


def save(path: Path, builds: dict[str, Build]) -> None:
    """Written atomically, sorted by name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {name: to_dict(builds[name]) for name in sorted(builds, key=str.lower)}
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)
