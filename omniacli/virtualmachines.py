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
      backup: {vm: build-windows-2}            # or {link: office, vm: build}
      vm: OdooPLM 2.12 Compile                 # the type's own keys

A machine whose type is not installed, or whose settings its type refuses,
is kept as it is, with the reason, and offers no action until fixed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import SERVER_NAME, ConfigError

# the keys of a machine's mapping the core reads
CORE_KEYS = ("type", "label", "backup")
MAX_NAME = 63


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
    backup: Backup | None = None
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
    backup = parse_backup(data.get("backup"), where)
    if backup is not None and not backup.link and backup.vm == name:
        raise ConfigError(f"{where}: it cannot be its own backup")
    vm = VirtualMachine(name=name, type=type_name, label=label, backup=backup, data=dict(data))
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
    if vm.backup is not None:
        out["backup"] = vm.backup.to_dict()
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
